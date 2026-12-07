"""100% Python port of G:/YoYo-Local-For-Muse/local/bridge-admin.ts API & admin page."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from pathlib import Path
from typing import Any

from aiohttp import web

from ..db import db_transaction, now_ms
from .admin_html import (
    handle_admin_activate,
    handle_admin_add,
    handle_admin_delete,
    handle_admin_page,
    handle_admin_rename,
    handle_admin_tunnel_action,
)
from .endpoints import get_bridge_port_status
from .jobs import bridge_job_counts
from .profiles import (
    activate_profile,
    add_profile,
    delete_profile,
    effective_profiles,
    get_bridge_telemetry,
    mask_token,
    profile_last_seen_at,
    rename_profile,
)
from .tunnel import is_valid_hostname, tunnel_wizard

logger = logging.getLogger("ComfyUI-YoYo-Canvas")

SUMMARY_TTL_MS = 12_000
_CACHED_TUNNEL_STATUS: dict[str, Any] | None = None


def invalidate_summary_cache() -> None:
    global _CACHED_TUNNEL_STATUS
    _CACHED_TUNNEL_STATUS = None


def parse_cloudflared_config(config_path: Path) -> dict[str, Any]:
    """Line-based safety validator for cloudflared config.yml."""
    if not config_path.is_file():
        return {"exists": False, "ingressOk": False, "hostname": "", "reason": "未找到 cloudflared 配置文件"}
    text = config_path.read_text(encoding="utf-8", errors="ignore")
    lines = text.splitlines()
    in_ingress = False
    rules: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if re.match(r"^ingress\s*:", stripped):
            in_ingress = True
            continue
        if in_ingress and not raw[0].isspace() and not stripped.startswith("-"):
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
        return {"exists": True, "ingressOk": False, "hostname": "", "reason": "config.yml 缺少 ingress 规则"}

    bridge_rule = None
    hostname = ""
    for r in rules:
        svc = r.get("service", "")
        path = r.get("path", "")
        if "3737" in svc and ("/bridge/" in path or path == "^/bridge/.*"):
            bridge_rule = r
            hostname = r.get("hostname", "")
            break

    last_rule = rules[-1]
    has_404 = "http_status:404" in last_rule.get("service", "")
    unsafe = any(
        r is not last_rule and "3737" not in r.get("service", "") and "http_status:404" not in r.get("service", "")
        for r in rules
    )
    ingress_ok = bool(bridge_rule) and has_404 and not unsafe
    reason = None
    if not bridge_rule:
        reason = "缺少 path: ^/bridge/.* -> http://localhost:3737 规则"
    elif not has_404:
        reason = "ingress 最后一条规则必须是 http_status:404"
    elif unsafe:
        reason = "检测到指向非 3737 端口的规则，已拒绝以防暴露 ComfyUI"

    return {"exists": True, "ingressOk": ingress_ok, "hostname": hostname, "reason": reason}


async def _get_diagnosis(force_fresh: bool = False) -> dict[str, Any]:
    global _CACHED_TUNNEL_STATUS
    hostname = tunnel_wizard.saved_hostname()
    eff = effective_profiles()
    active = next((p for p in eff["profiles"] if p["id"] == eff["activeProfileId"]), None)
    now = now_ms()
    use_cache = (
        not force_fresh
        and not tunnel_wizard.any_job_running()
        and _CACHED_TUNNEL_STATUS is not None
        and _CACHED_TUNNEL_STATUS["hostname"] == hostname
        and (now - _CACHED_TUNNEL_STATUS["at"]) < SUMMARY_TTL_MS
    )
    cached_st = _CACHED_TUNNEL_STATUS["status"] if use_cache and _CACHED_TUNNEL_STATUS else None
    diagnosis = await tunnel_wizard.diagnose(
        hostname,
        active_profile=active,
        profile_last_seen_at=profile_last_seen_at(active["id"]) if active else None,
        env_driven=eff["envDriven"],
        telemetry=get_bridge_telemetry(),
        cached_status=cached_st,
    )
    if not use_cache and diagnosis["state"] != "connecting":
        _CACHED_TUNNEL_STATUS = {"hostname": hostname, "at": now, "status": diagnosis["status"]}
    return {"hostname": hostname, "eff": eff, "active": active, "diagnosis": diagnosis}


async def handle_bridge_summary(_request: web.Request) -> web.Response:
    res = await _get_diagnosis(False)
    hostname = res["hostname"]
    active = res["active"]
    diagnosis = res["diagnosis"]
    port_st = get_bridge_port_status()
    return web.json_response(
        {
            "state": diagnosis["state"],
            "label": diagnosis["label"],
            "summary": diagnosis["summary"],
            "hostname": hostname,
            "activeProfile": (
                {
                    "id": active["id"],
                    "label": active["label"],
                    "maskedToken": mask_token(active["token"]),
                    "lastSeenAt": profile_last_seen_at(active["id"]),
                    "everConnectedAt": active.get("everConnectedAt"),
                }
                if active
                else None
            ),
            "jobRunning": tunnel_wizard.any_job_running(),
            "bridgePortStatus": port_st,
        }
    )


async def handle_bridge_state(_request: web.Request) -> web.Response:
    res = await _get_diagnosis(False)
    hostname = res["hostname"]
    eff = res["eff"]
    diagnosis = res["diagnosis"]

    def _counts() -> dict[str, int]:
        with db_transaction() as conn:
            return bridge_job_counts(conn)

    counts = await asyncio.to_thread(_counts)
    return web.json_response(
        {
            "hostname": hostname,
            "envDriven": eff["envDriven"],
            "activeProfileId": eff["activeProfileId"],
            "profiles": [
                {
                    "id": p["id"],
                    "label": p["label"],
                    "maskedToken": mask_token(p["token"]),
                    "createdAt": p["createdAt"],
                    "lastSeenAt": profile_last_seen_at(p["id"]),
                    "everConnectedAt": p.get("everConnectedAt"),
                }
                for p in eff["profiles"]
            ],
            "diagnosis": {
                "state": diagnosis["state"],
                "label": diagnosis["label"],
                "summary": diagnosis["summary"],
                "canAutoFix": diagnosis["canAutoFix"],
                "layers": diagnosis["layers"],
            },
            "jobs": tunnel_wizard.list_jobs(),
            "tunnelLogTail": tunnel_wizard.tunnel_log_tail(),
            "counts": {"queued": counts["queued"], "claimed": counts["claimed"]},
            "telemetry": get_bridge_telemetry(),
            "childRunning": tunnel_wizard.child_running(),
            "manualStop": tunnel_wizard.is_manually_stopped(),
        }
    )


async def handle_bridge_diagnose(_request: web.Request) -> web.Response:
    invalidate_summary_cache()
    res = await _get_diagnosis(True)
    diag = res["diagnosis"]
    return web.json_response(
        {
            "diagnosis": {
                "state": diag["state"],
                "label": diag["label"],
                "summary": diag["summary"],
                "canAutoFix": diag["canAutoFix"],
                "layers": diag["layers"],
            }
        }
    )


async def handle_bridge_wizard_start(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    hostname = str(body.get("hostname") or "").strip().lower()
    if not is_valid_hostname(hostname):
        return web.json_response(
            {"error": "子域名格式不对：只许字母、数字、点、连字符，且至少含一个点"},
            status=400,
        )
    label = str(body.get("label") or "").strip() or "主账号"
    invalidate_summary_cache()
    tunnel_wizard.save_hostname(hostname)

    plain_token: str | None = None
    eff = effective_profiles()
    active_id = eff["activeProfileId"]
    if not eff["envDriven"]:
        existing = next((p for p in eff["profiles"] if p["label"] == label), None)
        if existing:
            activate_profile(existing["id"])
            active_id = existing["id"]
            plain_token = existing["token"]
        else:
            created = add_profile(label)
            activate_profile(created["id"])
            active_id = created["id"]
            plain_token = created["token"]
    else:
        plain_token = eff["profiles"][0]["token"] if eff["profiles"] else None

    job = tunnel_wizard.start_auto_setup(hostname, plain_token)
    return web.json_response(
        {
            "job": job,
            "hostname": hostname,
            "activeProfileId": active_id,
            "plainToken": plain_token,
        }
    )


async def handle_bridge_fix(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    hostname = tunnel_wizard.saved_hostname()
    invalidate_summary_cache()
    eff = effective_profiles()
    active = next((p for p in eff["profiles"] if p["id"] == eff["activeProfileId"]), None)

    fix_id = str(body.get("fixId") or "auto-safe")
    if fix_id == "auto-safe":
        res = await _get_diagnosis(True)
        first_fix = next(
            (
                l["fixAction"]
                for l in res["diagnosis"]["layers"]
                if l["status"] == "error"
                and l["fixAction"]
                and not l["fixAction"].get("dangerous")
                and l["fixAction"]["id"] != "goto-wizard"
            ),
            None,
        )
        if not first_fix:
            return web.json_response(
                {"ok": False, "message": "没有可自动修复的安全项，请查看下方逐层说明"}
            )
        fix_id = first_fix["id"]

    if fix_id.startswith("activate-profile:"):
        target_id = fix_id[len("activate-profile:") :]
        try:
            activate_profile(target_id)
            return web.json_response({"ok": True, "message": "已切换当前启用账号"})
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    if fix_id == "stop-tunnel":
        return web.json_response({"ok": True, "message": tunnel_wizard.stop_run()})

    if fix_id == "overwrite-dns" and not body.get("confirm"):
        return web.json_response(
            {"error": "覆盖写解析需要确认", "needsConfirm": True}, status=400
        )

    try:
        applied = await tunnel_wizard.apply_fix(
            fix_id, hostname, active["token"] if active else None
        )
        return web.json_response(applied, status=200 if applied.get("ok") else 400)
    except Exception as exc:
        return web.json_response({"ok": False, "message": str(exc)}, status=400)


async def handle_bridge_profile_action(request: web.Request) -> web.Response:
    op = request.match_info.get("op", "")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    try:
        if op == "add":
            invalidate_summary_cache()
            label_arg = str(body.get("label") or "").strip() or None
            prof = await asyncio.to_thread(add_profile, label_arg)
            return web.json_response(
                {
                    "profile": {
                        "id": prof["id"],
                        "label": prof["label"],
                        "maskedToken": mask_token(prof["token"]),
                        "createdAt": prof["createdAt"],
                    },
                    "plainToken": prof["token"],
                }
            )
        if op == "activate":
            pid = str(body.get("id") or "")
            if not pid:
                return web.json_response({"error": "缺少 id"}, status=400)
            invalidate_summary_cache()
            await asyncio.to_thread(activate_profile, pid)
            return web.json_response({"ok": True})
        if op == "rename":
            pid = str(body.get("id") or "")
            if not pid:
                return web.json_response({"error": "缺少 id"}, status=400)
            await asyncio.to_thread(rename_profile, pid, str(body.get("label") or ""))
            return web.json_response({"ok": True})
        if op == "delete":
            pid = str(body.get("id") or "")
            if not pid:
                return web.json_response({"error": "缺少 id"}, status=400)
            invalidate_summary_cache()
            await asyncio.to_thread(delete_profile, pid)
            return web.json_response({"ok": True})
        return web.json_response({"error": "not_found"}, status=404)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)


async def handle_bridge_tunnel_compat(request: web.Request) -> web.Response:
    cfg_path = tunnel_wizard.cf_config_path()
    parsed = parse_cloudflared_config(cfg_path)
    if request.method == "GET":
        svc = await tunnel_wizard.detect_service()
        return web.json_response(
            {
                "configPath": str(cfg_path),
                "ingressOk": parsed["ingressOk"],
                "hostname": parsed["hostname"] or tunnel_wizard.saved_hostname(),
                "reason": parsed.get("reason"),
                "running": tunnel_wizard.child_running() or svc["state"] == "running",
                "serviceInstalled": svc["state"] in ("running", "stopped"),
                "bridgePortStatus": get_bridge_port_status(),
            }
        )
    try:
        body = await request.json()
    except Exception:
        body = {}
    op = body.get("op") if isinstance(body, dict) else None
    if op == "start":
        if not parsed["ingressOk"]:
            return web.json_response(
                {"error": f"拒绝启动隧道：{parsed.get('reason') or 'ingress 安全校验未通过'}"},
                status=400,
            )
        msg = tunnel_wizard.start_run()
        invalidate_summary_cache()
        return web.json_response({"ok": True, "message": msg})
    if op == "stop":
        msg = tunnel_wizard.stop_run()
        invalidate_summary_cache()
        return web.json_response({"ok": True, "message": msg})
    return web.json_response({"error": "op 必须是 start 或 stop"}, status=400)


async def handle_bridge_admin_page(_request: web.Request) -> web.Response:
    res = await _get_diagnosis(False)
    diag = res["diagnosis"]
    rows_html = "".join(
        f"<div style='padding:10px 14px;border:1px solid #2a2d36;border-radius:8px;margin-bottom:8px;background:#181a20'>"
        f"<strong>[{html.escape(l['status'].upper())}] {html.escape(l['title'])}</strong>"
        f"<div style='color:#9ca3af;margin-top:4px;font-size:13px'>{html.escape(l['detail'])}</div></div>"
        for l in diag["layers"]
    )
    logs_html = html.escape("\n".join(tunnel_wizard.tunnel_log_tail(40)) or "（暂无托管进程日志）")
    body = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"/><title>YoYo桥高级状态页</title></head>
<body style="background:#0f1115;color:#e5e7eb;font-family:system-ui,sans-serif;max-width:780px;margin:32px auto;padding:0 16px">
  <h2>YoYo桥高级诊断与日志</h2>
  <p style="color:#9ca3af">当前状态：<strong>{html.escape(diag['label'])}</strong> · 域名：<code>{html.escape(res['hostname'])}</code></p>
  {rows_html}
  <h3>最近托管隧道日志</h3>
  <pre style="background:#181a20;border:1px solid #2a2d36;border-radius:8px;padding:12px;overflow:auto;font-size:12px">{logs_html}</pre>
</body></html>"""
    return web.Response(text=body, content_type="text/html", charset="utf-8")


async def ensure_tunnel_running_on_boot() -> None:
    try:
        eff = effective_profiles()
        if not eff["profiles"]:
            return
        msg = await tunnel_wizard.ensure_running()
        if msg:
            logger.info("[ComfyUI-YoYo-Canvas] %s", msg)
    except Exception as exc:
        logger.warning("[ComfyUI-YoYo-Canvas] Auto-start tunnel skipped: %s", exc)


def register_bridge_admin_routes(routes: web.RouteTableDef) -> None:
    routes.get("/yoyo_canvas/bridge-admin")(handle_admin_page)
    routes.get("/yoyo_canvas/bridge-admin/")(handle_admin_page)
    routes.post("/yoyo_canvas/bridge-admin/add")(handle_admin_add)
    routes.post("/yoyo_canvas/bridge-admin/rename")(handle_admin_rename)
    routes.post("/yoyo_canvas/bridge-admin/activate")(handle_admin_activate)
    routes.post("/yoyo_canvas/bridge-admin/delete")(handle_admin_delete)
    routes.post("/yoyo_canvas/bridge-admin/tunnel/{action}")(handle_admin_tunnel_action)
    routes.get("/yoyo_canvas/bridge-admin/api/summary")(handle_bridge_summary)
    routes.get("/yoyo_canvas/bridge-admin/api/state")(handle_bridge_state)
    routes.post("/yoyo_canvas/bridge-admin/api/diagnose")(handle_bridge_diagnose)
    routes.post("/yoyo_canvas/bridge-admin/api/wizard/start")(handle_bridge_wizard_start)
    routes.post("/yoyo_canvas/bridge-admin/api/fix")(handle_bridge_fix)
    routes.post("/yoyo_canvas/bridge-admin/api/profiles/{op}")(handle_bridge_profile_action)
    routes.get("/yoyo_canvas/bridge-admin/api/tunnel")(handle_bridge_tunnel_compat)
    routes.post("/yoyo_canvas/bridge-admin/api/tunnel")(handle_bridge_tunnel_compat)
