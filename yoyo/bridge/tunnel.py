"""100% Python port of G:/YoYo-Local-For-Muse/local/{tunnel.ts, tunnel-parsers.ts}."""

from __future__ import annotations

import asyncio
import atexit
import base64
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from ..blobs import atomic_write_text
from ..config import PLUGIN_ROOT, get_data_dir
from ..db import now_ms

logger = logging.getLogger("ComfyUI-YoYo-Canvas")

BRIDGE_PORT = 3737
TUNNEL_NAME = "yoyo-bridge"
DEFAULT_HOSTNAME = "yoyo-bridge.ck971.cc.cd"
OUTPUT_TAIL = 16_000
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
FAKE_IP_RE = re.compile(r"^198\.1[89]\.")
SEG_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")


# ---------- tunnel-parsers.ts ----------


def is_valid_hostname(value: str) -> bool:
    h = (value or "").strip().lower()
    if not h or len(h) > 253 or "." not in h:
        return False
    return all(bool(SEG_RE.match(seg)) for seg in h.split("."))


def tunnel_name_for_hostname(hostname: str) -> str:
    norm = (hostname or "").strip().lower()
    if not is_valid_hostname(norm):
        return TUNNEL_NAME
    prefix = norm.split(".")[0]
    return prefix if prefix else TUNNEL_NAME


def parse_version_output(out: str) -> str | None:
    m = re.search(r"cloudflared\s+version\s+([0-9][^\s]*)", out, re.IGNORECASE) or re.search(
        r"\b(\d{4}\.\d+\.\d+)\b", out
    )
    return m.group(1) if m else None


def parse_tunnel_list(out: str, name: str) -> dict[str, str] | None:
    try:
        rows = json.loads(out)
        if not isinstance(rows, list):
            return None
        for r in rows:
            if not isinstance(r, dict):
                continue
            r_name = r.get("NAME") or r.get("name")
            r_id = r.get("ID") or r.get("id")
            deleted_at = r.get("deleted_at")
            deleted = (
                isinstance(deleted_at, str)
                and deleted_at != ""
                and not deleted_at.startswith("0001-01-01")
            )
            if not deleted and r_name == name and isinstance(r_id, str) and r_id:
                return {"id": r_id, "name": str(r_name)}
    except Exception:
        return None
    return None


def extract_tunnel_id(text: str) -> str | None:
    m = UUID_RE.search(text or "")
    return m.group(0) if m else None


def classify_dns(records: dict[str, list[str]], expected_tunnel_id: str | None = None) -> str:
    norm_cnames = [c.lower().rstrip(".") for c in records.get("cname", [])]
    tunnel_cnames = [c for c in norm_cnames if c.endswith(".cfargotunnel.com")]
    if tunnel_cnames:
        if expected_tunnel_id:
            target = f"{expected_tunnel_id.lower()}.cfargotunnel.com"
            return "created" if target in tunnel_cnames else "mismatch"
        return "created"
    if records.get("cname") or records.get("a") or records.get("aaaa"):
        return "occupied"
    return "free"


def build_config_yml(
    tunnel_id: str, hostname: str, credentials_file: str, port: int = BRIDGE_PORT
) -> str:
    return "\n".join(
        [
            "# 由本地画布桥管理页「隧道向导」生成（口径同 runtime/cloudflared 模板）",
            "# ingress 纪律：只把 /bridge/* 转发到本地画布后端，其余一律 404。",
            "",
            f"tunnel: {tunnel_id}",
            f"credentials-file: {credentials_file}",
            "protocol: http2",
            "",
            "ingress:",
            f"  - hostname: {hostname}",
            "    path: ^/bridge/.*",
            f"    service: http://localhost:{port}",
            "  - service: http_status:404",
            "",
        ]
    )


_BRIDGE_SVC_RE = re.compile(r"^https?://(?:127\.0\.0\.1|localhost):3737/?$", re.IGNORECASE)


def validate_cloudflared_ingress(yml_text: str) -> dict[str, Any]:
    """Strictly parse and validate cloudflared ingress rules (only ^/bridge/.* -> 3737 + 404)."""
    in_ingress = False
    rules: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    for raw in yml_text.splitlines():
        no_comment = raw.split("#", 1)[0].rstrip()
        stripped = no_comment.strip()
        if not stripped:
            continue
        if re.match(r"^ingress\s*:", stripped):
            in_ingress = True
            continue
        if in_ingress and not no_comment[0].isspace() and not stripped.startswith("-"):
            break
        if not in_ingress:
            continue
        if stripped.startswith("-"):
            if cur:
                rules.append(cur)
            cur = {}
            rest = stripped[1:].strip()
            if ":" in rest:
                k, v = rest.split(":", 1)
                cur[k.strip()] = v.strip().strip("'\"")
        elif ":" in stripped:
            k, v = stripped.split(":", 1)
            cur[k.strip()] = v.strip().strip("'\"")
    if cur:
        rules.append(cur)

    if not rules:
        return {"ingressOk": False, "hostname": "", "reason": "config.yml 缺少 ingress 规则"}

    last_rule = rules[-1]
    has_404 = last_rule.get("service", "").strip() == "http_status:404"
    if not has_404:
        return {"ingressOk": False, "hostname": "", "reason": "ingress 最后一条规则必须是 http_status:404"}

    bridge_rule = None
    for r in rules[:-1]:
        svc = r.get("service", "").strip()
        path = r.get("path", "").strip()
        if not _BRIDGE_SVC_RE.fullmatch(svc) or path not in ("^/bridge/.*", "/bridge/*"):
            return {
                "ingressOk": False,
                "hostname": "",
                "reason": "检测到指向非 3737 端口或非 ^/bridge/.* 路径的规则，已拒绝以防暴露 ComfyUI",
            }
        bridge_rule = r

    if not bridge_rule:
        return {"ingressOk": False, "hostname": "", "reason": "缺少 path: ^/bridge/.* -> http://localhost:3737 规则"}

    return {"ingressOk": True, "hostname": bridge_rule.get("hostname", ""), "reason": None}


def parse_service_state(out: str) -> str:
    if re.search(r"STATE\s*:\s*\d+\s+RUNNING", out, re.IGNORECASE):
        return "running"
    if re.search(r"STATE\s*:", out, re.IGNORECASE):
        return "stopped"
    return "absent"


def parse_cloudflare_error_code(body: str) -> int | None:
    m = (
        re.search(r"errorCode\s*:\s*(\d{4})\b", body)
        or re.search(
            r'data-translate="error"[^>]*>[^<]*</span>\s*<span>(\d{4})</span>',
            body,
            re.IGNORECASE,
        )
        or re.search(r"\bError\s+(\d{4})\b", body, re.IGNORECASE)
    )
    return int(m.group(1)) if m else None


# ---------- Platform & Network Deps ----------


def resolve_win_bin(cmd: str) -> str:
    if sys.platform != "win32":
        return shutil.which(cmd) or cmd
    found = shutil.which(cmd)
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA", "")
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    candidates: dict[str, list[Path]] = {
        "winget": [Path(local_app) / "Microsoft" / "WindowsApps" / "winget.exe"],
        "cloudflared": [
            PLUGIN_ROOT / "runtime" / "cloudflared" / "cloudflared.exe",
            Path(r"G:\YoYo-Local-For-Muse\runtime\cloudflared\cloudflared.exe"),
            Path(pf) / "cloudflared" / "cloudflared.exe",
            Path(pf86) / "cloudflared" / "cloudflared.exe",
            Path(local_app) / "Microsoft" / "WinGet" / "Links" / "cloudflared.exe",
            Path(local_app) / "Microsoft" / "WindowsApps" / "cloudflared.exe",
        ],
    }
    for p in candidates.get(cmd, []):
        if p.is_file():
            return str(p)
    return cmd


async def exec_cmd(cmd: str, args: list[str], timeout_sec: float = 30.0) -> dict[str, Any]:
    exe = resolve_win_bin(cmd)

    def _run() -> dict[str, Any]:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        try:
            proc = subprocess.run(
                [exe, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                check=False,
                creationflags=creationflags,
            )
            return {"code": proc.returncode, "out": proc.stdout or "", "err": proc.stderr or ""}
        except subprocess.TimeoutExpired as exc:
            return {
                "code": None,
                "out": (exc.stdout or "") if isinstance(exc.stdout, str) else "",
                "err": "command timed out",
            }
        except Exception as exc:
            return {"code": None, "out": "", "err": str(exc)}

    return await asyncio.to_thread(_run)


async def _query_doh(
    client: httpx.AsyncClient, endpoint: str, hostname: str, qtype: str, type_num: int
) -> list[str] | None:
    try:
        resp = await client.get(
            endpoint,
            params={"name": hostname, "type": qtype},
            headers={"accept": "application/dns-json"},
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("Status"), int):
            return None
        answers = data.get("Answer") or []
        return [
            str(r["data"])
            for r in answers
            if isinstance(r, dict) and r.get("type") == type_num and isinstance(r.get("data"), str)
        ]
    except Exception:
        return None


async def resolve_dns_records(hostname: str) -> dict[str, list[str]]:
    async with httpx.AsyncClient(timeout=4.0) as client:
        for endpoint in (
            "https://cloudflare-dns.com/dns-query",
            "https://dns.alidns.com/resolve",
        ):
            cname, a, aaaa = await asyncio.gather(
                _query_doh(client, endpoint, hostname, "CNAME", 5),
                _query_doh(client, endpoint, hostname, "A", 1),
                _query_doh(client, endpoint, hostname, "AAAA", 28),
            )
            if cname is not None and a is not None and aaaa is not None:
                return {"cname": cname, "a": a, "aaaa": aaaa}

    # Fallback to OS getaddrinfo filtering Clash/Mihomo Fake-IP 198.18.0.0/15
    def _local_resolve() -> dict[str, list[str]]:
        a_ips: list[str] = []
        aaaa_ips: list[str] = []
        try:
            for fam, _st, _pr, _cn, sockaddr in socket.getaddrinfo(hostname, None):
                ip = sockaddr[0]
                if fam == socket.AF_INET and not FAKE_IP_RE.match(ip):
                    if ip not in a_ips:
                        a_ips.append(ip)
                elif fam == socket.AF_INET6:
                    if ip not in aaaa_ips:
                        aaaa_ips.append(ip)
        except Exception:
            pass
        return {"cname": [], "a": a_ips, "aaaa": aaaa_ips}

    return await asyncio.to_thread(_local_resolve)


async def probe_public_detail(hostname: str, token: str | None = None) -> dict[str, int | None]:
    headers: dict[str, str] = {}
    if token:
        headers["authorization"] = f"Bearer {token}"
    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=False) as client:
            resp = await client.get(f"https://{hostname}/bridge/pending", headers=headers)
            cf_code = parse_cloudflare_error_code(resp.text) if resp.status_code == 530 else None
            return {"status": resp.status_code, "cfErrorCode": cf_code}
    except Exception:
        return {"status": None, "cfErrorCode": None}


async def probe_public_reachable(hostname: str) -> bool:
    detail = await probe_public_detail(hostname, None)
    return detail["status"] in (200, 401)


# ---------- TunnelWizard ----------


class TunnelWizard:
    def __init__(self) -> None:
        self._jobs: dict[int, dict[str, Any]] = {}
        self._next_job_id = 1
        self._child: subprocess.Popen[str] | None = None
        self._child_log: list[str] = []
        self._log_lock = threading.Lock()
        self._proc_lock = threading.RLock()
        self._manual_stop = False
        self._restart_attempt = 0
        self._last_start_run_at = 0
        self._healing = False

    def _tunnel_file(self) -> Path:
        return get_data_dir() / "tunnel.json"

    def cf_dir(self) -> Path:
        env_cfg = os.environ.get("YOYO_CLOUDFLARED_CONFIG", "").strip()
        if env_cfg:
            return Path(env_cfg).resolve().parent
        return Path.home() / ".cloudflared"

    def cf_config_path(self) -> Path:
        env_cfg = os.environ.get("YOYO_CLOUDFLARED_CONFIG", "").strip()
        if env_cfg:
            return Path(env_cfg).resolve()
        return self.cf_dir() / "config.yml"

    def is_manually_stopped(self) -> bool:
        return self._manual_stop

    def is_starting_up(self) -> bool:
        return self._healing or (
            self._last_start_run_at > 0 and (now_ms() - self._last_start_run_at) < 10_000
        )

    def _read_tunnel_file(self) -> dict[str, Any]:
        p = self._tunnel_file()
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def saved_hostname(self) -> str:
        parsed = self._read_tunnel_file()
        h = parsed.get("hostname")
        if isinstance(h, str) and is_valid_hostname(h):
            return h.strip().lower()
        # Fallback: inspect ~/.cloudflared/config.yml if present
        cfg = self.cf_config_path()
        if cfg.is_file():
            try:
                for line in cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
                    m = re.search(r"hostname\s*:\s*([^\s#\"']+)", line)
                    if m and is_valid_hostname(m.group(1)):
                        return m.group(1).strip().lower()
            except Exception:
                pass
        return DEFAULT_HOSTNAME

    def save_hostname(self, hostname: str) -> None:
        prev = self._read_tunnel_file()
        prev["hostname"] = hostname.strip().lower()
        atomic_write_text(self._tunnel_file(), json.dumps(prev, indent=2, ensure_ascii=False) + "\n")

    def _mark_routed(self, hostname: str, tunnel_id: str | None = None) -> None:
        prev = self._read_tunnel_file()
        norm = hostname.strip().lower()
        next_tid = tunnel_id or prev.get("routedTunnelId")
        if prev.get("routedHostname") == norm and prev.get("routedTunnelId") == next_tid:
            return
        updated = {
            **prev,
            "hostname": prev.get("hostname") or norm,
            "routedHostname": norm,
            "routedTunnelId": next_tid,
        }
        atomic_write_text(
            self._tunnel_file(), json.dumps(updated, indent=2, ensure_ascii=False) + "\n"
        )

    def tunnel_name(self, hostname: str | None = None) -> str:
        return tunnel_name_for_hostname(hostname or self.saved_hostname())

    def has_local_config(self, hostname: str | None = None) -> bool:
        h = hostname or self.saved_hostname()
        if not is_valid_hostname(h):
            return False
        cfg_path = self.cf_config_path()
        if not cfg_path.is_file():
            return False
        try:
            text = cfg_path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            return False
        if h not in text:
            return False
        if not self._is_ingress_safe(text):
            return False
        tid = extract_tunnel_id(text)
        return bool(tid and (self.cf_dir() / f"{tid}.json").is_file())

    def _is_ingress_safe(self, yml_text: str) -> bool:
        """Safety floor: config.yml must route ^/bridge/.* -> localhost:3737, end with 404, and expose no other port."""
        return bool(validate_cloudflared_ingress(yml_text).get("ingressOk"))

    async def detect_installed(self) -> dict[str, Any]:
        r = await exec_cmd("cloudflared", ["--version"], timeout_sec=10.0)
        ver = parse_version_output(f"{r['out']}\n{r['err']}")
        return {"ok": ver is not None, "version": ver}

    def detect_authorized(self) -> bool:
        return (self.cf_dir() / "cert.pem").is_file()

    async def detect_tunnel(self, name: str | None = None) -> dict[str, str] | None:
        tname = name or self.tunnel_name()
        r = await exec_cmd("cloudflared", ["tunnel", "list", "--output", "json"], timeout_sec=15.0)
        from_list = parse_tunnel_list(r["out"], tname)
        if from_list:
            return from_list
        cf = self.cf_dir()
        if cf.is_dir():
            for p in cf.iterdir():
                if p.is_file() and re.match(r"^[0-9a-f-]{36}\.json$", p.name, re.IGNORECASE):
                    return {"id": p.stem, "name": tname}
        return None

    async def check_dns(
        self, hostname: str, expected_tunnel_id: str | None = None
    ) -> dict[str, str]:
        try:
            records = await resolve_dns_records(hostname)
            state = classify_dns(records, expected_tunnel_id)
            norm = hostname.strip().lower()
            saved = self._read_tunnel_file()
            cached_match = saved.get("routedHostname") == norm and (
                not expected_tunnel_id
                or not saved.get("routedTunnelId")
                or saved.get("routedTunnelId") == expected_tunnel_id
            )
            if state == "occupied" and cached_match:
                state = "created"
            if state == "created":
                detail = "该子域名已创建（已指向当前隧道）"
            elif state == "mismatch":
                detail = "该子域名指向了其它旧隧道（非本机隧道），请点「覆盖写解析」指向本机隧道"
            elif state == "occupied":
                joined = ", ".join([*records["cname"], *records["a"], *records["aaaa"]])
                detail = f"该子域名已被占用（不是隧道记录：{joined}）"
            else:
                detail = "未创建，可用"
            return {"state": state, "detail": detail}
        except Exception as exc:
            return {"state": "unknown", "detail": f"DNS 查询失败：{exc}"}

    def check_config(self, hostname: str, tunnel_id: str | None) -> dict[str, Any]:
        cfg_path = self.cf_config_path()
        if not cfg_path.is_file():
            return {"ok": False, "detail": "尚未写入 config.yml"}
        try:
            text = cfg_path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            return {"ok": False, "detail": "config.yml 读取失败"}
        if not self._is_ingress_safe(text):
            return {
                "ok": False,
                "detail": "config.yml 安全规则未通过（必须仅转发 ^/bridge/.* -> 3737 并以 http_status:404 结尾），建议重写",
            }
        has_host = hostname in text
        has_id = bool(tunnel_id and tunnel_id in text)
        if has_host and (has_id or not tunnel_id):
            return {"ok": True, "detail": "config.yml 已写入且与当前隧道/主机名一致"}
        return {
            "ok": False,
            "detail": f"config.yml 与当前状态不一致（主机：{'✓' if has_host else '✗'}、隧道 ID：{'✓' if has_id else '✗'}），建议重写",
        }

    def child_running(self) -> bool:
        return self._child is not None and self._child.poll() is None

    async def detect_running(self, hostname: str) -> dict[str, Any]:
        if self.child_running():
            return {"ok": True, "detail": "由本页托管运行中"}
        if await probe_public_reachable(hostname):
            return {"ok": True, "detail": "隧道可达（可能由服务或另一个进程在跑）"}
        return {"ok": False, "detail": "隧道未运行（公网地址连不到本地后端）"}

    async def detect_service(self) -> dict[str, str]:
        if sys.platform != "win32":
            return {"state": "unknown", "detail": "非 Windows 平台，服务状态未知"}
        r = await exec_cmd("sc", ["query", "Cloudflared"], timeout_sec=10.0)
        if r["code"] is None:
            return {"state": "unknown", "detail": "服务状态查不到（sc 命令不可用）"}
        state = parse_service_state(f"{r['out']}\n{r['err']}")
        if state == "absent":
            return {"state": "absent", "detail": "尚未安装为 Windows 服务"}
        return {
            "state": state,
            "detail": "Cloudflared 服务运行中"
            if state == "running"
            else "Cloudflared 服务已装、当前未运行",
        }

    async def probe_e2e(self, hostname: str, token: str | None = None) -> dict[str, Any]:
        probed = await probe_public_detail(hostname, token)
        http_status = probed["status"]
        cf_err = probed["cfErrorCode"]
        if http_status == 200:
            return {
                "ok": True,
                "httpStatus": 200,
                "detail": "公网桥端到端已连通（HTTP 200，令牌校验通过）",
                "needsDnsOverwrite": False,
            }
        if http_status == 401:
            if token:
                return {
                    "ok": False,
                    "httpStatus": 401,
                    "detail": "公网隧道已到达本机，但令牌校验未通过（HTTP 401）",
                    "needsDnsOverwrite": False,
                }
            return {
                "ok": True,
                "httpStatus": 401,
                "detail": "公网隧道已直达本机（HTTP 401；请先在下方创建并启用桥账号）",
                "needsDnsOverwrite": False,
            }
        if http_status == 530:
            if cf_err == 1033:
                return {
                    "ok": False,
                    "httpStatus": 530,
                    "detail": "隧道尚未连上 Cloudflare（Error 1033），正等待本地隧道启动",
                    "needsDnsOverwrite": False,
                }
            return {
                "ok": False,
                "httpStatus": 530,
                "detail": "Cloudflare 返回 HTTP 530：DNS 未指向当前隧道或隧道未连上边缘，请点「覆盖写解析」",
                "needsDnsOverwrite": True,
            }
        if http_status is not None:
            return {
                "ok": False,
                "httpStatus": http_status,
                "detail": f"公网探测返回 HTTP {http_status}（请确认本地服务与隧道运行正常）",
                "needsDnsOverwrite": False,
            }
        return {
            "ok": False,
            "httpStatus": None,
            "detail": "公网暂不可达（请确认第 6/7 步隧道已启动）",
            "needsDnsOverwrite": False,
        }

    async def status(self, hostname: str, active_token: str | None = None) -> dict[str, Any]:
        tname = self.tunnel_name(hostname)
        installed, tunnel, service = await asyncio.gather(
            self.detect_installed(),
            self.detect_tunnel(tname),
            self.detect_service(),
        )
        tid = tunnel["id"] if tunnel else None
        has_cred = bool(tid and (self.cf_dir() / f"{tid}.json").is_file())
        tunnel_ready = bool(tunnel is not None and has_cred)

        dns, e2e = await asyncio.gather(
            self.check_dns(hostname, tid),
            self.probe_e2e(hostname, active_token),
        )
        if self.child_running():
            running = {"ok": True, "detail": "由本页托管运行中"}
        elif e2e["httpStatus"] in (200, 401):
            running = {"ok": True, "detail": "隧道可达（可能由服务或另一个进程在跑）"}
        else:
            running = {"ok": False, "detail": "隧道未运行（公网地址连不到本地后端）"}
        config = self.check_config(hostname, tid)
        resolved_dns = dns
        if e2e["httpStatus"] == 530 and e2e["needsDnsOverwrite"] and dns["state"] == "created":
            resolved_dns = {
                "state": "mismatch",
                "detail": "公网返回 HTTP 530：DNS 可能仍指向旧隧道，请点「覆盖写解析」",
            }
        elif (e2e["httpStatus"] in (200, 401) or running["ok"]) and dns["state"] == "occupied":
            self._mark_routed(hostname, tid)
            resolved_dns = {"state": "created", "detail": "该子域名已创建（隧道已连通）"}

        return {
            "installed": installed,
            "authorized": self.detect_authorized(),
            "tunnel": {
                "ok": tunnel_ready,
                "id": tid,
                "name": tname,
                "existsRemote": tunnel is not None,
                "hasCredentials": has_cred,
            },
            "dns": resolved_dns,
            "config": config,
            "running": running,
            "service": service,
            "e2e": e2e,
        }

    def list_jobs(self) -> list[dict[str, Any]]:
        return sorted(self._jobs.values(), key=lambda j: j["id"], reverse=True)[:6]

    def any_job_running(self) -> bool:
        return any(j["status"] == "running" for j in self._jobs.values())

    def _start_job(
        self,
        kind: str,
        runner: Callable[[Callable[[str], None], dict[str, Any]], Awaitable[str]],
        init_steps: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        job_id = self._next_job_id
        self._next_job_id += 1
        job: dict[str, Any] = {
            "id": job_id,
            "kind": kind,
            "status": "running",
            "startedAt": now_ms(),
            "finishedAt": None,
            "output": "",
            "message": "",
        }
        if init_steps is not None:
            job["progress"] = 4
            job["steps"] = init_steps
        self._jobs[job_id] = job

        def append(text: str) -> None:
            job["output"] = (job["output"] + text)[-OUTPUT_TAIL:]
            m = re.search(r"https://dash\.cloudflare\.com/[^\s\"'<>]+", text)
            if m and job.get("steps"):
                for s in job["steps"]:
                    if s["key"] == "login" and not s.get("actionUrl"):
                        s["actionUrl"] = m.group(0)
                        s["detail"] = "请在弹出的浏览器中选中域名并授权（或点下方按钮打开）"

        async def _drive() -> None:
            try:
                msg = await runner(append, job)
                job["status"] = "done"
                job["message"] = msg
                if "steps" in job:
                    job["progress"] = 100
            except Exception as exc:
                job["status"] = "failed"
                job["message"] = str(exc)
            finally:
                job["finishedAt"] = now_ms()

        asyncio.create_task(_drive())
        return job

    async def _run_to_text(
        self, cmd: str, args: list[str], timeout_sec: float, append: Callable[[str], None]
    ) -> dict[str, Any]:
        append(f"> {cmd} {' '.join(args)}\n")
        r = await exec_cmd(cmd, args, timeout_sec=timeout_sec)
        if r["out"]:
            append(r["out"])
        if r["err"]:
            append(r["err"])
        return r

    def start_install(self) -> dict[str, Any]:
        async def _runner(append: Callable[[str], None], _job: dict[str, Any]) -> str:
            if sys.platform != "win32":
                raise RuntimeError("一键安装只支持 Windows；当前平台请手动安装 cloudflared 后刷新本页")
            r = await self._run_to_text(
                "winget",
                [
                    "install",
                    "--id",
                    "Cloudflare.cloudflared",
                    "--accept-source-agreements",
                    "--accept-package-agreements",
                ],
                300.0,
                append,
            )
            if r["code"] != 0:
                raise RuntimeError(
                    f"winget 安装失败（退出码 {r['code']}），可手动运行：winget install --id Cloudflare.cloudflared"
                )
            return "cloudflared 安装完成"

        return self._start_job("install", _runner)

    def start_login(self) -> dict[str, Any]:
        async def _runner(append: Callable[[str], None], _job: dict[str, Any]) -> str:
            append("已启动授权：浏览器应已打开 Cloudflare 登录页，请选中域名并点授权。\n")
            r = await self._run_to_text("cloudflared", ["tunnel", "login"], 600.0, append)
            if self.detect_authorized():
                return "授权完成（cert.pem 已生成）"
            raise RuntimeError(
                f"授权未完成（退出码 {r['code']}）；如浏览器没打开，可手动运行：cloudflared tunnel login"
            )

        return self._start_job("login", _runner)

    def start_create(self, hostname: str | None = None) -> dict[str, Any]:
        tname = self.tunnel_name(hostname)

        async def _runner(append: Callable[[str], None], _job: dict[str, Any]) -> str:
            r = await self._run_to_text("cloudflared", ["tunnel", "create", tname], 60.0, append)
            if r["code"] != 0:
                raise RuntimeError(
                    f"建隧道失败（退出码 {r['code']}），可手动运行：cloudflared tunnel create {tname}"
                )
            tid = extract_tunnel_id(f"{r['out']}\n{r['err']}")
            if not tid:
                det = await self.detect_tunnel(tname)
                tid = det["id"] if det else None
            if not tid:
                raise RuntimeError("隧道已建但未能捕获隧道 ID，请刷新页面查看状态")
            return f"隧道 {tname} 已创建，ID：{tid}"

        return self._start_job("create", _runner)

    def start_route(self, hostname: str, overwrite: bool = False) -> dict[str, Any]:
        tname = self.tunnel_name(hostname)

        async def _runner(append: Callable[[str], None], _job: dict[str, Any]) -> str:
            tunnel = await self.detect_tunnel(tname)
            tid = tunnel["id"] if tunnel else None
            before = await self.check_dns(hostname, tid)
            append(f"写解析前检查：{before['detail']}\n")
            if not overwrite and before["state"] == "created":
                return "该子域名已创建（已指向当前隧道），无需重复写解析"
            if not overwrite and before["state"] == "occupied":
                raise RuntimeError(
                    "该子域名已被其它记录占用，不是隧道记录；先到 Cloudflare 后台处理掉那条记录，或换一个子域名"
                )
            use_ow = overwrite or before["state"] == "mismatch"
            args = (
                ["tunnel", "route", "dns", "--overwrite-dns", tname, hostname]
                if use_ow
                else ["tunnel", "route", "dns", tname, hostname]
            )
            r = await self._run_to_text("cloudflared", args, 60.0, append)
            if r["code"] != 0:
                raise RuntimeError(
                    f"写解析失败（退出码 {r['code']}），可手动运行：cloudflared {' '.join(args)}"
                )
            self._mark_routed(hostname, tid)
            after = await self.check_dns(hostname, tid)
            append(f"写解析后复查：{after['detail']}\n")
            return (
                "子域名解析已创建并指向当前隧道"
                if after["state"] == "created"
                else "解析命令已执行，DNS 生效可能稍有延迟，稍后刷新页面复查"
            )

        return self._start_job("route", _runner)

    def start_write_config(self, hostname: str) -> dict[str, Any]:
        tname = self.tunnel_name(hostname)

        async def _runner(append: Callable[[str], None], _job: dict[str, Any]) -> str:
            tunnel = await self.detect_tunnel(tname)
            if not tunnel:
                raise RuntimeError(f"还没建隧道 {tname}，先完成「建隧道」再写配置")
            cf = self.cf_dir()
            cred_file = cf / f"{tunnel['id']}.json"
            if not cred_file.is_file():
                raise RuntimeError(
                    f"云端存在隧道 {tname}，但本机缺少凭据文件（{tunnel['id']}.json）。请回配置向导换一个新子域名重建隧道，或拷贝该凭据文件"
                )
            cfg_path = self.cf_config_path()
            if cfg_path.is_file():
                shutil.copy2(cfg_path, f"{cfg_path}.bak")
                append("已有 config.yml，已备份为 config.yml.bak\n")
            yml = build_config_yml(tunnel["id"], hostname, str(cred_file))
            atomic_write_text(cfg_path, yml)
            append(f"已写入 {cfg_path}\n{yml}")
            return "config.yml 已写入（主机名与隧道 ID 均为实测值）"

        return self._start_job("config", _runner)

    async def _install_windows_service_internal(self, append: Callable[[str], None]) -> str:
        if sys.platform != "win32":
            raise RuntimeError("装服务只支持 Windows；当前平台可手动运行：cloudflared service install")
        self._manual_stop = False
        if self.child_running():
            append("先停止本页托管的 cloudflared 进程，避免与 Windows 服务冲突。\n")
            self._stop_child_process()
        append("将弹出 Windows 管理员确认框（UAC），请点「是」。\n")
        bin_path = resolve_win_bin("cloudflared")
        cfg_path = str(self.cf_config_path())
        ps_esc = lambda s: s.replace("'", "''")
        inner_script = "; ".join(
            [
                f"& '{ps_esc(bin_path)}' service install",
                "if (Test-Path 'HKLM:\\SYSTEM\\CurrentControlSet\\Services\\Cloudflared') {",
                f"  Set-ItemProperty -Path 'HKLM:\\SYSTEM\\CurrentControlSet\\Services\\Cloudflared' -Name ImagePath -Value ('\"' + '{ps_esc(bin_path)}' + '\" --config \"' + '{ps_esc(cfg_path)}' + '\" tunnel run')",
                "  & sc.exe config Cloudflared start= delayed-auto depend= Tcpip/Dnscache | Out-Null",
                "  & sc.exe failure Cloudflared reset= 300 actions= restart/15000/restart/30000/restart/60000 | Out-Null",
                "  & sc.exe failureflag Cloudflared 1 | Out-Null",
                "  Stop-Service Cloudflared -Force -NoWait -ErrorAction SilentlyContinue",
                "  Start-Sleep -Seconds 2",
                "  Start-Service Cloudflared",
                "}",
            ]
        )
        encoded = base64.b64encode(inner_script.encode("utf-16le")).decode("ascii")
        r = await self._run_to_text(
            "powershell",
            [
                "-NoProfile",
                "-Command",
                f"Start-Process powershell -ArgumentList '-NoProfile','-EncodedCommand','{encoded}' -Verb RunAs -Wait",
            ],
            180.0,
            append,
        )
        svc = await self.detect_service()
        append(f"服务状态复查：{svc['detail']}\n")
        if svc["state"] in ("running", "stopped"):
            return "Cloudflared 服务已安装（开机自启）"
        raise RuntimeError(
            f"装服务未确认成功（退出码 {r['code']}，服务状态：{svc['detail']}），可手动在管理员 PowerShell 运行：cloudflared service install"
        )

    def start_service_install(self) -> dict[str, Any]:
        return self._start_job("service", lambda append, _j: self._install_windows_service_internal(append))

    def _suggest_alt_hostname(self, hostname: str) -> str:
        parts = hostname.strip().lower().split(".")
        if len(parts) < 2:
            return hostname
        prefix = parts[0]
        m = re.search(r"-pc(\d+)$", prefix)
        next_prefix = re.sub(r"-pc(\d+)$", f"-pc{int(m.group(1)) + 1}", prefix) if m else f"{prefix}-pc2"
        return ".".join([next_prefix, *parts[1:]])

    def start_auto_setup(self, hostname: str, active_token: str | None = None) -> dict[str, Any]:
        tname = self.tunnel_name(hostname)
        steps: list[dict[str, Any]] = [
            {"key": "install", "label": "检查 / 安装 cloudflared", "state": "pending"},
            {"key": "login", "label": "Cloudflare 账号授权", "state": "pending"},
            {"key": "tunnel", "label": f"准备本机隧道（{tname}）", "state": "pending"},
            {"key": "dns", "label": "写入子域名 DNS 解析", "state": "pending"},
            {"key": "config", "label": "生成 config.yml 配置", "state": "pending"},
            {"key": "service", "label": "启动隧道服务", "state": "pending"},
            {"key": "e2e", "label": "公网端到端连通体检", "state": "pending"},
        ]

        def set_step(job: dict[str, Any], key: str, patch: dict[str, Any], progress: int | None = None) -> None:
            for s in job.get("steps", []):
                if s["key"] == key:
                    s.update(patch)
                    break
            if progress is not None:
                job["progress"] = progress

        async def _runner(append: Callable[[str], None], job: dict[str, Any]) -> str:
            # 1. install
            set_step(job, "install", {"state": "running", "detail": "检测 cloudflared…"}, 8)
            inst = await self.detect_installed()
            if not inst["ok"]:
                if sys.platform != "win32":
                    set_step(job, "install", {"state": "failed", "detail": "未检测到 cloudflared"})
                    raise RuntimeError("未检测到 cloudflared，请先在本机安装后再试")
                set_step(job, "install", {"state": "running", "detail": "正在通过 winget 安装 cloudflared…"}, 12)
                ir = await self._run_to_text(
                    "winget",
                    [
                        "install",
                        "--id",
                        "Cloudflare.cloudflared",
                        "--accept-source-agreements",
                        "--accept-package-agreements",
                    ],
                    300.0,
                    append,
                )
                if ir["code"] != 0:
                    set_step(job, "install", {"state": "failed", "detail": "winget 安装失败"})
                    raise RuntimeError(f"cloudflared 自动安装失败（退出码 {ir['code']}）")
            set_step(job, "install", {"state": "done", "detail": "cloudflared 已就绪"}, 18)

            # 2. login
            set_step(job, "login", {"state": "running", "detail": "检查授权证书 cert.pem…"}, 22)
            if not self.detect_authorized():
                set_step(
                    job,
                    "login",
                    {
                        "state": "waiting",
                        "detail": "等待浏览器完成 Cloudflare 授权（选中域名并点 Authorize）…",
                    },
                    25,
                )
                lr = await self._run_to_text("cloudflared", ["tunnel", "login"], 600.0, append)
                if not self.detect_authorized():
                    job["errorCode"] = "auth_timeout"
                    set_step(job, "login", {"state": "failed", "detail": "未完成 Cloudflare 授权"})
                    raise RuntimeError(f"尚未完成 Cloudflare 授权（退出码 {lr['code']}）")
            set_step(job, "login", {"state": "done", "detail": "Cloudflare 授权已就绪", "actionUrl": None}, 34)

            # 3. tunnel
            set_step(job, "tunnel", {"state": "running", "detail": f"检查隧道 {tname}…"}, 40)
            append(f"[1/4] 检查隧道 {tname}...\n")
            tunnel = await self.detect_tunnel(tname)
            if tunnel:
                cred_path = self.cf_dir() / f"{tunnel['id']}.json"
                if not cred_path.is_file():
                    alt = self._suggest_alt_hostname(hostname)
                    job["errorCode"] = "missing_credentials"
                    job["suggestedHostname"] = alt
                    set_step(
                        job,
                        "tunnel",
                        {"state": "failed", "detail": f"同名隧道已存在但本机缺少凭据（建议改用 {alt}）"},
                    )
                    raise RuntimeError(
                        f"云端已存在同名隧道 {tname}，但本机缺少凭据文件（{tunnel['id']}.json）。建议改用新子域名 {alt}"
                    )
                append(f"隧道 {tname} 已就绪（ID：{tunnel['id']}）\n")
            else:
                cr = await self._run_to_text("cloudflared", ["tunnel", "create", tname], 60.0, append)
                if cr["code"] != 0:
                    set_step(job, "tunnel", {"state": "failed", "detail": "建隧道失败"})
                    raise RuntimeError(f"建隧道失败（退出码 {cr['code']}）")
                tid = extract_tunnel_id(f"{cr['out']}\n{cr['err']}")
                if not tid:
                    det = await self.detect_tunnel(tname)
                    tid = det["id"] if det else None
                if not tid:
                    set_step(job, "tunnel", {"state": "failed", "detail": "未能捕获隧道 ID"})
                    raise RuntimeError("隧道已建但未能捕获隧道 ID，请刷新重试")
                tunnel = {"id": tid, "name": tname}
                append(f"隧道 {tname} 创建完成（ID：{tid}）\n")
            set_step(job, "tunnel", {"state": "done", "detail": f"已就绪（{tunnel['id'][:8]}…）"}, 52)

            # 4. dns
            set_step(job, "dns", {"state": "running", "detail": f"检查 {hostname} 解析…"}, 58)
            append(f"[2/4] 检查并写入 DNS 解析 {hostname}...\n")
            dns_before = await self.check_dns(hostname, tunnel["id"])
            if dns_before["state"] == "occupied":
                alt = self._suggest_alt_hostname(hostname)
                job["errorCode"] = "dns_occupied"
                job["suggestedHostname"] = alt
                set_step(
                    job,
                    "dns",
                    {"state": "failed", "detail": f"子域名已被非隧道记录占用（建议改用 {alt}）"},
                )
                raise RuntimeError(f"子域名 {hostname} 已被非隧道记录占用，建议改用 {alt}")
            if dns_before["state"] != "created":
                args = ["tunnel", "route", "dns", "--overwrite-dns", tname, hostname]
                rr = await self._run_to_text("cloudflared", args, 60.0, append)
                if rr["code"] != 0:
                    set_step(job, "dns", {"state": "failed", "detail": "写 DNS 解析失败"})
                    raise RuntimeError(f"写解析失败（退出码 {rr['code']}）")
                self._mark_routed(hostname, tunnel["id"])
            else:
                append("DNS 解析已指向当前隧道，跳过\n")
            set_step(job, "dns", {"state": "done", "detail": "DNS 已指向当前隧道"}, 68)

            # 5. config.yml
            set_step(job, "config", {"state": "running", "detail": "写入 config.yml…"}, 72)
            append("[3/4] 写入 config.yml...\n")
            cf = self.cf_dir()
            cred_file = cf / f"{tunnel['id']}.json"
            cfg_path = self.cf_config_path()
            if cfg_path.is_file():
                shutil.copy2(cfg_path, f"{cfg_path}.bak")
            yml = build_config_yml(tunnel["id"], hostname, str(cred_file))
            atomic_write_text(cfg_path, yml)
            append(f"已写入 {cfg_path}\n")
            set_step(job, "config", {"state": "done", "detail": "config.yml 已写入"}, 78)

            # 6. start service / managed child
            set_step(
                job,
                "service",
                {
                    "state": "waiting" if sys.platform == "win32" else "running",
                    "detail": "如弹出管理员授权框（UAC），请点「是」以开启开机自启…"
                    if sys.platform == "win32"
                    else "正在拉起隧道…",
                },
                84,
            )
            append("[4/4] 启动隧道并做端到端公网体检...\n")
            service_warn: str | None = None
            if sys.platform == "win32":
                try:
                    await self._install_windows_service_internal(append)
                    svc_now = await self.detect_service()
                    if svc_now["state"] != "running":
                        service_warn = "Windows 服务未在运行，已自动切换为随本地服务托管运行"
                        self.start_run(hostname)
                except Exception:
                    service_warn = "未完成系统服务安装（可能取消了 UAC），已自动切换为随本地服务托管运行"
                    self.start_run(hostname)
            elif not self.child_running():
                self.start_run(hostname)
            set_step(
                job,
                "service",
                {
                    "state": "warn" if service_warn else "done",
                    "detail": service_warn or "隧道服务运行中",
                },
                90,
            )

            # 7. e2e probe
            set_step(job, "e2e", {"state": "running", "detail": "正在等待公网边缘连通…"}, 94)
            e2e = await self.probe_e2e(hostname, active_token)
            for i in range(5):
                if e2e["ok"] or e2e["httpStatus"] not in (None, 530):
                    break
                set_step(
                    job,
                    "e2e",
                    {"state": "running", "detail": f"DNS / 边缘连接预热中（第 {i + 2}/6 次探测）…"},
                )
                await asyncio.sleep(3.0)
                e2e = await self.probe_e2e(hostname, active_token)
            append(f"公网体检结果：{e2e['detail']}\n")
            if e2e["ok"]:
                set_step(job, "e2e", {"state": "done", "detail": e2e["detail"]}, 100)
                return f"一键配置全部完成：{e2e['detail']}"
            set_step(job, "e2e", {"state": "warn", "detail": e2e["detail"]}, 100)
            return f"配置已写入并启动隧道；公网体检提示：{e2e['detail']}"

        return self._start_job("auto", _runner, init_steps=steps)

    async def diagnose(
        self,
        hostname: str,
        *,
        active_profile: dict[str, Any] | None,
        profile_last_seen_at: int | None,
        env_driven: bool,
        telemetry: dict[str, Any],
        cached_status: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        st = cached_status or await self.status(
            hostname, active_profile["token"] if active_profile else None
        )
        layers: list[dict[str, Any]] = []

        # L1
        if not active_profile:
            layers.append(
                {
                    "id": "L1",
                    "title": "L1 · 本地账号档案",
                    "status": "error",
                    "detail": "尚未创建或启用任何桥账号档案。",
                    "fixAction": {"id": "goto-wizard", "label": "去创建账号"},
                }
            )
        elif env_driven:
            layers.append(
                {
                    "id": "L1",
                    "title": "L1 · 本地账号档案",
                    "status": "warn",
                    "detail": f"当前由环境变量 YOYO_BRIDGE_TOKEN 临时接管（{active_profile['label']}）。",
                    "fixAction": None,
                }
            )
        else:
            layers.append(
                {
                    "id": "L1",
                    "title": "L1 · 本地账号档案",
                    "status": "ok",
                    "detail": f"当前启用账号：{active_profile['label']}",
                    "fixAction": None,
                }
            )

        # L2
        if not st["installed"]["ok"]:
            layers.append(
                {
                    "id": "L2",
                    "title": "L2 · cloudflared 与授权",
                    "status": "error",
                    "detail": "本机未安装 cloudflared。",
                    "fixAction": {"id": "install-cloudflared", "label": "一键安装 cloudflared"},
                }
            )
        elif not st["authorized"]:
            layers.append(
                {
                    "id": "L2",
                    "title": "L2 · cloudflared 与授权",
                    "status": "error",
                    "detail": "尚未完成 Cloudflare 登录授权（缺少 cert.pem）。",
                    "fixAction": {"id": "login-cloudflare", "label": "一键打开授权"},
                }
            )
        else:
            layers.append(
                {
                    "id": "L2",
                    "title": "L2 · cloudflared 与授权",
                    "status": "ok",
                    "detail": f"已安装（{st['installed']['version'] or '可用'}），Cloudflare 授权已就位",
                    "fixAction": None,
                }
            )

        # L3
        if not st["tunnel"]["ok"]:
            exists_remote = st["tunnel"]["existsRemote"]
            tname = st["tunnel"]["name"]
            layers.append(
                {
                    "id": "L3",
                    "title": "L3 · 隧道与 config.yml",
                    "status": "error",
                    "detail": f"云端已有隧道 {tname}，但本机缺少凭据 .json；建议更换子域后缀重建。"
                    if exists_remote
                    else f"尚未创建本机隧道 {tname}。",
                    "fixAction": {"id": "goto-wizard", "label": "更换子域重建"}
                    if exists_remote
                    else {"id": "run-auto", "label": "一键建隧道并配置"},
                }
            )
        elif not st["config"]["ok"]:
            layers.append(
                {
                    "id": "L3",
                    "title": "L3 · 隧道与 config.yml",
                    "status": "error",
                    "detail": st["config"]["detail"],
                    "fixAction": {"id": "rewrite-config", "label": "一键重写 config.yml"},
                }
            )
        else:
            layers.append(
                {
                    "id": "L3",
                    "title": "L3 · 隧道与 config.yml",
                    "status": "ok",
                    "detail": f"隧道 {st['tunnel']['name']} 与 config.yml 一致",
                    "fixAction": None,
                }
            )

        # L4
        if st["running"]["ok"] or st["service"]["state"] == "running":
            layers.append(
                {
                    "id": "L4",
                    "title": "L4 · 隧道运行态",
                    "status": "ok",
                    "detail": "Windows 服务（Cloudflared）运行中"
                    if st["service"]["state"] == "running"
                    else st["running"]["detail"],
                    "fixAction": None,
                }
            )
        else:
            layers.append(
                {
                    "id": "L4",
                    "title": "L4 · 隧道运行态",
                    "status": "error",
                    "detail": f"{st['running']['detail']}（{st['service']['detail']}）",
                    "fixAction": {"id": "start-tunnel", "label": "一键拉起隧道"}
                    if st["config"]["ok"]
                    else None,
                }
            )

        # L5
        dns_state = st["dns"]["state"]
        if dns_state == "created":
            layers.append(
                {
                    "id": "L5",
                    "title": "L5 · 子域名 DNS 解析",
                    "status": "ok",
                    "detail": st["dns"]["detail"],
                    "fixAction": None,
                }
            )
        elif dns_state == "mismatch":
            layers.append(
                {
                    "id": "L5",
                    "title": "L5 · 子域名 DNS 解析",
                    "status": "error",
                    "detail": st["dns"]["detail"],
                    "fixAction": {
                        "id": "overwrite-dns",
                        "label": "覆盖写解析（--overwrite-dns）",
                        "dangerous": True,
                        "confirmText": f"确认把 {hostname} 的 DNS 覆盖指向当前隧道 {st['tunnel']['name']}？",
                    }
                    if st["tunnel"]["ok"]
                    else None,
                }
            )
        elif dns_state == "occupied":
            layers.append(
                {
                    "id": "L5",
                    "title": "L5 · 子域名 DNS 解析",
                    "status": "error",
                    "detail": st["dns"]["detail"],
                    "fixAction": {"id": "goto-wizard", "label": "换个子域名"},
                }
            )
        else:
            layers.append(
                {
                    "id": "L5",
                    "title": "L5 · 子域名 DNS 解析",
                    "status": "warn",
                    "detail": st["dns"]["detail"],
                    "fixAction": {"id": "write-dns", "label": "写入 DNS 解析"}
                    if st["tunnel"]["ok"]
                    else None,
                }
            )

        # L6
        if st["e2e"]["ok"]:
            layers.append(
                {
                    "id": "L6",
                    "title": "L6 · 公网端到端可达性",
                    "status": "ok",
                    "detail": st["e2e"]["detail"],
                    "fixAction": None,
                }
            )
        else:
            fix6 = None
            if st["e2e"]["needsDnsOverwrite"] and st["tunnel"]["ok"]:
                fix6 = {
                    "id": "overwrite-dns",
                    "label": "覆盖写解析修复 530",
                    "dangerous": True,
                    "confirmText": f"确认把 {hostname} 的 DNS 覆盖指向当前隧道？",
                }
            elif st["config"]["ok"] and not st["running"]["ok"]:
                fix6 = {"id": "start-tunnel", "label": "一键启动隧道"}
            layers.append(
                {
                    "id": "L6",
                    "title": "L6 · 公网端到端可达性",
                    "status": "error",
                    "detail": st["e2e"]["detail"],
                    "fixAction": fix6,
                }
            )

        # L7
        now = now_ms()
        boot_grace_ms = 2 * 60_000
        heartbeat_ttl_ms = 3 * 60_000
        ever_connected = bool(active_profile and active_profile.get("everConnectedAt"))
        in_boot_grace = ever_connected and (now - telemetry["processStartedAt"]) < boot_grace_ms
        recent_seen = (
            profile_last_seen_at is not None and (now - profile_last_seen_at) < heartbeat_ttl_ms
        )
        recent_invalid = (
            telemetry["lastInvalidTokenAt"] is not None
            and (now - telemetry["lastInvalidTokenAt"]) < heartbeat_ttl_ms
        )
        inact = telemetry.get("lastInactiveVisit")
        recent_inactive = (
            inact if isinstance(inact, dict) and (now - inact.get("at", 0)) < heartbeat_ttl_ms else None
        )

        if not active_profile or not st["tunnel"]["ok"] or not st["config"]["ok"]:
            layers.append(
                {
                    "id": "L7",
                    "title": "L7 · 云端 Muse 配对状态",
                    "status": "warn",
                    "detail": "完成本机隧道配置后，需在云端 Muse YoYo桥填入地址与令牌。",
                    "fixAction": None,
                }
            )
        elif recent_invalid:
            layers.append(
                {
                    "id": "L7",
                    "title": "L7 · 云端 Muse 配对状态",
                    "status": "error",
                    "detail": "云端请求已到达本机，但令牌校验失败（401）。请核对 Muse 中粘贴的令牌。",
                    "fixAction": {"id": "goto-wizard", "label": "去核对/重置令牌"},
                }
            )
        elif recent_inactive and not recent_seen:
            layers.append(
                {
                    "id": "L7",
                    "title": "L7 · 云端 Muse 配对状态",
                    "status": "warn",
                    "detail": f"收到另一账号「{recent_inactive['label']}」的桥请求，当前启用的是「{active_profile['label']}」。",
                    "fixAction": {
                        "id": f"activate-profile:{recent_inactive['profileId']}",
                        "label": f"切换为「{recent_inactive['label']}」",
                    },
                }
            )
        elif not ever_connected:
            layers.append(
                {
                    "id": "L7",
                    "title": "L7 · 云端 Muse 配对状态",
                    "status": "warn",
                    "detail": "本地隧道已就绪，尚未收到云端 Muse 的首次配对连接。",
                    "fixAction": None,
                }
            )
        elif recent_seen or in_boot_grace:
            layers.append(
                {
                    "id": "L7",
                    "title": "L7 · 云端 Muse 配对状态",
                    "status": "ok",
                    "detail": "Muse 心跳正常（近期已交互）"
                    if recent_seen
                    else "本地服务刚启动（宽限期内），隧道已就绪等待 Muse 轮询",
                    "fixAction": None,
                }
            )
        else:
            layers.append(
                {
                    "id": "L7",
                    "title": "L7 · 云端 Muse 配对状态",
                    "status": "warn",
                    "detail": "超过 3 分钟未收到 Muse 心跳，可能已在 Muse 端取消配对或云端未开启同步。",
                    "fixAction": None,
                }
            )

        local_configured = bool(active_profile) and st["tunnel"]["ok"] and st["config"]["ok"]
        if not local_configured:
            state = "unconfigured"
        elif not ever_connected and not recent_seen:
            state = "unpaired"
        elif not st["e2e"]["ok"] and (self.is_starting_up() or self.any_job_running()):
            state = "connecting"
        elif not st["e2e"]["ok"] or recent_invalid or (not recent_seen and not in_boot_grace):
            state = "disconnected"
        else:
            state = "connected"

        label = {
            "unconfigured": "YoYo桥未配置",
            "unpaired": "Muse YoYo桥未配对",
            "connecting": "YoYo桥连接中…",
            "disconnected": "YoYo桥连接已断开",
            "connected": "YoYo桥已连接",
        }[state]

        first_problem = next((l for l in layers if l["status"] != "ok"), None)
        summary = (
            "本地隧道与 Muse 配对均正常。"
            if state == "connected"
            else "正在连接本地隧道到 Cloudflare，请稍候…"
            if state == "connecting"
            else (first_problem["detail"] if first_problem else label)
        )
        can_auto_fix = any(
            l["status"] == "error"
            and l["fixAction"] is not None
            and not l["fixAction"].get("dangerous")
            and l["fixAction"]["id"] != "goto-wizard"
            for l in layers
        )
        return {
            "state": state,
            "label": label,
            "summary": summary,
            "canAutoFix": can_auto_fix,
            "layers": layers,
            "status": st,
        }

    async def apply_fix(
        self, fix_id: str, hostname: str, active_token: str | None = None
    ) -> dict[str, Any]:
        if fix_id == "start-tunnel":
            self._manual_stop = False
            msg = self.start_run(hostname)
            return {"ok": True, "message": msg}
        if fix_id == "install-service":
            job = self.start_service_install()
            return {"ok": True, "message": "正在安装并启动 Windows 服务…", "jobId": job["id"]}
        if fix_id == "rewrite-config":
            job = self.start_write_config(hostname)
            return {"ok": True, "message": "正在重写 config.yml…", "jobId": job["id"]}
        if fix_id == "write-dns":
            job = self.start_route(hostname, False)
            return {"ok": True, "message": "正在写入 DNS 解析…", "jobId": job["id"]}
        if fix_id == "overwrite-dns":
            job = self.start_route(hostname, True)
            return {"ok": True, "message": "正在覆盖写入 DNS 解析…", "jobId": job["id"]}
        if fix_id == "install-cloudflared":
            job = self.start_install()
            return {"ok": True, "message": "正在安装 cloudflared…", "jobId": job["id"]}
        if fix_id == "login-cloudflare":
            job = self.start_login()
            return {"ok": True, "message": "正在打开 Cloudflare 授权…", "jobId": job["id"]}
        if fix_id == "run-auto":
            job = self.start_auto_setup(hostname, active_token)
            return {"ok": True, "message": "已启动一键配置向导…", "jobId": job["id"]}
        return {"ok": False, "message": f"未知修复动作：{fix_id}"}

    def tunnel_log_tail(self, lines: int = 30) -> list[str]:
        with self._log_lock:
            return list(self._child_log[-lines:])

    def _append_log(self, line: str) -> None:
        s = line.strip()
        if not s:
            return
        with self._log_lock:
            self._child_log.append(s)
            if len(self._child_log) > 200:
                self._child_log = self._child_log[-200:]

    def _stop_child_process(self) -> bool:
        if not self.child_running():
            return False
        proc = self._child
        self._child = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        return True

    def start_run(self, hostname: str | None = None) -> str:
        with self._proc_lock:
            self._manual_stop = False
            if self.child_running():
                return "隧道已在由本页托管运行中"
            h = hostname or self.saved_hostname()
            tname = self.tunnel_name(h)
            cfg_path = self.cf_config_path()
            if cfg_path.is_file():
                text = cfg_path.read_text(encoding="utf-8", errors="ignore")
                if not self._is_ingress_safe(text):
                    raise RuntimeError("拒绝启动隧道：config.yml 安全校验未通过（仅允许暴露 ^/bridge/.* -> 3737）")
                args = ["tunnel", "--config", str(cfg_path), "run", tname]
            else:
                raise RuntimeError("尚未生成 config.yml，请先在配置向导生成安全配置")

            exe = resolve_win_bin("cloudflared")
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
            try:
                child = subprocess.Popen(
                    [exe, *args],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=creationflags,
                )
            except Exception as exc:
                raise RuntimeError(f"拉起隧道失败：{exc}") from exc

            self._child = child
            with self._log_lock:
                self._child_log = []
            self._last_start_run_at = now_ms()
            started_at = self._last_start_run_at

        def _reader() -> None:
            try:
                if child.stdout:
                    for raw_line in child.stdout:
                        self._append_log(raw_line)
            except Exception:
                pass
            code = child.wait()
            self._append_log(f"[cloudflared 已退出，code={code}]")
            with self._proc_lock:
                if self._child is child:
                    self._child = None
                if self._manual_stop or not self.has_local_config(h):
                    return
                if (now_ms() - started_at) > 30_000:
                    self._restart_attempt = 0
                delay_sec = min(30.0, 5.0 * (2 ** self._restart_attempt))
                self._restart_attempt = min(self._restart_attempt + 1, 3)
            self._append_log(f"[将在 {int(delay_sec)} 秒后自动重连]")
            time.sleep(delay_sec)
            with self._proc_lock:
                if not self._manual_stop and not self.child_running():
                    try:
                        self.start_run(h)
                    except Exception:
                        pass

        threading.Thread(target=_reader, daemon=True).start()
        return "隧道已拉起（本页托管），稍等几秒后看上方运行状态"

    def stop_run(self) -> str:
        self._manual_stop = True
        self._restart_attempt = 0
        if not self._stop_child_process():
            return "当前没有由本页托管的隧道进程"
        return "已停止本页托管的隧道进程"

    async def ensure_running(self, hostname: str | None = None) -> str | None:
        if self._healing or self._manual_stop or self.any_job_running() or self.child_running():
            return None
        h = hostname or self.saved_hostname()
        if not self.has_local_config(h):
            return None
        self._healing = True
        try:
            svc = await self.detect_service()
            if svc["state"] == "running":
                return None
            if await probe_public_reachable(h):
                return None
            return self.start_run(h)
        finally:
            self._healing = False


tunnel_wizard = TunnelWizard()
atexit.register(lambda: tunnel_wizard.stop_run())
