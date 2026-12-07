"""Canvas Agent tool definitions (read tools executed server-side; write tools queued as operations)."""

from __future__ import annotations

import base64
import io
import uuid
from pathlib import Path
from typing import Any

from PIL import Image

from ..actions.common import get_node_row
from ..db import db_transaction
from ..workflows import list_workflows_summary

NODE_TYPE_ENUM = [
    "image",
    "video",
    "text",
    "audio",
    "config",
    "group",
    "video-frames",
    "video-relay",
    "audio-extract",
    "video-compose",
    "prompt-reverse",
    "image-mask",
    "sticky-note",
    "workflow",
]

WRITE_TOOL_NAMES = frozenset(
    {
        "create_node",
        "insert_asset",
        "update_node",
        "delete_node",
        "connect",
        "disconnect",
        "trigger_generate",
        "group_nodes",
        "save_prompt",
        "create_workflow_node",
        "bind_workflow_port",
    }
)

AGENT_TOOLS: list[dict[str, Any]] = [
    # ---- Read tools ----
    {
        "name": "get_canvas",
        "description": "读取当前画布的节点摘要（id、seq、type、title、prompt前200字）和连线。",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "get_node",
        "description": "读取指定节点的完整 prompt 与 content。",
        "input_schema": {
            "type": "object",
            "properties": {"nodeId": {"type": "string"}},
            "required": ["nodeId"],
        },
    },
    {
        "name": "list_assets",
        "description": "列出当前项目资产库中的所有素材（id、title、kind）。",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "list_workflows",
        "description": "列出已发布到 YoYo画布 的 ComfyUI 工作流及其输入端口（ports）和输出（outputs）。",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "list_prompts",
        "description": "列出提示词库中的模板。",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    # ---- Write tools (collected as operations for frontend to apply) ----
    {
        "name": "create_node",
        "description": "在画布上创建一个节点。返回 tempId 供后续 connect / trigger_generate 引用。",
        "input_schema": {
            "type": "object",
            "properties": {
                "tempId": {"type": "string", "description": "临时ID，供后续连线引用"},
                "type": {"type": "string", "enum": NODE_TYPE_ENUM},
                "title": {"type": "string"},
                "content": {"type": "string"},
                "prompt": {"type": "string"},
                "genRatio": {"type": "string"},
                "genDuration": {"type": "integer"},
                "genMode": {"type": "string", "enum": ["image", "text", "video", "audio"]},
                "nearNodeId": {"type": "string"},
            },
            "required": ["type", "title"],
        },
    },
    {
        "name": "create_workflow_node",
        "description": "在画布上创建一个 ComfyUI 工作流节点并绑定指定 workflowId。",
        "input_schema": {
            "type": "object",
            "properties": {
                "tempId": {"type": "string"},
                "workflowId": {"type": "string"},
                "title": {"type": "string"},
                "nearNodeId": {"type": "string"},
            },
            "required": ["workflowId", "title"],
        },
    },
    {
        "name": "bind_workflow_port",
        "description": "为工作流节点的某个端口绑定上游画布节点（sourceNodeId）或直接填值（value）。",
        "input_schema": {
            "type": "object",
            "properties": {
                "nodeId": {"type": "string", "description": "工作流节点 id 或 tempId"},
                "port": {"type": "string", "description": "YoYo输入节点的 name 端口名"},
                "sourceNodeId": {"type": "string", "description": "上游画布节点 id 或 tempId"},
                "value": {"type": ["string", "number"], "description": "直接填入的文本或数值"},
            },
            "required": ["nodeId", "port"],
        },
    },
    {
        "name": "insert_asset",
        "description": "把项目资产库中的素材插入画布。",
        "input_schema": {
            "type": "object",
            "properties": {
                "tempId": {"type": "string"},
                "assetId": {"type": "string"},
                "title": {"type": "string"},
                "nearNodeId": {"type": "string"},
            },
            "required": ["assetId"],
        },
    },
    {
        "name": "update_node",
        "description": "更新已有节点的标题、提示词或参数。",
        "input_schema": {
            "type": "object",
            "properties": {
                "nodeId": {"type": "string"},
                "title": {"type": "string"},
                "content": {"type": "string"},
                "prompt": {"type": "string"},
                "genRatio": {"type": "string"},
                "genDuration": {"type": "integer"},
                "genMode": {"type": "string", "enum": ["image", "text", "video", "audio"]},
            },
            "required": ["nodeId"],
        },
    },
    {
        "name": "delete_node",
        "description": "删除画布上的一个节点。",
        "input_schema": {
            "type": "object",
            "properties": {"nodeId": {"type": "string"}},
            "required": ["nodeId"],
        },
    },
    {
        "name": "connect",
        "description": "连接两个节点（fromNodeId -> toNodeId，从输入/参考指向生成/工具/工作流节点）。",
        "input_schema": {
            "type": "object",
            "properties": {
                "fromNodeId": {"type": "string"},
                "toNodeId": {"type": "string"},
            },
            "required": ["fromNodeId", "toNodeId"],
        },
    },
    {
        "name": "disconnect",
        "description": "断开两个节点之间的连线。",
        "input_schema": {
            "type": "object",
            "properties": {
                "fromNodeId": {"type": "string"},
                "toNodeId": {"type": "string"},
            },
            "required": ["fromNodeId", "toNodeId"],
        },
    },
    {
        "name": "trigger_generate",
        "description": "触发指定节点开始生成或运行（支持 image/video/audio/config/workflow/工具节点）。",
        "input_schema": {
            "type": "object",
            "properties": {"nodeId": {"type": "string"}},
            "required": ["nodeId"],
        },
    },
    {
        "name": "group_nodes",
        "description": "将多个节点打组。",
        "input_schema": {
            "type": "object",
            "properties": {
                "nodeIds": {"type": "array", "items": {"type": "string"}},
                "title": {"type": "string"},
            },
            "required": ["nodeIds"],
        },
    },
    {
        "name": "save_prompt",
        "description": "保存一条提示词到提示词库。",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["title", "content"],
        },
    },
]


def execute_read_tool(name: str, args: dict[str, Any], project_id: str | None) -> dict[str, Any]:
    if name == "list_workflows":
        return {"workflows": list_workflows_summary()}

    with db_transaction() as conn:
        if name == "get_canvas":
            if not project_id:
                return {"nodes": [], "edges": []}
            nodes = conn.execute(
                "SELECT id, seq, type, title, prompt, gen_status, gen_ratio FROM canvas_nodes WHERE project_id = ? ORDER BY sort_order ASC",
                (project_id,),
            ).fetchall()
            edges = conn.execute(
                "SELECT from_node_id, to_node_id FROM canvas_edges WHERE project_id = ?",
                (project_id,),
            ).fetchall()
            return {
                "nodes": [
                    {
                        "id": n["id"],
                        "seq": n["seq"],
                        "type": n["type"],
                        "title": n["title"],
                        "prompt": (n["prompt"] or "")[:200],
                        "genStatus": n["gen_status"],
                        "genRatio": n["gen_ratio"],
                    }
                    for n in nodes
                ],
                "edges": [{"from": e["from_node_id"], "to": e["to_node_id"]} for e in edges],
            }

        if name == "get_node":
            nid = str(args.get("nodeId") or "")
            row = get_node_row(conn, nid)
            if not row:
                return {"error": "节点不存在"}
            return {
                "id": row["id"],
                "seq": row["seq"],
                "type": row["type"],
                "title": row["title"],
                "prompt": row["prompt"],
                "content": row["content"],
                "genStatus": row["gen_status"],
                "genRatio": row["gen_ratio"],
            }

        if name == "list_assets":
            if not project_id:
                return {"assets": []}
            rows = conn.execute(
                "SELECT id, kind, title, prompt FROM assets WHERE project_id = ? ORDER BY created_at DESC LIMIT 80",
                (project_id,),
            ).fetchall()
            return {
                "assets": [
                    {"id": r["id"], "kind": r["kind"], "title": r["title"], "prompt": (r["prompt"] or "")[:120]}
                    for r in rows
                ]
            }

        if name == "list_prompts":
            rows = conn.execute("SELECT id, title, content FROM prompts ORDER BY created_at DESC LIMIT 50").fetchall()
            return {
                "prompts": [
                    {"id": r["id"], "title": r["title"], "content": r["content"]} for r in rows
                ]
            }

    return {"error": f"未知读工具：{name}"}


def queue_write_tool(
    name: str, args: dict[str, Any], operations: list[dict[str, Any]]
) -> dict[str, Any]:
    op: dict[str, Any] = {"op": name, **args}
    temp_id = op.get("tempId")
    if name in ("create_node", "create_workflow_node", "insert_asset") and not temp_id:
        temp_id = f"tmp-{uuid.uuid4().hex[:8]}"
        op["tempId"] = temp_id
    operations.append(op)
    return {"ok": True, "queued": True, **({"tempId": temp_id} if temp_id else {})}


def encode_image_for_vlm(file_path: str, max_edge: int = 2048, max_bytes: int = 3 * 1024 * 1024) -> dict[str, str] | None:
    p = Path(file_path)
    if not p.is_file():
        return None
    try:
        with Image.open(p) as im:
            im = im.convert("RGB")
            w, h = im.size
            long_e = max(w, h)
            if long_e > max_edge:
                scale = max_edge / long_e
                im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
            for q in (88, 75, 60):
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=q)
                raw = buf.getvalue()
                if len(raw) <= max_bytes:
                    return {
                        "media_type": "image/jpeg",
                        "data_base64": base64.b64encode(raw).decode("ascii"),
                    }
    except Exception:
        return None
    return None
