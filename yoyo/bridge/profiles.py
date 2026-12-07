"""Bridge multi-account profiles matching local/bridge-profiles.ts format."""

from __future__ import annotations

import hmac
import json
import os
import secrets
import threading
import uuid
from pathlib import Path
from typing import Any

from ..blobs import atomic_write_text
from ..config import get_data_dir
from ..db import now_ms

MAX_BRIDGE_PROFILES = 8
ENV_PROFILE_ID = "env"

_PROFILES_LOCK = threading.RLock()
_LAST_SEEN: dict[str, int] = {}
_PROCESS_STARTED_AT = now_ms()
_LAST_INVALID_TOKEN_AT: int | None = None
_LAST_INACTIVE_VISIT: dict[str, Any] | None = None


def _bridge_file_path() -> Path:
    return get_data_dir() / "bridge.json"


def _sanitize_profile(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    pid = raw.get("id")
    token = raw.get("token")
    if not isinstance(pid, str) or not pid or not isinstance(token, str) or not token.strip():
        return None
    label = raw.get("label")
    clean_label = label.strip() if isinstance(label, str) and label.strip() else "未命名账号"
    created = raw.get("createdAt")
    ever = raw.get("everConnectedAt")
    return {
        "id": pid,
        "label": clean_label,
        "token": token.strip(),
        "createdAt": int(created) if isinstance(created, (int, float)) else 0,
        "everConnectedAt": int(ever) if isinstance(ever, (int, float)) else None,
    }


def _write_profiles_file(data: dict[str, Any]) -> None:
    atomic_write_text(_bridge_file_path(), json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def read_profiles_file() -> dict[str, Any]:
    p = _bridge_file_path()
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"profiles": [], "activeProfileId": None}
    if not isinstance(obj, dict):
        return {"profiles": [], "activeProfileId": None}

    if isinstance(obj.get("profiles"), list):
        seen_ids: set[str] = set()
        seen_tokens: set[str] = set()
        profiles: list[dict[str, Any]] = []
        for raw in obj["profiles"]:
            prof = _sanitize_profile(raw)
            if not prof or prof["id"] in seen_ids or prof["token"] in seen_tokens:
                continue
            seen_ids.add(prof["id"])
            seen_tokens.add(prof["token"])
            profiles.append(prof)
        active = obj.get("activeProfileId") if isinstance(obj.get("activeProfileId"), str) else None
        if active is not None and not any(x["id"] == active for x in profiles):
            active = profiles[0]["id"] if profiles else None
        return {"profiles": profiles, "activeProfileId": active}

    # Legacy single-token format migration
    legacy_token = obj.get("token")
    if isinstance(legacy_token, str) and legacy_token.strip():
        prof = {
            "id": str(uuid.uuid4()),
            "label": "主账号",
            "token": legacy_token.strip(),
            "createdAt": now_ms(),
            "everConnectedAt": None,
        }
        migrated = {"profiles": [prof], "activeProfileId": prof["id"]}
        try:
            _write_profiles_file(migrated)
        except Exception:
            pass
        return migrated

    return {"profiles": [], "activeProfileId": None}


def effective_profiles() -> dict[str, Any]:
    env_tok = os.environ.get("YOYO_BRIDGE_TOKEN", "").strip()
    if env_tok:
        prof = {
            "id": ENV_PROFILE_ID,
            "label": "环境变量（临时）",
            "token": env_tok,
            "createdAt": 0,
            "everConnectedAt": None,
        }
        return {"profiles": [prof], "activeProfileId": ENV_PROFILE_ID, "envDriven": True}
    file_data = read_profiles_file()
    return {**file_data, "envDriven": False}


def touch_profile(profile_id: str) -> None:
    global _LAST_INVALID_TOKEN_AT
    ts = now_ms()
    with _PROFILES_LOCK:
        _LAST_SEEN[profile_id] = ts
        _LAST_INVALID_TOKEN_AT = None
        if profile_id == ENV_PROFILE_ID:
            return
        file_data = read_profiles_file()
        for p in file_data["profiles"]:
            if p["id"] == profile_id and not p.get("everConnectedAt"):
                p["everConnectedAt"] = ts
                try:
                    _write_profiles_file(file_data)
                except Exception:
                    pass
                break


def record_invalid_token() -> None:
    global _LAST_INVALID_TOKEN_AT
    with _PROFILES_LOCK:
        _LAST_INVALID_TOKEN_AT = now_ms()


def record_inactive_visit(profile: dict[str, Any]) -> None:
    global _LAST_INACTIVE_VISIT
    with _PROFILES_LOCK:
        _LAST_INACTIVE_VISIT = {
            "profileId": profile["id"],
            "label": profile["label"],
            "at": now_ms(),
        }


def profile_last_seen_at(profile_id: str) -> int | None:
    return _LAST_SEEN.get(profile_id)


def get_bridge_telemetry() -> dict[str, Any]:
    return {
        "processStartedAt": _PROCESS_STARTED_AT,
        "lastInvalidTokenAt": _LAST_INVALID_TOKEN_AT,
        "lastInactiveVisit": _LAST_INACTIVE_VISIT,
    }


def authenticate_bridge(presented: str | None) -> dict[str, Any]:
    eff = effective_profiles()
    if not eff["profiles"]:
        return {"state": "unconfigured"}
    if not presented:
        return {"state": "invalid"}
    pres_bytes = presented.encode("utf-8")
    for prof in eff["profiles"]:
        if hmac.compare_digest(pres_bytes, prof["token"].encode("utf-8")):
            touch_profile(prof["id"])
            return {
                "state": "ok",
                "profile": prof,
                "isActive": prof["id"] == eff["activeProfileId"],
            }
    return {"state": "invalid"}


def mask_token(token: str) -> str:
    if len(token) <= 8:
        return "••••"
    return f"{token[:4]}••••{token[-4:]}"


def add_profile(label: str | None = None) -> dict[str, Any]:
    with _PROFILES_LOCK:
        file_data = read_profiles_file()
        if len(file_data["profiles"]) >= MAX_BRIDGE_PROFILES:
            raise ValueError(f"桥账号档案最多 {MAX_BRIDGE_PROFILES} 个，已存满；先删掉不用的档案再新增")
        clean = label.strip() if isinstance(label, str) and label.strip() else None
        if not clean:
            existing_labels = {p["label"] for p in file_data["profiles"]}
            n = 1
            while f"账号 {n}" in existing_labels:
                n += 1
            clean = f"账号 {n}"
        prof = {
            "id": str(uuid.uuid4()),
            "label": clean,
            "token": secrets.token_hex(24),
            "createdAt": now_ms(),
            "everConnectedAt": None,
        }
        file_data["profiles"].append(prof)
        if not file_data["activeProfileId"]:
            file_data["activeProfileId"] = prof["id"]
        _write_profiles_file(file_data)
        return prof


def rename_profile(profile_id: str, label: str) -> dict[str, Any]:
    with _PROFILES_LOCK:
        file_data = read_profiles_file()
        trimmed = label.strip()
        if not trimmed:
            raise ValueError("备注名不能为空")
        for p in file_data["profiles"]:
            if p["id"] == profile_id:
                p["label"] = trimmed
                _write_profiles_file(file_data)
                return p
        raise ValueError("要改备注的档案不存在")


def activate_profile(profile_id: str) -> dict[str, Any]:
    with _PROFILES_LOCK:
        file_data = read_profiles_file()
        for p in file_data["profiles"]:
            if p["id"] == profile_id:
                file_data["activeProfileId"] = profile_id
                _write_profiles_file(file_data)
                return p
        raise ValueError("要设为当前的档案不存在")


def delete_profile(profile_id: str) -> dict[str, Any]:
    with _PROFILES_LOCK:
        file_data = read_profiles_file()
        for idx, p in enumerate(file_data["profiles"]):
            if p["id"] == profile_id:
                removed = file_data["profiles"].pop(idx)
                if file_data["activeProfileId"] == profile_id:
                    file_data["activeProfileId"] = None
                _write_profiles_file(file_data)
                return removed
        raise ValueError("要删除的档案不存在")
