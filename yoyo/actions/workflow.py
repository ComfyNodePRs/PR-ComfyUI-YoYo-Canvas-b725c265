"""Canvas actions for workflow nodes: listWorkflows, importWorkflow, runWorkflowNode."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from ..config import get_comfy_base_url
from ..db import db_transaction, now_ms
from ..workflows import (
    _format_comfy_node_errors,
    get_workflow_by_id,
    import_workflow,
    list_workflows_summary,
    prepare_workflow_execution,
    start_workflow_poll,
)
from . import register_action
from .common import get_node_row, get_project_row, req_str
from .tools import collect_inputs, mark_node_failed, resolve_usable_file


async def list_workflows(_args: dict[str, Any]) -> dict[str, Any]:
    return {"workflows": await asyncio.to_thread(list_workflows_summary)}


async def import_workflow_action(args: dict[str, Any]) -> dict[str, Any]:
    name = req_str(args, "name", min_len=1)
    raw_wf = args.get("workflow")
    api_override = args.get("api") if isinstance(args.get("api"), dict) else None
    summary = await asyncio.to_thread(import_workflow, name, raw_wf, api_override=api_override)
    return {"workflow": summary}


async def run_workflow_node(args: dict[str, Any]) -> dict[str, Any]:
    node_id = req_str(args, "nodeId", min_len=1)

    def _prepare() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str]:
        with db_transaction() as conn:
            node = get_node_row(conn, node_id)
            if not node or node["type"] != "workflow":
                raise RuntimeError("节点不存在或不是工作流节点")
            proj = get_project_row(conn, node["project_id"])
            if not proj:
                raise RuntimeError("项目不存在")
            try:
                cfg = json.loads(node["content"] or "{}")
            except Exception:
                cfg = {}
            wf_id = cfg.get("workflowId")
            if not wf_id:
                raise RuntimeError("请先在 Comfyui工作流 节点中选择一个工作流")
            wf = get_workflow_by_id(str(wf_id))
            if not wf:
                raise RuntimeError("关联的工作流不存在，可能已被移动或删除")
            bindings = cfg.get("bindings") if isinstance(cfg.get("bindings"), dict) else {}
            values = cfg.get("values") if isinstance(cfg.get("values"), dict) else {}

            inputs = collect_inputs(conn, node)
            upstream_by_id: dict[str, dict[str, Any]] = {}
            for u in inputs:
                fp = resolve_usable_file(conn, proj, u) if u["type"] in ("image", "video", "audio") else u["file_path"]
                upstream_by_id[u["id"]] = {
                    "id": u["id"],
                    "type": u["type"],
                    "title": u["title"],
                    "prompt": u["prompt"],
                    "content": u["content"],
                    "filePath": fp,
                }
            api_prompt, effective_prompt = prepare_workflow_execution(
                wf, node_id, bindings, values, upstream_by_id
            )
            return wf, cfg, api_prompt, effective_prompt

    try:
        wf, cfg, api_prompt, effective_prompt = await asyncio.to_thread(_prepare)
    except Exception as exc:
        err = str(exc)
        with db_transaction() as conn:
            mark_node_failed(conn, node_id, err, engine="workflow")
        return {"status": "failed", "error": err}

    base = get_comfy_base_url()
    try:
        async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
            resp = await client.post(
                f"{base}/prompt",
                json={"prompt": api_prompt, "client_id": "yoyo-canvas"},
            )
            data = resp.json() if resp.content else {}
            if resp.status_code == 400:
                err = _format_comfy_node_errors(data)
                with db_transaction() as conn:
                    mark_node_failed(conn, node_id, err, engine="workflow")
                return {"status": "failed", "error": err}
            if resp.status_code >= 400:
                err = f"提交工作流到 ComfyUI 失败（HTTP {resp.status_code}）"
                with db_transaction() as conn:
                    mark_node_failed(conn, node_id, err, engine="workflow")
                return {"status": "failed", "error": err}
            prompt_id = str(data.get("prompt_id") or "")
            if not prompt_id:
                raise RuntimeError("ComfyUI 未返回 prompt_id")
    except Exception as exc:
        err = f"无法连接 ComfyUI（{base}）：{exc}"
        with db_transaction() as conn:
            mark_node_failed(conn, node_id, err, engine="workflow")
        return {"status": "failed", "error": err}

    cfg["lastPromptId"] = prompt_id
    ts = now_ms()
    with db_transaction() as conn:
        conn.execute(
            """
            UPDATE canvas_nodes SET
                content = ?, status = 'loading', gen_status = 'working',
                gen_error = NULL, gen_started_at = ?, gen_task_id = ?, gen_kind = 'tool',
                updated_at = ?
            WHERE id = ?
            """,
            (json.dumps(cfg, ensure_ascii=False), ts, prompt_id, ts, node_id),
        )

    wf_outputs = wf.get("outputs") or []
    output_meta_by_id = {str(o["nodeId"]): o for o in wf_outputs if isinstance(o, dict) and o.get("nodeId")}
    raw_enabled = cfg.get("enabledOutputs")
    if isinstance(raw_enabled, list):
        enabled_output_ids = {str(x) for x in raw_enabled}
    elif output_meta_by_id:
        enabled_output_ids = {str(o["nodeId"]) for o in wf_outputs if isinstance(o, dict) and o.get("defaultEnabled", True)}
    else:
        enabled_output_ids = None

    start_workflow_poll(
        node_id,
        prompt_id,
        str(wf.get("name") or "Comfyui工作流"),
        effective_prompt=effective_prompt,
        output_meta_by_id=output_meta_by_id,
        enabled_output_ids=enabled_output_ids,
    )
    return {"status": "working", "error": None}


def register_workflow_actions() -> None:
    register_action("listWorkflows", list_workflows)
    register_action("importWorkflow", import_workflow_action)
    register_action("runWorkflowNode", run_workflow_node)
