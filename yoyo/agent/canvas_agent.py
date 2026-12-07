"""Canvas Agent HTTP handlers: SSE /agent/chat (native tool calling + Muse bridge), config, history, skills."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from typing import Any

from aiohttp import web

from ..actions.common import expand_home, get_node_row
from ..bridge.endpoints import set_agent_turn_settler
from ..bridge.jobs import create_bridge_job
from ..db import db_transaction
from .llm_client import fetch_models, stream_llm, test_profile_connection
from .storage import (
    BUILTIN_MUSE_ID,
    activate_agent_profile,
    activate_history_session,
    delete_agent_profile,
    delete_history_session,
    delete_skill,
    get_masked_config,
    load_agent_config,
    load_history,
    load_skills,
    save_history_session,
    save_skill,
    toggle_skill,
    upsert_agent_profile,
)
from .tools import (
    AGENT_TOOLS,
    WRITE_TOOL_NAMES,
    encode_image_for_vlm,
    execute_read_tool,
    queue_write_tool,
)

logger = logging.getLogger("ComfyUI-YoYo-Canvas")

MAX_AGENT_ROUNDS = 8

_ACTIVE_TURNS: dict[str, dict[str, Any]] = {}


def settle_agent_bridge_turn(turn_id: str, outcome: dict[str, Any]) -> None:
    turn = _ACTIVE_TURNS.get(turn_id)
    if not turn:
        return
    if outcome.get("ok"):
        parsed = parse_agent_json_response(str(outcome.get("text") or ""))
        turn["status"] = "done"
        turn["reply"] = parsed["reply"]
        turn["operations"] = parsed["operations"]
    else:
        turn["status"] = "error"
        turn["error"] = str(outcome.get("error") or "Muse 对话失败")
    ev = turn.get("event")
    if isinstance(ev, asyncio.Event):
        ev.set()


set_agent_turn_settler(settle_agent_bridge_turn)


def parse_agent_json_response(text: str) -> dict[str, Any]:
    """Parse Muse bridge JSON fallback {reply, operations}."""
    raw = text.strip()
    m = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", raw)
    candidate = m.group(1) if m else raw
    try:
        obj = json.loads(candidate)
        if isinstance(obj, dict):
            reply = str(obj.get("reply") or raw)
            ops = obj.get("operations") if isinstance(obj.get("operations"), list) else []
            return {"reply": reply, "operations": ops}
    except Exception:
        pass
    return {"reply": raw, "operations": []}


def build_agent_system_prompt(canvas_context: str, skills: list[dict[str, Any]]) -> str:
    enabled_skills = [s for s in skills if s.get("enabled")]
    skill_block = ""
    if enabled_skills:
        lines = [
            f"- ${s['slug']} ({s['name']}): {s.get('description', '')}\n  {s.get('instructions', '')}"
            for s in enabled_skills
        ]
        skill_block = "\n\n已启用的本地技能（Skills）：\n" + "\n".join(lines)

    return (
        "你是 YoYo画布 的智能创作助手。你可以通过工具查看画布、资产库、提示词库和已发布的 ComfyUI 工作流，"
        "并通过写工具编排节点与连线。\n"
        "核心规则：\n"
        "1. 连线方向始终从「输入/参考节点」指向「生成/工具/工作流节点」（fromNodeId -> toNodeId）。\n"
        "2. 创建工作流节点前，先调用 list_workflows 获取准确的 workflowId 与端口名（ports[].name 即 YoYo 输入节点的 name）；"
        "运行工作流节点（trigger_generate）前，必须用 bind_workflow_port 绑定所有必需端口。\n"
        "3. 写工具调用返回 queued 后，你可以继续用返回的 tempId 进行 connect、bind_workflow_port 或 trigger_generate。\n"
        "4. 为图像/视频节点编写提示词时，写成可直接用于生成的具体画面描述，并在最终回复（reply）中列出提示词全文。\n"
        f"{skill_block}\n\n"
        f"当前画布上下文：\n{canvas_context or '（空画布）'}"
    )


def _to_llm_profile(prof: dict[str, Any]) -> dict[str, Any]:
    return {
        "provider": prof.get("provider", "openai"),
        "base_url": prof.get("baseUrl", ""),
        "api_key": prof.get("apiKey", ""),
        "model": prof.get("model", ""),
        "max_tokens": 4096,
        "temperature": 0.4,
    }


def _sse_chunk(event: str, data: Any) -> bytes:
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n".encode("utf-8")


async def handle_agent_config_get(_request: web.Request) -> web.Response:
    return web.json_response(await asyncio.to_thread(get_masked_config))


async def handle_agent_config_op(request: web.Request) -> web.Response:
    op = request.match_info.get("op", "")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return web.json_response({"error": "请求体必须是对象"}, status=400)
    try:
        if op == "save":
            prof = await asyncio.to_thread(upsert_agent_profile, body)
            return web.json_response({"ok": True, "profile": prof, **get_masked_config()})
        if op == "activate":
            pid = await asyncio.to_thread(activate_agent_profile, str(body.get("id") or ""))
            return web.json_response({"ok": True, "activeProfileId": pid})
        if op == "delete":
            await asyncio.to_thread(delete_agent_profile, str(body.get("id") or ""))
            return web.json_response({"ok": True, **get_masked_config()})
        return web.json_response({"error": f"unknown config op: {op}"}, status=404)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)


async def handle_agent_models(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "无效 JSON"}, status=400)
    api_key = str(body.get("apiKey") or "").strip()
    if (not api_key or "••••" in api_key) and body.get("id"):
        cfg = load_agent_config()
        found = next((p for p in cfg["profiles"] if p["id"] == body["id"]), None)
        if found:
            api_key = str(found.get("apiKey") or "")
    prof = {
        "provider": body.get("provider") or "openai",
        "base_url": body.get("baseUrl") or "",
        "api_key": api_key,
    }
    try:
        models = await fetch_models(prof)
        return web.json_response({"ok": True, "models": models})
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)


async def handle_agent_test(request: web.Request) -> web.Response:
    t0 = time.monotonic()
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "无效 JSON"}, status=400)
    if body.get("provider") == "muse" or body.get("id") == BUILTIN_MUSE_ID:
        return web.json_response({"ok": True, "message": "Muse 桥通道就绪", "latencyMs": 1})
    api_key = str(body.get("apiKey") or "").strip()
    if (not api_key or "••••" in api_key) and body.get("id"):
        cfg = load_agent_config()
        found = next((p for p in cfg["profiles"] if p["id"] == body["id"]), None)
        if found:
            api_key = str(found.get("apiKey") or "")
    prof = {
        "provider": body.get("provider") or "openai",
        "base_url": body.get("baseUrl") or "",
        "api_key": api_key,
        "model": body.get("model") or "",
    }
    try:
        res = await test_profile_connection(prof)
        ms = int((time.monotonic() - t0) * 1000)
        return web.json_response({"ok": True, "message": f"连接成功：{res.get('reply', 'OK')}", "latencyMs": ms})
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        return web.json_response({"ok": False, "error": str(exc), "latencyMs": ms})


async def handle_agent_chat(request: web.Request) -> web.StreamResponse:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "无效 JSON"}, status=400)

    project_id = body.get("projectId")
    canvas_context = str(body.get("canvasContext") or "")
    raw_messages = body.get("messages") if isinstance(body.get("messages"), list) else []
    selected_node_ids = body.get("selectedNodeIds") if isinstance(body.get("selectedNodeIds"), list) else []
    profile_id = body.get("profileId")

    cfg = load_agent_config()
    target_id = profile_id or cfg["activeProfileId"]
    prof = next((p for p in cfg["profiles"] if p["id"] == target_id), cfg["profiles"][0])
    skills = load_skills()
    sys_prompt = build_agent_system_prompt(canvas_context, skills)

    turn_id = str(uuid.uuid4())
    cancel_ev = asyncio.Event()
    _ACTIVE_TURNS[turn_id] = {
        "status": "running",
        "cancel": cancel_ev,
        "event": asyncio.Event(),
        "reply": "",
        "operations": [],
        "error": None,
    }

    resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )
    await resp.prepare(request)

    try:
        # Muse bridge fallback path (no native tool calling)
        if prof.get("provider") == "muse":
            last_user = ""
            for m in reversed(raw_messages):
                if isinstance(m, dict) and m.get("role") == "user":
                    last_user = str(m.get("content") or "")
                    break
            prompt_text = (
                f"{sys_prompt}\n\n请以 JSON 格式输出 `{{\"reply\": \"...\", \"operations\": [...]}}`。\n"
                f"用户需求：{last_user}"
            )
            with db_transaction() as conn:
                create_bridge_job(
                    conn,
                    kind="text",
                    project_id=project_id,
                    payload={"prompt": prompt_text, "agentTurnId": turn_id},
                )
            await resp.write(_sse_chunk("thinking", {"text": "已提交给云端 Muse 桥处理…", "turnId": turn_id}))
            turn = _ACTIVE_TURNS[turn_id]
            done_ev: asyncio.Event = turn["event"]
            # Wait up to 120s for cloud bridge or cancellation
            wait_done = asyncio.create_task(done_ev.wait())
            wait_cancel = asyncio.create_task(cancel_ev.wait())
            _done, pending = await asyncio.wait(
                [wait_done, wait_cancel], timeout=120.0, return_when=asyncio.FIRST_COMPLETED
            )
            for p in pending:
                p.cancel()
            if cancel_ev.is_set():
                await resp.write(_sse_chunk("error", {"error": "已取消"}))
            elif turn["status"] == "done":
                await resp.write(_sse_chunk("done", {"reply": turn["reply"], "operations": turn["operations"]}))
            else:
                await resp.write(_sse_chunk("error", {"error": turn.get("error") or "Muse 桥响应超时"}))
            return resp

        # Native OpenAI / Anthropic tool-calling path
        llm_messages: list[dict[str, Any]] = []
        for m in raw_messages:
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            if role in ("user", "assistant"):
                llm_messages.append({"role": role, "text": str(m.get("content") or "")})

        # Attach vision images from selected image nodes onto the last user message
        if selected_node_ids and llm_messages and llm_messages[-1]["role"] == "user":
            vision_imgs: list[dict[str, str]] = []
            with db_transaction() as conn:
                for nid in selected_node_ids[:4]:
                    row = get_node_row(conn, str(nid))
                    if row and row["type"] in ("image", "image-mask") and row["file_path"]:
                        enc = encode_image_for_vlm(expand_home(row["file_path"]))
                        if enc:
                            vision_imgs.append(enc)
            if vision_imgs:
                llm_messages[-1]["images"] = vision_imgs

        operations: list[dict[str, Any]] = []
        final_reply_parts: list[str] = []
        llm_prof = _to_llm_profile(prof)

        for _round in range(MAX_AGENT_ROUNDS):
            if cancel_ev.is_set():
                break
            round_text: list[str] = []
            round_tool_calls: list[dict[str, Any]] = []

            async for ev in stream_llm(llm_prof, sys_prompt, llm_messages, AGENT_TOOLS, cancel_ev):
                if cancel_ev.is_set():
                    break
                if ev.kind == "thinking_delta" and ev.text:
                    await resp.write(_sse_chunk("thinking", {"text": ev.text, "turnId": turn_id}))
                elif ev.kind == "text_delta" and ev.text:
                    round_text.append(ev.text)
                    await resp.write(_sse_chunk("delta", {"text": ev.text, "turnId": turn_id}))
                elif ev.kind == "tool_call" and ev.tool_call is not None:
                    round_tool_calls.append(
                        {
                            "id": ev.tool_call.id,
                            "name": ev.tool_call.name,
                            "arguments": ev.tool_call.arguments,
                        }
                    )

            if round_text:
                final_reply_parts = round_text

            if not round_tool_calls or cancel_ev.is_set():
                break

            llm_messages.append(
                {
                    "role": "assistant",
                    "text": "".join(round_text),
                    "tool_calls": round_tool_calls,
                }
            )
            for tc in round_tool_calls:
                tname = tc["name"]
                targs = tc["arguments"] if isinstance(tc["arguments"], dict) else {}
                if tname in WRITE_TOOL_NAMES:
                    result = queue_write_tool(tname, targs, operations)
                else:
                    result = await asyncio.to_thread(execute_read_tool, tname, targs, project_id)
                llm_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "name": tname,
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )

        if cancel_ev.is_set():
            await resp.write(_sse_chunk("error", {"error": "已取消"}))
        else:
            reply_text = "".join(final_reply_parts).strip() or ("已规划画布操作。" if operations else "")
            _ACTIVE_TURNS[turn_id]["status"] = "done"
            _ACTIVE_TURNS[turn_id]["reply"] = reply_text
            _ACTIVE_TURNS[turn_id]["operations"] = operations
            await resp.write(_sse_chunk("done", {"reply": reply_text, "operations": operations}))
    except Exception as exc:
        logger.exception("[agent] chat error")
        await resp.write(_sse_chunk("error", {"error": str(exc)}))
    finally:
        try:
            await resp.write_eof()
        except Exception:
            pass
    return resp


async def handle_agent_turn_get(request: web.Request) -> web.Response:
    turn_id = request.query.get("turnId", "")
    turn = _ACTIVE_TURNS.get(turn_id)
    if not turn:
        return web.json_response({"status": "not_found"}, status=404)
    return web.json_response(
        {
            "status": turn["status"],
            "reply": turn["reply"],
            "operations": turn["operations"],
            "error": turn["error"],
        }
    )


async def handle_agent_turn_cancel(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        body = {}
    turn_id = body.get("turnId") if isinstance(body, dict) else None
    if turn_id and turn_id in _ACTIVE_TURNS:
        _ACTIVE_TURNS[turn_id]["cancel"].set()
        _ACTIVE_TURNS[turn_id]["status"] = "cancelled"
    else:
        for t in _ACTIVE_TURNS.values():
            t["cancel"].set()
    return web.json_response({"ok": True})


async def handle_agent_history_get(request: web.Request) -> web.Response:
    pid = request.query.get("projectId", "default")
    return web.json_response(await asyncio.to_thread(load_history, pid))


async def handle_agent_history_op(request: web.Request) -> web.Response:
    op = request.match_info.get("op", "")
    try:
        body = await request.json()
    except Exception:
        body = {}
    pid = str(body.get("projectId") or "default")
    if op == "save":
        session = body.get("session") if isinstance(body.get("session"), dict) else body
        return web.json_response(await asyncio.to_thread(save_history_session, pid, session))
    if op == "activate":
        return web.json_response(
            await asyncio.to_thread(activate_history_session, pid, str(body.get("sessionId") or body.get("id") or ""))
        )
    if op == "delete":
        return web.json_response(
            await asyncio.to_thread(delete_history_session, pid, str(body.get("sessionId") or body.get("id") or ""))
        )
    return web.json_response({"error": f"unknown history op: {op}"}, status=404)


async def handle_agent_skills_get(_request: web.Request) -> web.Response:
    return web.json_response({"skills": await asyncio.to_thread(load_skills)})


async def handle_agent_skills_op(request: web.Request) -> web.Response:
    op = request.match_info.get("op", "")
    try:
        body = await request.json()
    except Exception:
        body = {}
    if op == "save":
        item = await asyncio.to_thread(save_skill, body)
        return web.json_response({"ok": True, "skill": item})
    if op == "toggle":
        skills = await asyncio.to_thread(toggle_skill, str(body.get("id") or ""), bool(body.get("enabled", True)))
        return web.json_response({"ok": True, "skills": skills})
    if op == "delete":
        skills = await asyncio.to_thread(delete_skill, str(body.get("id") or ""))
        return web.json_response({"ok": True, "skills": skills})
    if op == "extract":
        draft = {
            "slug": "custom-skill",
            "name": "自定义创作技能",
            "description": "从当前对话/画布提取的创作规范",
            "defaultPrompt": "",
            "instructions": str(body.get("canvasContext") or "")[:600] or "按用户风格保持画面一致。",
        }
        return web.json_response({"ok": True, "draft": draft})
    return web.json_response({"error": f"unknown skills op: {op}"}, status=404)


def register_agent_routes(routes: web.RouteTableDef) -> None:
    routes.get("/yoyo_canvas/agent/config")(handle_agent_config_get)
    routes.post("/yoyo_canvas/agent/config/{op}")(handle_agent_config_op)
    routes.post("/yoyo_canvas/agent/models")(handle_agent_models)
    routes.post("/yoyo_canvas/agent/test")(handle_agent_test)
    routes.post("/yoyo_canvas/agent/chat")(handle_agent_chat)
    routes.get("/yoyo_canvas/agent/turn")(handle_agent_turn_get)
    routes.post("/yoyo_canvas/agent/turn/cancel")(handle_agent_turn_cancel)
    routes.get("/yoyo_canvas/agent/history")(handle_agent_history_get)
    routes.post("/yoyo_canvas/agent/history/{op}")(handle_agent_history_op)
    routes.get("/yoyo_canvas/agent/skills")(handle_agent_skills_get)
    routes.post("/yoyo_canvas/agent/skills/{op}")(handle_agent_skills_op)
