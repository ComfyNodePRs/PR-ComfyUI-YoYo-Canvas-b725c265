"""Persistent storage for Canvas Agent profiles, history sessions, and skills."""

from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from typing import Any

from ..blobs import atomic_write_text
from ..config import get_agent_dir
from ..db import now_ms

BUILTIN_MUSE_ID = "builtin-muse"


def mask_key(key: str) -> str:
    k = (key or "").strip()
    if not k:
        return ""
    if len(k) <= 8:
        return "••••"
    return f"{k[:4]}••••{k[-4:]}"


def _config_path() -> Path:
    return get_agent_dir() / "agent-config.json"


def _skills_path() -> Path:
    return get_agent_dir() / "agent-skills.json"


def _history_path(project_id: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_-]+", "_", project_id)[:80] or "default"
    return get_agent_dir() / "history" / f"{safe}.json"


def _builtin_muse_profile() -> dict[str, Any]:
    return {
        "id": BUILTIN_MUSE_ID,
        "name": "Muse 桥（云端默认）",
        "provider": "muse",
        "baseUrl": "",
        "model": "muse-bridge",
        "apiKey": "",
        "builtin": True,
        "ready": True,
        "modelLabel": "Muse 桥",
    }


def load_agent_config() -> dict[str, Any]:
    p = _config_path()
    profiles: list[dict[str, Any]] = []
    active_id = BUILTIN_MUSE_ID
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if isinstance(raw.get("profiles"), list):
                    for item in raw["profiles"]:
                        if isinstance(item, dict) and item.get("id") and item.get("id") != BUILTIN_MUSE_ID:
                            profiles.append(item)
                if isinstance(raw.get("activeProfileId"), str) and raw["activeProfileId"]:
                    active_id = raw["activeProfileId"]
        except Exception:
            pass
    all_profiles = [_builtin_muse_profile(), *profiles]
    if not any(x["id"] == active_id for x in all_profiles):
        active_id = BUILTIN_MUSE_ID
    return {"profiles": all_profiles, "activeProfileId": active_id}


def save_agent_config(cfg: dict[str, Any]) -> None:
    user_profiles = [p for p in cfg.get("profiles", []) if p.get("id") != BUILTIN_MUSE_ID]
    payload = {
        "profiles": user_profiles,
        "activeProfileId": cfg.get("activeProfileId") or BUILTIN_MUSE_ID,
    }
    atomic_write_text(_config_path(), json.dumps(payload, indent=2, ensure_ascii=False))


def mask_profile(p: dict[str, Any]) -> dict[str, Any]:
    raw_key = str(p.get("apiKey") or "")
    return {
        "id": p["id"],
        "name": p.get("name") or p["id"],
        "provider": p.get("provider") or "openai",
        "baseUrl": p.get("baseUrl") or "",
        "model": p.get("model") or "",
        "apiKeyMasked": mask_key(raw_key),
        "hasApiKey": bool(raw_key.strip()),
        "builtin": bool(p.get("builtin")),
        "ready": bool(p.get("builtin")) or bool(raw_key.strip() and p.get("baseUrl") and p.get("model")),
        "modelLabel": p.get("modelLabel") or p.get("model") or p.get("name"),
    }


def get_masked_config() -> dict[str, Any]:
    cfg = load_agent_config()
    return {
        "activeProfileId": cfg["activeProfileId"],
        "profiles": [mask_profile(p) for p in cfg["profiles"]],
    }


def upsert_agent_profile(data: dict[str, Any]) -> dict[str, Any]:
    cfg = load_agent_config()
    pid = str(data.get("id") or "").strip() or str(uuid.uuid4())
    if pid == BUILTIN_MUSE_ID:
        raise ValueError("内置 Muse 档案不可修改")
    provider = str(data.get("provider") or "openai").lower()
    if provider not in ("openai", "anthropic"):
        raise ValueError("provider 仅支持 openai 或 anthropic")
    base_url = str(data.get("baseUrl") or "").strip()
    model = str(data.get("model") or "").strip()
    name = str(data.get("name") or "").strip() or model or "未命名模型"
    submitted_key = str(data.get("apiKey") or "").strip()

    existing = next((x for x in cfg["profiles"] if x["id"] == pid), None)
    # Keep existing key if frontend sent empty or masked key
    if existing and (not submitted_key or "••••" in submitted_key):
        api_key = str(existing.get("apiKey") or "")
    else:
        api_key = submitted_key

    prof = {
        "id": pid,
        "name": name,
        "provider": provider,
        "baseUrl": base_url,
        "model": model,
        "apiKey": api_key,
    }
    if existing:
        cfg["profiles"] = [prof if x["id"] == pid else x for x in cfg["profiles"]]
    else:
        cfg["profiles"].append(prof)
    if data.get("activate", True):
        cfg["activeProfileId"] = pid
    save_agent_config(cfg)
    return mask_profile(prof)


def activate_agent_profile(profile_id: str) -> str:
    cfg = load_agent_config()
    if not any(x["id"] == profile_id for x in cfg["profiles"]):
        raise ValueError("模型配置不存在")
    cfg["activeProfileId"] = profile_id
    save_agent_config(cfg)
    return profile_id


def delete_agent_profile(profile_id: str) -> None:
    if profile_id == BUILTIN_MUSE_ID:
        raise ValueError("内置 Muse 档案不可删除")
    cfg = load_agent_config()
    cfg["profiles"] = [x for x in cfg["profiles"] if x["id"] != profile_id]
    if cfg["activeProfileId"] == profile_id:
        cfg["activeProfileId"] = BUILTIN_MUSE_ID
    save_agent_config(cfg)


# ---------- History ----------


def load_history(project_id: str) -> dict[str, Any]:
    p = _history_path(project_id)
    if not p.is_file():
        return {"sessions": [], "activeSessionId": None}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "sessions": raw.get("sessions") if isinstance(raw.get("sessions"), list) else [],
                "activeSessionId": raw.get("activeSessionId"),
            }
    except Exception:
        pass
    return {"sessions": [], "activeSessionId": None}


def save_history_session(project_id: str, session: dict[str, Any]) -> dict[str, Any]:
    data = load_history(project_id)
    sid = str(session.get("id") or uuid.uuid4())
    item = {
        "id": sid,
        "title": str(session.get("title") or "新对话"),
        "messages": session.get("messages") if isinstance(session.get("messages"), list) else [],
        "updatedAt": now_ms(),
    }
    sessions = [s for s in data["sessions"] if s.get("id") != sid]
    sessions.insert(0, item)
    data["sessions"] = sessions[:50]
    data["activeSessionId"] = sid
    atomic_write_text(_history_path(project_id), json.dumps(data, ensure_ascii=False, indent=2))
    return data


def activate_history_session(project_id: str, session_id: str) -> dict[str, Any]:
    data = load_history(project_id)
    data["activeSessionId"] = session_id
    atomic_write_text(_history_path(project_id), json.dumps(data, ensure_ascii=False, indent=2))
    return data


def delete_history_session(project_id: str, session_id: str) -> dict[str, Any]:
    data = load_history(project_id)
    data["sessions"] = [s for s in data["sessions"] if s.get("id") != session_id]
    if data["activeSessionId"] == session_id:
        data["activeSessionId"] = data["sessions"][0]["id"] if data["sessions"] else None
    atomic_write_text(_history_path(project_id), json.dumps(data, ensure_ascii=False, indent=2))
    return data


# ---------- Skills ----------


def load_skills() -> list[dict[str, Any]]:
    p = _skills_path()
    if not p.is_file():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return raw if isinstance(raw, list) else []
    except Exception:
        return []


def save_skill(data: dict[str, Any]) -> dict[str, Any]:
    skills = load_skills()
    sid = str(data.get("id") or "").strip() or str(uuid.uuid4())
    slug = re.sub(r"[^a-zA-Z0-9_\u4e00-\u9fff-]+", "-", str(data.get("slug") or data.get("name") or "skill")).strip("-")
    item = {
        "id": sid,
        "slug": slug or sid[:8],
        "name": str(data.get("name") or slug or "未命名技能").strip(),
        "description": str(data.get("description") or "").strip(),
        "defaultPrompt": str(data.get("defaultPrompt") or "").strip(),
        "instructions": str(data.get("instructions") or "").strip(),
        "enabled": bool(data.get("enabled", True)),
        "updatedAt": now_ms(),
    }
    existing = next((i for i, s in enumerate(skills) if s.get("id") == sid), None)
    if existing is not None:
        skills[existing] = item
    else:
        skills.insert(0, item)
    atomic_write_text(_skills_path(), json.dumps(skills, ensure_ascii=False, indent=2))
    return item


def toggle_skill(skill_id: str, enabled: bool) -> list[dict[str, Any]]:
    skills = load_skills()
    for s in skills:
        if s.get("id") == skill_id:
            s["enabled"] = bool(enabled)
            s["updatedAt"] = now_ms()
    atomic_write_text(_skills_path(), json.dumps(skills, ensure_ascii=False, indent=2))
    return skills


def delete_skill(skill_id: str) -> list[dict[str, Any]]:
    skills = [s for s in load_skills() if s.get("id") != skill_id]
    atomic_write_text(_skills_path(), json.dumps(skills, ensure_ascii=False, indent=2))
    return skills
