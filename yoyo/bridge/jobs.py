"""SQLite queue for local_bridge_jobs matching server/src/actions/bridge-jobs.ts."""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any

from ..db import now_ms


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "jobId": row["job_id"],
        "kind": row["kind"],
        "status": row["status"],
        "projectId": row["project_id"],
        "nodeId": row["node_id"],
        "expectsAction": row["expects_action"],
        "dedupeKey": row["dedupe_key"],
        "payload": row["payload"],
        "error": row["error"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def create_bridge_job(
    conn: sqlite3.Connection,
    *,
    kind: str,
    payload: Any,
    project_id: str | None = None,
    node_id: str | None = None,
    expects_action: str | None = None,
    dedupe_key: str | None = None,
) -> dict[str, Any]:
    if dedupe_key:
        existing = conn.execute(
            """
            SELECT * FROM local_bridge_jobs
            WHERE dedupe_key = ? AND status IN ('queued', 'claimed')
            ORDER BY created_at ASC LIMIT 1
            """,
            (dedupe_key,),
        ).fetchone()
        if existing:
            return _row_to_dict(existing)

    job_id = str(uuid.uuid4())
    ts = now_ms()
    conn.execute(
        """
        INSERT INTO local_bridge_jobs (
            job_id, kind, status, project_id, node_id, expects_action,
            dedupe_key, payload, error, created_at, updated_at
        ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, NULL, ?, ?)
        """,
        (
            job_id,
            kind,
            project_id,
            node_id,
            expects_action,
            dedupe_key,
            json.dumps(payload if payload is not None else {}, ensure_ascii=False),
            ts,
            ts,
        ),
    )
    row = conn.execute("SELECT * FROM local_bridge_jobs WHERE job_id = ?", (job_id,)).fetchone()
    assert row is not None
    return _row_to_dict(row)


def get_bridge_job(conn: sqlite3.Connection, job_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM local_bridge_jobs WHERE job_id = ? LIMIT 1", (job_id,)).fetchone()
    return _row_to_dict(row) if row else None


def list_pending_bridge_jobs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM local_bridge_jobs WHERE status = 'queued' ORDER BY created_at ASC"
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def claim_bridge_job(conn: sqlite3.Connection, job_id: str) -> dict[str, Any] | None:
    job = get_bridge_job(conn, job_id)
    if not job:
        return None
    if job["status"] == "claimed":
        return job
    if job["status"] != "queued":
        return None
    conn.execute(
        "UPDATE local_bridge_jobs SET status = 'claimed', updated_at = ? WHERE job_id = ? AND status = 'queued'",
        (now_ms(), job_id),
    )
    return get_bridge_job(conn, job_id)


def settle_bridge_job(
    conn: sqlite3.Connection, job_id: str, status: str, error: str | None = None
) -> dict[str, Any] | None:
    job = get_bridge_job(conn, job_id)
    if not job:
        return None
    if job["status"] in ("done", "failed"):
        return job
    conn.execute(
        "UPDATE local_bridge_jobs SET status = ?, error = ?, updated_at = ? WHERE job_id = ?",
        (status, error, now_ms(), job_id),
    )
    return get_bridge_job(conn, job_id)


def cancel_node_bridge_jobs(conn: sqlite3.Connection, node_id: str) -> None:
    conn.execute(
        """
        UPDATE local_bridge_jobs SET status = 'failed', error = '用户已停止/取消', updated_at = ?
        WHERE node_id = ? AND status IN ('queued', 'claimed')
        """,
        (now_ms(), node_id),
    )


def bridge_job_counts(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT status, COUNT(*) AS c FROM local_bridge_jobs GROUP BY status"
    ).fetchall()
    counts = {"queued": 0, "claimed": 0, "done": 0, "failed": 0}
    for r in rows:
        if r["status"] in counts:
            counts[r["status"]] = int(r["c"])
    return counts
