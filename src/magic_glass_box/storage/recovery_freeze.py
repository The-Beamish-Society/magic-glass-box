"""Project-local recovery events. Callers serialize decisions with BEGIN IMMEDIATE."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..domain import canonical_json
from .errors import ConcurrentUpdateError


def current_event(
    db: sqlite3.Connection, project_id: str, generation: int
) -> dict[str, Any]:
    row = db.execute(
        "SELECT * FROM project_recovery_events WHERE project_id=? AND generation=? "
        "ORDER BY version DESC LIMIT 1",
        (project_id, generation),
    ).fetchone()
    if row is None:
        return {
            "project_id": project_id,
            "generation": generation,
            "version": 0,
            "frozen": False,
        }
    event = dict(row)
    event["frozen"] = bool(event["frozen"])
    preview = event.pop("preview_json")
    if preview is not None:
        event["preview"] = json.loads(preview)
    return event


def record_event(
    db: sqlite3.Connection,
    grant: dict[str, Any],
    *,
    version: int,
    at: str,
    reason: str,
    preview: dict[str, Any] | None = None,
    digest: str | None = None,
) -> dict[str, Any]:
    project_id, generation = grant["project_id"], grant["generation"]
    db.execute(
        "INSERT INTO project_recovery_events "
        "(project_id,generation,version,frozen,recorded_by,authority_version,"
        "recorded_at,reason,preview_json,reconciliation_sha256) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            project_id,
            generation,
            version,
            preview is not None,
            grant["user_id"],
            grant["version"],
            at,
            reason,
            canonical_json(preview) if preview is not None else None,
            digest,
        ),
    )
    return current_event(db, project_id, generation)


class RecoveryFrozenError(ConcurrentUpdateError):
    """An authorized freeze intervened. A supervisor can defer this action."""


def require_unfrozen(db: sqlite3.Connection, project_id: str) -> None:
    """Check within the same write transaction as the start or dispatch."""
    if (
        db.execute(
            "SELECT 1 FROM frozen_projects WHERE project_id=?", (project_id,)
        ).fetchone()
        is not None
    ):
        raise RecoveryFrozenError("project is frozen for recovery")
