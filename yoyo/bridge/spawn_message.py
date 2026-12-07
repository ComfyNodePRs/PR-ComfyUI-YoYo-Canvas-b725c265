"""Spawn message parser — verbatim parity with local/ctx.ts lines 87-144."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from ..config import get_projects_dir

PROMPT_END_MARKERS = (
    "\n画幅比例",
    "\n目标时长",
    "\n必须使用下面这些本地图片文件作为参考图",
    "\n可参考下面这些本地文",
    "\n注意：另",
    "\n项目工作目录",
    "\n图片保存",
    "\n成片保存",
    "\n音频保存",
    "\n要求",
)

_LABEL_RE = re.compile(r"(?:生成要求|视频提示词|音频内容要求)：")
_RATIO_RE = re.compile(r"画幅比例：([^，]+)")
_DURATION_RE = re.compile(r"目标时长：约\s*([0-9]+)\s*秒", re.ASCII)
_NUMBERED_REF_RE = re.compile(r"^参考图\s*[0-9]+（(.*)）：(.+)$", re.ASCII)
_TYPED_REF_RE = re.compile(r"^参考(图片|视频|音频)（(.*)）：(.+)$")
_NODE_ID_RE = re.compile(r"nodeId（原样回传，不要改动）：([^\s]+)", re.ASCII)


def node_id_from_message(message: str) -> str | None:
    m = _NODE_ID_RE.search(message)
    return m.group(1) if m else None


def rel_to_projects_dir(file_path: str) -> str | None:
    try:
        proj_root = get_projects_dir().resolve()
        target = Path(file_path).resolve()
        rel = os.path.relpath(str(target), str(proj_root))
        if not rel or rel == "." or rel.startswith("..") or os.path.isabs(rel):
            return None
        return rel.replace("\\", "/")
    except Exception:
        return None


def parse_spawn_message(message: str) -> dict[str, Any]:
    prompt: str | None = None
    label_m = _LABEL_RE.search(message)
    if label_m:
        start = label_m.end()
        end = len(message)
        for marker in PROMPT_END_MARKERS:
            at = message.find(marker, start)
            if at != -1 and at < end:
                end = at
        sliced = message[start:end].strip()
        prompt = sliced if sliced else None

    ratio_m = _RATIO_RE.search(message)
    ratio = ratio_m.group(1) if ratio_m else None

    dur_m = _DURATION_RE.search(message)
    duration_seconds = int(dur_m.group(1)) if dur_m else None

    refs: list[dict[str, Any]] = []
    for line in message.split("\n"):
        num_m = _NUMBERED_REF_RE.match(line)
        if num_m:
            path = num_m.group(2).strip()
            refs.append(
                {
                    "kind": "image",
                    "title": num_m.group(1),
                    "path": path,
                    "relPath": rel_to_projects_dir(path),
                }
            )
            continue
        typed_m = _TYPED_REF_RE.match(line)
        if typed_m:
            kind_cn = typed_m.group(1)
            path = typed_m.group(3).strip()
            refs.append(
                {
                    "kind": "image" if kind_cn == "图片" else "video" if kind_cn == "视频" else "audio",
                    "title": typed_m.group(2),
                    "path": path,
                    "relPath": rel_to_projects_dir(path),
                }
            )

    return {
        "prompt": prompt,
        "ratio": ratio,
        "durationSeconds": duration_seconds,
        "refs": refs,
    }
