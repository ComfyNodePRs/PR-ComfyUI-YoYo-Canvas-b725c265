"""Generation dispatch, queue management, completion, failure, and stop actions."""

from __future__ import annotations

import asyncio
import sqlite3
from typing import Any

from ..bridge.jobs import cancel_node_bridge_jobs, create_bridge_job
from ..bridge.spawn_message import parse_spawn_message
from ..db import db_transaction, now_ms
from ..workflows import stop_comfy_prompt
from . import register_action
from .common import (
    DIRECT_IMAGE_RATIOS,
    IMAGE_RATIO_SIZES,
    clamp_video_seconds,
    compute_video_size,
    expand_home,
    get_node_row,
    get_project_row,
    iso_from_ms,
    normalize_image_ratio,
    normalize_video_ratio,
    opt_str,
    req_str,
)
from .records import record_generation_outcome
from .tools import collect_inputs, deliver_generated_file, mark_node_failed, resolve_usable_file

EMPTY_PROMPT_MESSAGE = "请先填写提示词或连接一个文本节点"
WORKFLOW_ENGINE_HINT = "请连接一个工作流节点并在工作流节点上运行"


def _size_brief(kind: str, ratio_val: str | None) -> str:
    if kind == "image":
        ratio = normalize_image_ratio(ratio_val)
        size = IMAGE_RATIO_SIZES.get(ratio, "1600x1600")
        return f"画幅比例：{ratio}，确切像素尺寸：{size}（宽x高，这是生成服务的真实出图尺寸，生成时请按这个尺寸出图，不要再缩放改尺寸）"
    ratio = normalize_video_ratio(ratio_val)
    size = compute_video_size(ratio_val)
    return f"画幅比例：{ratio}，确切像素尺寸：{size}（宽x高）"


def _build_context(
    conn: sqlite3.Connection,
    project: sqlite3.Row,
    node: sqlite3.Row,
    own_prompt: str,
) -> tuple[str, list[dict[str, Any]]]:
    inputs = collect_inputs(conn, node)
    text_parts: list[str] = []
    if own_prompt.strip():
        text_parts.append(own_prompt.strip())
    refs: list[dict[str, Any]] = []
    for inp in inputs:
        t = inp["type"]
        if t in ("text", "sticky-note"):
            txt = (inp["prompt"] or inp["content"] or "").strip()
            if txt:
                text_parts.append(txt)
        elif t in ("image", "image-mask", "video", "audio"):
            fp = resolve_usable_file(conn, project, inp)
            refs.append(
                {
                    "nodeId": inp["id"],
                    "type": "image" if t == "image-mask" else t,
                    "title": inp["title"] or "未命名",
                    "filePath": fp,
                }
            )
    return "\n".join(text_parts).strip(), refs


def build_image_spawn_message(
    node_id: str,
    node_title: str,
    prompt: str,
    ratio: str | None,
    refs: list[dict[str, Any]],
    workspace_dir: str | None,
) -> str:
    ref_lines = "\n".join(
        f"参考图 {i + 1}（{r.get('title') or '未命名'}）：{r['filePath']}"
        for i, r in enumerate(refs)
    )
    title_out = f"{node_title} · 生成图" if node_title else "生成图片"
    lines = [
        "任务：为YoYo画布的一个节点生成一张图片，并把成片文件路径通过 completeImageGeneration 动作回传（runtime 会注入调用该动作的说明）。",
        f"nodeId（原样回传，不要改动）：{node_id}",
        f"生成要求：{prompt}",
        _size_brief("image", ratio),
        (
            f"必须使用下面这些本地图片文件作为参考图（人物长相/造型/构图以参考图为准，把它们作为生成工具的参考图输入，不要只看文字描述）：\n{ref_lines}"
            if ref_lines
            else ""
        ),
        (
            f"项目工作目录（本项目专属，生成图必须保存到这个目录里，文件名自定）：{expand_home(workspace_dir)}"
            if workspace_dir
            else "图片保存到 ~/workspace/yoyo-canvas-projects 下任意合适位置。"
        ),
        f"要求：只生成这一张图片；拿到图片文件的本地路径后调用回传动作，filePath 传绝对路径，title 传：{title_out}」。如果生成失败，调用 failGeneration，nodeId 同上，error 写清失败原因。",
    ]
    return "\n".join(line for line in lines if line != "")


def build_video_spawn_message(
    node_id: str,
    node_title: str,
    prompt: str,
    ratio: str | None,
    duration: int,
    refs: list[dict[str, Any]],
    missing_count: int,
    workspace_dir: str | None,
) -> str:
    ref_lines = "\n".join(
        f"参考图 {i + 1}（{r.get('title') or '未命名'}）：{r['filePath']}"
        for i, r in enumerate(refs)
    )
    title_out = f"{node_title} · 生成视频" if node_title else "生成视频"
    lines = [
        "任务：为YoYo画布的一个节点生成一段视频，并把成片文件路径通过 completeVideoGeneration 动作回传（runtime 会注入调用该动作的说明）。",
        f"nodeId（原样回传，不要改动）：{node_id}",
        f"视频提示词：{prompt}",
        _size_brief("video", ratio),
        f"目标时长：约 {duration} 秒",
        (
            f"必须使用下面这些本地图片文件作为参考图（人物长相/造型以参考图为准，把它们作为生成工具的参考图输入）：\n{ref_lines}"
            if ref_lines
            else ""
        ),
        (
            f"注意：另有 {missing_count} 张连入的参考图尚未同步进项目目录，本次无法使用，已跳过。"
            if missing_count > 0
            else ""
        ),
        (
            f"项目工作目录（本项目专属，成片必须保存到这个目录里，文件名自定）：{expand_home(workspace_dir)}"
            if workspace_dir
            else "成片保存到 ~/workspace/yoyo-canvas-projects 下任意合适位置。"
        ),
        f"要求：只生成这一段视频；拿到成片的本地文件路径后调用回传动作，filePath 传成片的绝对路径，title 传：{title_out}」。如果生成失败，调用 failGeneration，nodeId 同上，error 写清失败原因。",
    ]
    return "\n".join(line for line in lines if line != "")


def build_audio_spawn_message(
    node_id: str,
    node_title: str,
    prompt: str,
    refs: list[dict[str, Any]],
    workspace_dir: str | None,
) -> str:
    ref_lines = "\n".join(
        f"参考{'音频' if r['type'] == 'audio' else '视频' if r['type'] == 'video' else '图片'}（{r.get('title') or '未命名'}）：{r['filePath']}"
        for r in refs
        if r.get("filePath")
    )
    title_out = f"{node_title} · 生成音频" if node_title else "生成音频"
    lines = [
        "任务：为YoYo画布的一个节点生成一段音频，并把音频文件路径通过 completeAudioGeneration 动作回传（runtime 会注入调用该动作的说明）。",
        f"nodeId（原样回传，不要改动）：{node_id}",
        f"音频内容要求：{prompt}",
        f"可参考下面这些本地文件：\n{ref_lines}" if ref_lines else "",
        (
            f"项目工作目录（本项目专属，音频文件必须保存到这个目录里，文件名自定）：{expand_home(workspace_dir)}"
            if workspace_dir
            else "音频保存到 ~/workspace/yoyo-canvas-projects 下任意合适位置。"
        ),
        f"要求：只生成这一段音频；拿到音频文件的本地路径后调用回传动作，filePath 传绝对路径，title 传：{title_out}」。如果生成失败，调用 failGeneration，nodeId 同上，error 写清失败原因。",
    ]
    return "\n".join(line for line in lines if line != "")


def _check_engine_not_workflow(node_id: str, explicit_engine: str | None) -> str | None:
    from ..routes import load_node_engines

    eng = explicit_engine or load_node_engines().get(node_id, "muse")
    if eng == "workflow":
        return WORKFLOW_ENGINE_HINT
    return None


def _dispatch_image(
    conn: sqlite3.Connection,
    node: sqlite3.Row,
    explicit_engine: str | None = None,
) -> dict[str, Any]:
    hint = _check_engine_not_workflow(node["id"], explicit_engine)
    if hint:
        return {"status": "failed", "error": hint}
    proj = get_project_row(conn, node["project_id"])
    if not proj:
        return {"status": "failed", "error": "项目不存在"}
    own = (node["prompt"] or node["content"] or "").strip()
    prompt, refs = _build_context(conn, proj, node, own)
    img_refs = [r for r in refs if r["type"] == "image"]
    if not prompt and not img_refs:
        mark_node_failed(conn, node["id"], EMPTY_PROMPT_MESSAGE, engine="muse")
        return {"status": "failed", "error": EMPTY_PROMPT_MESSAGE}

    missing = [r for r in img_refs if not r.get("filePath")]
    if missing:
        msg = f"有 {len(missing)} 张参考图还没同步进项目目录，暂时无法带参考生成；打开画布稍等同步完成后再试"
        mark_node_failed(conn, node["id"], msg, engine="muse")
        return {"status": "failed", "error": msg}

    ratio = normalize_image_ratio(node["gen_ratio"])
    # Direct channel when ratio in (16:9, 9:16, 1:1) and no refs
    if not img_refs and ratio in DIRECT_IMAGE_RATIOS:
        orientation = "landscape" if ratio == "16:9" else "portrait" if ratio == "9:16" else "square"
        job = create_bridge_job(
            conn,
            kind="direct-image",
            project_id=node["project_id"],
            node_id=node["id"],
            expects_action="completeImageGeneration",
            dedupe_key=f"yoyo-bridge-direct-image-{node['id']}",
            payload={
                "prompt": prompt,
                "ratio": ratio,
                "orientation": orientation,
                "resultTitle": f"{node['title']} · 生成图" if node["title"] else "生成图片",
            },
        )
    else:
        msg = build_image_spawn_message(
            node["id"], node["title"] or "", prompt, ratio, img_refs, proj["workspace_dir"]
        )
        job = create_bridge_job(
            conn,
            kind="task-image",
            project_id=node["project_id"],
            node_id=node["id"],
            expects_action="completeImageGeneration",
            dedupe_key=f"yoyo-image-gen-{node['id']}",
            payload={"message": msg, "parsed": parse_spawn_message(msg)},
        )

    ts = now_ms()
    conn.execute(
        """
        UPDATE canvas_nodes SET
            gen_status='working', gen_kind='image', gen_error=NULL, gen_ratio=?,
            gen_task_id=?, gen_started_at=?, status='loading', updated_at=?
        WHERE id=?
        """,
        (ratio, job["jobId"], ts, ts, node["id"]),
    )
    return {"status": "working", "error": None}


def _dispatch_video(
    conn: sqlite3.Connection,
    node: sqlite3.Row,
    duration_override: int | None = None,
    prompt_override: str | None = None,
    extra_image_refs: list[dict[str, Any]] | None = None,
    ratio_override: str | None = None,
    explicit_engine: str | None = None,
) -> dict[str, Any]:
    hint = _check_engine_not_workflow(node["id"], explicit_engine)
    if hint:
        return {"status": "failed", "error": hint}
    proj = get_project_row(conn, node["project_id"])
    if not proj:
        return {"status": "failed", "error": "项目不存在"}
    own = (node["prompt"] or node["content"] or "").strip()
    prompt, refs = _build_context(conn, proj, node, own)
    prompt_text = (prompt_override if prompt_override is not None else prompt).strip()
    all_img_refs = list(extra_image_refs or []) + [r for r in refs if r["type"] == "image"]
    usable_refs = [r for r in all_img_refs if r.get("filePath")]
    if not prompt_text and not usable_refs:
        mark_node_failed(conn, node["id"], EMPTY_PROMPT_MESSAGE, engine="muse")
        return {"status": "failed", "error": EMPTY_PROMPT_MESSAGE}

    duration = clamp_video_seconds(duration_override or node["gen_duration"])
    ratio = normalize_video_ratio(ratio_override or node["gen_ratio"])
    msg = build_video_spawn_message(
        node["id"],
        node["title"] or "",
        prompt_text or "根据参考图自然演绎动态视频画面",
        ratio,
        duration,
        usable_refs,
        len(all_img_refs) - len(usable_refs),
        proj["workspace_dir"],
    )
    job = create_bridge_job(
        conn,
        kind="task-video",
        project_id=node["project_id"],
        node_id=node["id"],
        expects_action="completeVideoGeneration",
        dedupe_key=f"yoyo-video-gen-{node['id']}",
        payload={"message": msg, "parsed": parse_spawn_message(msg)},
    )
    ts = now_ms()
    conn.execute(
        """
        UPDATE canvas_nodes SET
            gen_status='working', gen_kind='video', gen_error=NULL, gen_duration=?,
            gen_ratio=?, gen_task_id=?, gen_started_at=?, status='loading', updated_at=?
        WHERE id=?
        """,
        (duration, ratio, job["jobId"], ts, ts, node["id"]),
    )
    return {"status": "working", "error": None}


def _dispatch_audio(
    conn: sqlite3.Connection,
    node: sqlite3.Row,
    explicit_engine: str | None = None,
) -> dict[str, Any]:
    hint = _check_engine_not_workflow(node["id"], explicit_engine)
    if hint:
        return {"status": "failed", "error": hint}
    proj = get_project_row(conn, node["project_id"])
    if not proj:
        return {"status": "failed", "error": "项目不存在"}
    own = (node["prompt"] or node["content"] or "").strip()
    prompt, refs = _build_context(conn, proj, node, own)
    if not prompt:
        mark_node_failed(conn, node["id"], EMPTY_PROMPT_MESSAGE, engine="muse")
        return {"status": "failed", "error": EMPTY_PROMPT_MESSAGE}

    msg = build_audio_spawn_message(
        node["id"], node["title"] or "", prompt, refs, proj["workspace_dir"]
    )
    job = create_bridge_job(
        conn,
        kind="task-audio",
        project_id=node["project_id"],
        node_id=node["id"],
        expects_action="completeAudioGeneration",
        dedupe_key=f"yoyo-audio-gen-{node['id']}",
        payload={"message": msg, "parsed": parse_spawn_message(msg)},
    )
    ts = now_ms()
    conn.execute(
        """
        UPDATE canvas_nodes SET
            gen_status='working', gen_kind='audio', gen_error=NULL,
            gen_task_id=?, gen_started_at=?, status='loading', updated_at=?
        WHERE id=?
        """,
        (job["jobId"], ts, ts, node["id"]),
    )
    return {"status": "working", "error": None}


def _dispatch_config_text(conn: sqlite3.Connection, node: sqlite3.Row) -> dict[str, Any]:
    proj = get_project_row(conn, node["project_id"])
    if not proj:
        return {"status": "failed", "error": "项目不存在"}
    own = (node["prompt"] or node["content"] or "").strip()
    prompt, _refs = _build_context(conn, proj, node, own)
    if not prompt:
        mark_node_failed(conn, node["id"], EMPTY_PROMPT_MESSAGE, engine="muse")
        return {"status": "failed", "error": EMPTY_PROMPT_MESSAGE}

    job = create_bridge_job(
        conn,
        kind="text",
        project_id=node["project_id"],
        node_id=node["id"],
        dedupe_key=f"yoyo-bridge-text-{node['id']}",
        payload={
            "prompt": prompt,
            "resultTitle": f"{node['title']} · 文本" if node["title"] else "生成文本",
        },
    )
    ts = now_ms()
    conn.execute(
        """
        UPDATE canvas_nodes SET
            gen_status='working', gen_kind='text', gen_error=NULL,
            gen_task_id=?, gen_started_at=?, status='loading', updated_at=?
        WHERE id=?
        """,
        (job["jobId"], ts, ts, node["id"]),
    )
    return {"status": "working", "error": None}


def dispatch_video_relay(
    conn: sqlite3.Connection,
    node: sqlite3.Row,
    video_node: sqlite3.Row,
    last_frame_path: str,
) -> dict[str, Any]:
    own = (node["prompt"] or node["content"] or "").strip()
    if own:
        relay_prompt = f"紧接参考图（原视频尾帧）画面自然续接：{own}。保持人物外观、画风、光影与场景连贯一致。"
    else:
        relay_prompt = (
            "紧接参考图（原视频尾帧）的画面构图、人物外观、光影色调与场景，顺畅自然地延续当前状态并继续演绎后续细微动作与镜头运动，"
            "保持画面连贯、节奏自然，不要重复前段已完成的动作，也不要突兀跳切。"
        )
    eff_ratio = (
        node["gen_ratio"]
        if node["gen_ratio"] and node["gen_ratio"] != "auto"
        else video_node["gen_ratio"]
    )
    return _dispatch_video(
        conn,
        node,
        prompt_override=relay_prompt,
        extra_image_refs=[
            {
                "nodeId": video_node["id"],
                "type": "image",
                "title": f"{video_node['title'] or '原视频'} · 尾帧",
                "filePath": last_frame_path,
            }
        ],
        ratio_override=eff_ratio,
    )


def dispatch_prompt_reverse(
    conn: sqlite3.Connection,
    node: sqlite3.Row,
    project: sqlite3.Row,
    inputs: list[sqlite3.Row],
    reverse_mode: str = "concise",
) -> dict[str, Any]:
    img = next((n for n in inputs if n["type"] in ("image", "image-mask")), None)
    if not img:
        err = "提示词逆推需要连入一张图片"
        mark_node_failed(conn, node["id"], err, engine="muse")
        return {"status": "failed", "error": err}
    fp = resolve_usable_file(conn, project, img)
    if not fp:
        err = "连入的图片文件不可用"
        mark_node_failed(conn, node["id"], err, engine="muse")
        return {"status": "failed", "error": err}

    job = create_bridge_job(
        conn,
        kind="prompt-reverse",
        project_id=node["project_id"],
        node_id=node["id"],
        dedupe_key=f"yoyo-bridge-prompt-reverse-{node['id']}",
        payload={
            "imageFilePath": fp,
            "reverseMode": reverse_mode,
            "resultTitle": f"{img['title'] or '图片'} · 逆推提示词",
        },
    )
    ts = now_ms()
    conn.execute(
        """
        UPDATE canvas_nodes SET
            gen_status='working', gen_kind='tool', gen_error=NULL,
            gen_task_id=?, gen_started_at=?, status='loading', updated_at=?
        WHERE id=?
        """,
        (job["jobId"], ts, ts, node["id"]),
    )
    return {"status": "working", "error": None}


# ---------- Public Actions ----------


async def generate_image(args: dict[str, Any]) -> dict[str, Any]:
    node_id = req_str(args, "nodeId", min_len=1)
    engine = opt_str(args, "engine")

    def _run() -> dict[str, Any]:
        with db_transaction() as conn:
            node = get_node_row(conn, node_id)
            if not node:
                return {"status": "failed", "error": "节点不存在"}
            return _dispatch_image(conn, node, explicit_engine=engine)

    return await asyncio.to_thread(_run)


async def generate_video(args: dict[str, Any]) -> dict[str, Any]:
    node_id = req_str(args, "nodeId", min_len=1)
    dur = args.get("duration")
    engine = opt_str(args, "engine")

    def _run() -> dict[str, Any]:
        with db_transaction() as conn:
            node = get_node_row(conn, node_id)
            if not node:
                return {"status": "failed", "error": "节点不存在"}
            return _dispatch_video(
                conn,
                node,
                duration_override=int(dur) if isinstance(dur, (int, float)) else None,
                explicit_engine=engine,
            )

    return await asyncio.to_thread(_run)


async def generate_audio(args: dict[str, Any]) -> dict[str, Any]:
    node_id = req_str(args, "nodeId", min_len=1)
    engine = opt_str(args, "engine")

    def _run() -> dict[str, Any]:
        with db_transaction() as conn:
            node = get_node_row(conn, node_id)
            if not node:
                return {"status": "failed", "error": "节点不存在"}
            return _dispatch_audio(conn, node, explicit_engine=engine)

    return await asyncio.to_thread(_run)


async def run_config_node(args: dict[str, Any]) -> dict[str, Any]:
    node_id = req_str(args, "nodeId", min_len=1)
    engine = opt_str(args, "engine")

    def _run() -> dict[str, Any]:
        with db_transaction() as conn:
            node = get_node_row(conn, node_id)
            if not node:
                return {"status": "failed", "error": "节点不存在"}
            mode = node["gen_mode"] or "image"
            if mode == "image":
                return _dispatch_image(conn, node, explicit_engine=engine)
            if mode == "video":
                return _dispatch_video(conn, node, explicit_engine=engine)
            if mode == "audio":
                return _dispatch_audio(conn, node, explicit_engine=engine)
            return _dispatch_config_text(conn, node)

    return await asyncio.to_thread(_run)


async def enqueue_generation(args: dict[str, Any]) -> dict[str, Any]:
    node_id = req_str(args, "nodeId", min_len=1)

    def _run() -> dict[str, Any]:
        with db_transaction() as conn:
            node = get_node_row(conn, node_id)
            if not node:
                raise RuntimeError("enqueueGeneration: node not found")
            if node["gen_status"] in ("queued", "working"):
                return {"ok": True, "queued": True}
            conn.execute(
                "UPDATE canvas_nodes SET gen_status='queued', gen_error=NULL, status='loading', updated_at=? WHERE id=?",
                (now_ms(), node_id),
            )
            return {"ok": True, "queued": True}

    return await asyncio.to_thread(_run)


def _resolve_gen_engine(r: sqlite3.Row, node_engines: dict[str, str]) -> str:
    if r["id"] in node_engines:
        return node_engines[r["id"]]
    if r["type"] == "workflow":
        return "workflow"
    if r["gen_kind"] == "tool":
        return "local"
    return "muse"


async def list_generation_requests(args: dict[str, Any]) -> dict[str, Any]:
    project_id = opt_str(args, "projectId")

    def _run() -> dict[str, Any]:
        from ..routes import load_node_engines

        node_engines = load_node_engines()
        with db_transaction() as conn:
            if project_id:
                rows = conn.execute(
                    """
                    SELECT n.*, p.name AS project_name
                    FROM canvas_nodes n
                    LEFT JOIN projects p ON p.id = n.project_id
                    WHERE n.project_id = ? AND n.gen_status IN ('queued', 'working', 'failed')
                    ORDER BY n.updated_at DESC
                    """,
                    (project_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT n.*, p.name AS project_name
                    FROM canvas_nodes n
                    LEFT JOIN projects p ON p.id = n.project_id
                    WHERE n.gen_status IN ('queued', 'working', 'failed')
                    ORDER BY n.updated_at DESC
                    """
                ).fetchall()
            return {
                "requests": [
                    {
                        "projectId": r["project_id"],
                        "projectName": r["project_name"] or "",
                        "nodeId": r["id"],
                        "nodeSeq": r["seq"],
                        "nodeTitle": r["title"],
                        "nodeType": r["type"],
                        "seq": r["seq"],
                        "title": r["title"],
                        "type": r["type"],
                        "genKind": r["gen_kind"],
                        "genEngine": _resolve_gen_engine(r, node_engines),
                        "genDuration": r["gen_duration"],
                        "prompt": r["prompt"],
                        "genStatus": r["gen_status"],
                        "genError": r["gen_error"],
                        "genStartedAt": iso_from_ms(r["gen_started_at"]),
                    }
                    for r in rows
                ]
            }

    return await asyncio.to_thread(_run)


async def process_queue(args: dict[str, Any]) -> dict[str, Any]:
    project_id = opt_str(args, "projectId")

    def _run() -> dict[str, Any]:
        dispatched = 0
        with db_transaction() as conn:
            # Orphan sweep: working nodes without gen_task_id older than 20 minutes
            cutoff = now_ms() - 20 * 60 * 1000
            stale = conn.execute(
                """
                SELECT id FROM canvas_nodes
                WHERE gen_status = 'working' AND gen_task_id IS NULL
                  AND gen_started_at IS NOT NULL AND gen_started_at < ?
                """,
                (cutoff,),
            ).fetchall()
            for s in stale:
                mark_node_failed(conn, s["id"], "任务长时间无响应，已自动结束")

            if project_id:
                queued = conn.execute(
                    "SELECT * FROM canvas_nodes WHERE project_id = ? AND gen_status = 'queued' ORDER BY updated_at ASC LIMIT 3",
                    (project_id,),
                ).fetchall()
            else:
                queued = conn.execute(
                    "SELECT * FROM canvas_nodes WHERE gen_status = 'queued' ORDER BY updated_at ASC LIMIT 3"
                ).fetchall()
            for node in queued:
                t = node["type"]
                if t == "image":
                    _dispatch_image(conn, node)
                elif t == "video":
                    _dispatch_video(conn, node)
                elif t == "audio":
                    _dispatch_audio(conn, node)
                elif t == "config":
                    mode = node["gen_mode"] or "image"
                    if mode == "video":
                        _dispatch_video(conn, node)
                    elif mode == "audio":
                        _dispatch_audio(conn, node)
                    elif mode == "text":
                        _dispatch_config_text(conn, node)
                    else:
                        _dispatch_image(conn, node)
                dispatched += 1
        return {"ok": True, "dispatched": dispatched}

    return await asyncio.to_thread(_run)


async def _complete_gen(args: dict[str, Any], kind: str) -> dict[str, Any]:
    node_id = req_str(args, "nodeId", min_len=1)
    file_path = req_str(args, "filePath", min_len=1)
    title = opt_str(args, "title")
    prompt = opt_str(args, "prompt")

    def _run() -> dict[str, Any]:
        with db_transaction() as conn:
            return deliver_generated_file(
                conn,
                node_id=node_id,
                file_path=file_path,
                kind=kind,
                title=title,
                prompt=prompt,
                engine="muse",
            )

    return await asyncio.to_thread(_run)


async def complete_image_generation(args: dict[str, Any]) -> dict[str, Any]:
    return await _complete_gen(args, "image")


async def complete_video_generation(args: dict[str, Any]) -> dict[str, Any]:
    return await _complete_gen(args, "video")


async def complete_audio_generation(args: dict[str, Any]) -> dict[str, Any]:
    return await _complete_gen(args, "audio")


async def fail_generation(args: dict[str, Any]) -> dict[str, Any]:
    node_id = req_str(args, "nodeId", min_len=1)
    error = req_str(args, "error", default="生成失败")

    def _run() -> dict[str, Any]:
        with db_transaction() as conn:
            mark_node_failed(conn, node_id, error, engine="muse")
        return {"ok": True}

    return await asyncio.to_thread(_run)


async def stop_generation(args: dict[str, Any]) -> dict[str, Any]:
    node_id = req_str(args, "nodeId", min_len=1)

    def _cancel_db() -> tuple[str | None, str | None]:
        with db_transaction() as conn:
            node = get_node_row(conn, node_id)
            if not node:
                return None, None
            ntype = node["type"]
            task_id = node["gen_task_id"]
            cancel_node_bridge_jobs(conn, node_id)
            conn.execute(
                """
                UPDATE canvas_nodes SET
                    status='idle', gen_status='idle', gen_error=NULL,
                    gen_started_at=NULL, gen_task_id=NULL, gen_claim_token=NULL, updated_at=?
                WHERE id=?
                """,
                (now_ms(), node_id),
            )
            record_generation_outcome(
                conn,
                node,
                status="stopped",
                error="用户已停止",
                gen_engine="workflow" if ntype == "workflow" else "muse",
            )
            return ntype, task_id

    ntype, task_id = await asyncio.to_thread(_cancel_db)
    if ntype == "workflow" and task_id:
        await stop_comfy_prompt(task_id)
    return {"ok": True}


def register_generation_actions() -> None:
    register_action("generateImage", generate_image)
    register_action("generateVideo", generate_video)
    register_action("generateAudio", generate_audio)
    register_action("runConfigNode", run_config_node)
    register_action("enqueueGeneration", enqueue_generation)
    register_action("listGenerationRequests", list_generation_requests)
    register_action("processQueue", process_queue)
    register_action("completeImageGeneration", complete_image_generation)
    register_action("completeVideoGeneration", complete_video_generation)
    register_action("completeAudioGeneration", complete_audio_generation)
    register_action("failGeneration", fail_generation)
    register_action("stopGeneration", stop_generation)
