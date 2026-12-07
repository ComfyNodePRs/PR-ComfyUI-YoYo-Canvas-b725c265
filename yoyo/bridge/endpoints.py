"""Muse bridge HTTP server on 127.0.0.1:3737 (ONLY /bridge/* + /healthz)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from aiohttp import web

from ..actions.common import attach_result_node, expand_home, get_node_row, get_project_row
from ..actions.records import record_generation_outcome
from ..actions.tools import deliver_generated_file, mark_node_failed
from ..config import get_projects_dir
from ..db import db_transaction, now_ms
from ..media.files import is_allowed_project_path
from .jobs import claim_bridge_job, get_bridge_job, list_pending_bridge_jobs, settle_bridge_job
from .profiles import authenticate_bridge, record_inactive_visit, record_invalid_token

logger = logging.getLogger("ComfyUI-YoYo-Canvas")

BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = 3737
MAX_RESULT_BYTES = 256 * 1024 * 1024
MAX_CHUNK_BYTES = 16 * 1024 * 1024
MEDIA_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".webm", ".mov", ".mp3", ".wav", ".m4a", ".ogg", ".aac"})
KIND_BY_JOB_KIND = {
    "task-image": "image",
    "direct-image": "image",
    "task-video": "video",
    "task-audio": "audio",
}

_BRIDGE_PORT_STATUS: dict[str, Any] = {"running": False, "port": BRIDGE_PORT, "error": None}
_BRIDGE_RUNNER: web.AppRunner | None = None
_CHUNK_LOCKS: dict[str, asyncio.Lock] = {}


def get_bridge_port_status() -> dict[str, Any]:
    return dict(_BRIDGE_PORT_STATUS)


def _presented_token(request: web.Request) -> str | None:
    tok = request.headers.get("x-bridge-token")
    if tok and tok.strip():
        return tok.strip()
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        b = auth[7:].strip()
        if b:
            return b
    return None


def _is_inside_dir(root: Path, target: Path) -> bool:
    r = os.path.normcase(str(root.resolve()))
    t = os.path.normcase(str(target.resolve()))
    return t == r or t.startswith(r + os.sep)


def _virtual_bridge_path(project_id: str, file_path: str) -> str:
    return str(get_projects_dir().resolve() / "_bridge" / project_id / os.path.basename(file_path))


def job_wire(job: dict[str, Any]) -> dict[str, Any]:
    try:
        payload = json.loads(job["payload"])
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}
    proj_root = get_projects_dir().resolve()
    pid = job.get("projectId") or ""
    img_fp = payload.get("imageFilePath")
    if isinstance(img_fp, str) and not _is_inside_dir(proj_root, Path(img_fp)):
        payload = {**payload, "imageFilePath": _virtual_bridge_path(pid, img_fp)}
    parsed = payload.get("parsed")
    if isinstance(parsed, dict) and isinstance(parsed.get("refs"), list):
        new_refs = []
        for ref in parsed["refs"]:
            if (
                isinstance(ref, dict)
                and not ref.get("relPath")
                and isinstance(ref.get("path"), str)
                and ref["path"].strip()
            ):
                new_refs.append(
                    {
                        **ref,
                        "relPath": f"_bridge/{pid}/{os.path.basename(ref['path'])}",
                        "path": _virtual_bridge_path(pid, ref["path"]),
                    }
                )
            else:
                new_refs.append(ref)
        payload = {**payload, "parsed": {**parsed, "refs": new_refs}}
    return {
        "jobId": job["jobId"],
        "kind": job["kind"],
        "status": job["status"],
        "projectId": job["projectId"],
        "nodeId": job["nodeId"],
        "expectsAction": job["expectsAction"],
        "payload": payload,
        "error": job["error"],
        "createdAt": job["createdAt"],
        "updatedAt": job["updatedAt"],
    }


def _auth_guard(request: web.Request) -> tuple[dict[str, Any] | None, web.Response | None]:
    tok = _presented_token(request)
    auth = authenticate_bridge(tok)
    if auth["state"] == "unconfigured":
        return None, web.json_response({"error": "bridge_not_configured"}, status=503)
    if auth["state"] == "invalid":
        # Only count as invalid token if caller actually presented a token (ignore unauthenticated probes)
        if tok:
            record_invalid_token()
        return None, web.json_response({"error": "invalid_bridge_token"}, status=401)
    return auth, None


async def handle_bridge_healthz(_request: web.Request) -> web.Response:
    # MUST NOT return "yoyo-local" (see plan P5)
    return web.json_response({"ok": True, "app": "yoyo-comfy-bridge"})


async def handle_bridge_pending(request: web.Request) -> web.Response:
    auth, err = _auth_guard(request)
    if err:
        return err
    assert auth is not None
    if not auth["isActive"]:
        record_inactive_visit(auth["profile"])
        return web.json_response({"jobs": [], "inactive": True})

    def _run() -> list[dict[str, Any]]:
        with db_transaction() as conn:
            return [job_wire(j) for j in list_pending_bridge_jobs(conn)]

    return web.json_response({"jobs": await asyncio.to_thread(_run)})


async def handle_bridge_ack_claim(request: web.Request) -> web.Response:
    auth, err = _auth_guard(request)
    if err:
        return err
    assert auth is not None
    try:
        body = await request.json() if request.can_read_body else {}
    except Exception:
        return web.json_response({"error": "invalid_json"}, status=400)
    job_id = body.get("jobId") if isinstance(body, dict) else None
    if not auth["isActive"]:
        return web.json_response({"jobId": job_id, "status": "inactive"})
    if not job_id:
        return web.json_response({"error": "jobId_required"}, status=400)

    def _run() -> tuple[dict[str, Any], int]:
        with db_transaction() as conn:
            existing = get_bridge_job(conn, str(job_id))
            if not existing:
                return {"error": "job_not_found"}, 404
            claimed = claim_bridge_job(conn, str(job_id))
            return {"jobId": job_id, "status": (claimed or existing)["status"]}, 200

    res, status = await asyncio.to_thread(_run)
    return web.json_response(res, status=status)


async def handle_bridge_files(request: web.Request) -> web.Response:
    _auth, err = _auth_guard(request)
    if err:
        return err
    raw_rel = request.match_info.get("rel", "")
    rel = unquote(raw_rel)
    m = re.match(r"^_bridge/([^/]+)/(.+)$", rel)
    if m:
        proj_id, sub_path = m.group(1), m.group(2)
        with db_transaction() as conn:
            proj = get_project_row(conn, proj_id)
        if not proj:
            return web.json_response({"error": "project_not_found"}, status=404)
        ws = expand_home(proj["workspace_dir"] or "").strip()
        if not ws or not is_allowed_project_path(ws):
            return web.json_response({"error": "invalid_project_workspace"}, status=403)
        root = Path(ws).resolve()
        full = (root / sub_path).resolve()
        if not _is_inside_dir(root, full):
            return web.json_response({"error": "path_outside_project"}, status=400)
    else:
        root = get_projects_dir().resolve()
        full = (root / rel).resolve()
        if not _is_inside_dir(root, full):
            return web.json_response({"error": "path_outside_projects"}, status=400)

    if not full.is_file():
        return web.json_response({"error": "file_not_found"}, status=404)

    file_size = full.stat().st_size
    ctype = mimetypes.guess_type(str(full))[0] or "application/octet-stream"
    range_hdr = request.headers.get("range")
    if range_hdr:
        rm = re.match(r"^bytes=([0-9]+)-([0-9]*)$", range_hdr.strip(), re.ASCII)
        if rm:
            start = int(rm.group(1))
            end = int(rm.group(2)) if rm.group(2) else file_size - 1
            if start >= file_size or end < start:
                return web.Response(status=416, headers={"Content-Range": f"bytes */{file_size}"})
            clamped_end = min(end, file_size - 1)
            length = clamped_end - start + 1

            def _read_slice() -> bytes:
                with open(full, "rb") as f:
                    f.seek(start)
                    return f.read(length)

            chunk = await asyncio.to_thread(_read_slice)
            return web.Response(
                body=chunk,
                status=206,
                headers={
                    "Content-Type": ctype,
                    "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes {start}-{clamped_end}/{file_size}",
                    "Content-Length": str(length),
                },
            )

    data = await asyncio.to_thread(full.read_bytes)
    return web.Response(
        body=data,
        headers={
            "Content-Type": ctype,
            "Accept-Ranges": "bytes",
            "Content-Length": str(file_size),
        },
    )


async def handle_bridge_fail(request: web.Request) -> web.Response:
    _auth, err = _auth_guard(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        body = {}
    job_id = body.get("jobId") if isinstance(body, dict) else None
    if not job_id:
        return web.json_response({"error": "jobId_required"}, status=400)
    error_msg = str(body.get("error") or "云端生成失败")[:1000]

    def _run() -> tuple[dict[str, Any], int, str | None]:
        with db_transaction() as conn:
            job = get_bridge_job(conn, str(job_id))
            if not job:
                return {"error": "job_not_found"}, 404, None
            if job["status"] in ("done", "failed"):
                return {"jobId": job["jobId"], "status": job["status"], "duplicate": True}, 200, None
            if job["nodeId"]:
                mark_node_failed(conn, job["nodeId"], error_msg, engine="muse")
            settled = settle_bridge_job(conn, job["jobId"], "failed", error_msg)
            return {"jobId": job["jobId"], "status": (settled or job)["status"]}, 200

    res, status = await asyncio.to_thread(_run)
    return web.json_response(res, status=status)


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


async def handle_bridge_result(request: web.Request) -> web.Response:
    _auth, err = _auth_guard(request)
    if err:
        return err

    ctype = request.headers.get("content-type") or ""
    is_json = "application/json" in ctype.lower()
    job_id = request.headers.get("x-job-id") or ""
    text_val: str | None = None
    if is_json:
        try:
            body = await request.json()
        except Exception:
            body = None
        if not isinstance(body, dict) or not body.get("jobId"):
            return web.json_response({"error": "jobId_required"}, status=400)
        job_id = str(body["jobId"])
        text_val = body["text"] if isinstance(body.get("text"), str) else None

    if not job_id:
        return web.json_response({"error": "jobId_required"}, status=400)

    def _get_job() -> dict[str, Any] | None:
        with db_transaction() as conn:
            return get_bridge_job(conn, job_id)

    job = await asyncio.to_thread(_get_job)
    if not job:
        return web.json_response({"error": "job_not_found"}, status=404)
    if job["status"] in ("done", "failed"):
        return web.json_response({"jobId": job_id, "status": job["status"], "duplicate": True})

    # Text result path
    if text_val is not None:
        if job["kind"] not in ("text", "prompt-reverse"):
            return web.json_response({"error": "job_kind_not_text"}, status=422)
        try:
            payload = json.loads(job["payload"])
        except Exception:
            payload = {}

        if not job["nodeId"]:
            return web.json_response({"error": "job_has_no_node"}, status=422)

        def _land_text() -> tuple[dict[str, Any], int]:
            with db_transaction() as conn:
                node = get_node_row(conn, job["nodeId"])
                if not node:
                    return {"error": "node_not_found"}, 404
                title = (payload.get("resultTitle") if isinstance(payload, dict) else None) or (
                    f"{node['title']} · 文本" if node["title"] else "生成文本"
                )
                res_row = attach_result_node(
                    conn, node, kind="text", title=title, content=text_val, prompt=text_val
                )
                ts = now_ms()
                conn.execute(
                    """
                    UPDATE canvas_nodes SET
                        status = 'success', gen_status = 'done', gen_error = NULL,
                        gen_started_at = NULL, gen_task_id = NULL, gen_claim_token = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (ts, node["id"]),
                )
                record_generation_outcome(
                    conn,
                    node,
                    status="done",
                    result_node_id=str(res_row["id"]),
                    gen_engine="muse",
                )
                settle_bridge_job(conn, job_id, "done")
                return {"jobId": job_id, "status": "done", "resultNodeId": res_row["id"]}, 200

        res, status = await asyncio.to_thread(_land_text)
        return web.json_response(res, status=status)

    # Media result path
    if not job["nodeId"]:
        return web.json_response({"error": "job_has_no_node"}, status=422)
    media_kind = KIND_BY_JOB_KIND.get(job["kind"])
    if not media_kind:
        return web.json_response({"error": "job_kind_not_media"}, status=422)

    def _get_node_proj() -> tuple[Any, Any]:
        with db_transaction() as conn:
            n = get_node_row(conn, job["nodeId"])
            p = get_project_row(conn, n["project_id"]) if n else None
            return n, p

    node, proj = await asyncio.to_thread(_get_node_proj)
    if not node:
        return web.json_response({"error": "node_not_found"}, status=404)
    if not proj:
        return web.json_response({"error": "project_not_found"}, status=404)

    raw_name = unquote(request.headers.get("x-file-name") or f"bridge-{job_id}.bin")
    base_name = os.path.basename(raw_name)
    if Path(base_name).suffix.lower() not in MEDIA_EXTS:
        return web.json_response({"error": "unsupported_media_extension"}, status=400)

    node_tag = (job["nodeId"] or job_id)[:8]
    file_name = base_name if base_name.startswith(f"{node_tag}-") else f"{node_tag}-{job_id[:8]}-{base_name}"
    ws_dir = Path(expand_home(proj["workspace_dir"])).resolve()
    ws_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = ws_dir / f".bridge-{job_id}.part"
    final_path = ws_dir / file_name
    title_hdr = request.headers.get("x-title")
    title = unquote(title_hdr) if title_hdr else None

    sha_hdr = (request.headers.get("x-content-sha256") or "").strip().lower()
    expected_sha: str | None = None
    if sha_hdr:
        if not re.match(r"^[0-9a-f]{64}$", sha_hdr):
            return web.json_response({"error": "invalid_checksum_header"}, status=400)
        expected_sha = sha_hdr

    chunk_idx_hdr = request.headers.get("x-chunk-index")
    chunk_tot_hdr = request.headers.get("x-chunk-total")

    if chunk_idx_hdr is not None or chunk_tot_hdr is not None:
        try:
            idx = int(chunk_idx_hdr or "")
            total = int(chunk_tot_hdr or "")
        except ValueError:
            return web.json_response({"error": "invalid_chunk_headers"}, status=400)
        if total < 1 or idx < 0 or idx >= total:
            return web.json_response({"error": "invalid_chunk_headers"}, status=400)

        count_path = Path(f"{tmp_path}.chunks")
        lock = _CHUNK_LOCKS.setdefault(job_id, asyncio.Lock())
        async with lock:
            received = 0
            if count_path.is_file():
                try:
                    received = int(count_path.read_text(encoding="utf-8").strip())
                except Exception:
                    received = 0
            if idx < received:
                return web.json_response(
                    {"jobId": job_id, "status": "chunk_received", "index": idx, "duplicate": True}
                )
            if idx > received:
                return web.json_response({"error": "chunk_out_of_order", "expected": received}, status=409)

            chunk_bytes = await request.read()
            if len(chunk_bytes) == 0:
                return web.json_response({"error": "empty_chunk"}, status=400)
            if len(chunk_bytes) > MAX_CHUNK_BYTES:
                return web.json_response({"error": "chunk_too_large"}, status=413)

            mode = "wb" if idx == 0 else "ab"
            with open(tmp_path, mode) as f:
                f.write(chunk_bytes)
            if tmp_path.stat().st_size > MAX_RESULT_BYTES:
                tmp_path.unlink(missing_ok=True)
                count_path.unlink(missing_ok=True)
                return web.json_response({"error": "result_too_large"}, status=413)
            received += 1
            count_path.write_text(str(received), encoding="utf-8")
            if idx < total - 1:
                return web.json_response({"jobId": job_id, "status": "chunk_received", "index": idx})
            count_path.unlink(missing_ok=True)
            _CHUNK_LOCKS.pop(job_id, None)
    else:
        # Stream single-shot body to disk
        written = 0
        with open(tmp_path, "wb") as f:
            async for chunk in request.content.iter_chunked(65536):
                written += len(chunk)
                if written > MAX_RESULT_BYTES:
                    f.close()
                    tmp_path.unlink(missing_ok=True)
                    return web.json_response({"error": "result_too_large"}, status=413)
                f.write(chunk)
        if written == 0:
            tmp_path.unlink(missing_ok=True)
            return web.json_response({"error": "empty_body"}, status=400)

    if expected_sha:
        actual = await asyncio.to_thread(_file_sha256, tmp_path)
        if actual != expected_sha:
            tmp_path.unlink(missing_ok=True)
            return web.json_response({"error": "checksum_mismatch"}, status=422)

    os.replace(tmp_path, final_path)

    def _land_media() -> tuple[dict[str, Any], int]:
        with db_transaction() as conn:
            res = deliver_generated_file(
                conn,
                node_id=job["nodeId"],
                file_path=str(final_path),
                kind=media_kind,
                title=title,
                engine="muse",
            )
            if res["status"] == "done":
                settle_bridge_job(conn, job_id, "done")
                return {"jobId": job_id, "status": "done", "resultNodeId": res["resultNodeId"]}, 200
            settle_bridge_job(conn, job_id, "failed", res.get("error") or "落地失败")
            return {"jobId": job_id, "status": "failed", "error": res.get("error")}, 422

    res, status = await asyncio.to_thread(_land_media)
    return web.json_response(res, status=status)


def create_bridge_app() -> web.Application:
    app = web.Application(client_max_size=MAX_RESULT_BYTES + 4 * 1024 * 1024)
    app.router.add_get("/healthz", handle_bridge_healthz)
    app.router.add_get("/bridge/pending", handle_bridge_pending)
    app.router.add_post("/bridge/ack-claim", handle_bridge_ack_claim)
    app.router.add_get("/bridge/files/{rel:.+}", handle_bridge_files)
    app.router.add_post("/bridge/result", handle_bridge_result)
    app.router.add_post("/bridge/fail", handle_bridge_fail)
    return app


async def start_bridge_site(host: str = BRIDGE_HOST, port: int = BRIDGE_PORT) -> bool:
    global _BRIDGE_RUNNER
    try:
        app = create_bridge_app()
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, host, port)
        await site.start()
        _BRIDGE_RUNNER = runner
        _BRIDGE_PORT_STATUS.update({"running": True, "port": port, "error": None})
        logger.info("[ComfyUI-YoYo-Canvas] Muse bridge listening on http://%s:%d", host, port)
        return True
    except OSError as exc:
        _BRIDGE_PORT_STATUS.update(
            {"running": False, "port": port, "error": f"端口 {port} 被其他程序占用（{exc}）"}
        )
        logger.warning(
            "[ComfyUI-YoYo-Canvas] Muse bridge unavailable: port %d already in use (%s)", port, exc
        )
        return False
    except Exception as exc:
        _BRIDGE_PORT_STATUS.update({"running": False, "port": port, "error": str(exc)})
        logger.warning("[ComfyUI-YoYo-Canvas] Muse bridge failed to start: %s", exc)
        return False
