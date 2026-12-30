"""An explicit, reviewed proposal. No generation, work or grant is created here."""

from __future__ import annotations

import sqlite3
from collections import Counter
from dataclasses import dataclass
from typing import Any

from ..domain import ValidationError, require_string
from .errors import ConcurrentUpdateError, ConflictError

Record = dict[str, Any]

# Claims that can still produce a result or external effect must settle first.
# Outstanding decisions and dormant work remain holds on the original record.
_SETTLE = {
    "krab_operation": ("uncertain",),
    "krab_pin": ("unresolved",),
    "attempt": ("preparing", "running"),
    "run": ("preparing", "running"),
    "supervisor_action": ("claimed",),
    "assignment": ("claimed",),
    "escalation": ("claimed",),
    "queue": ("claimed", "awaiting_receipt"),
    "landing_plan": ("pending",),
    "provider_landing": ("pending",),
    "provider_effect": ("pending", "uncertain"),
    "service_operation": ("dispatching", "uncertain"),
}

_HOLD = {
    "krab_operation": ("unlinked",),
    "krab_reply_hold": ("held",),
    "run": ("waiting_for_input", "paused", "queued"),
    "queue": ("queued", "refold_required"),
    "target_hold": ("open",),
    "dependency": ("active",),
    "assignment": ("open",),
    "interaction": ("open",),
    "planning_ruling": ("open",),
    "workflow_ruling": ("open",),
    "supervisor_action": ("pending", "exhausted"),
    "closeout": ("open",),
    "escalation": ("pending", "exhausted"),
    "provider_recovery": ("active",),
    "workflow": ("active",),
    "discovery": ("active",),
    "advisory": ("active",),
    "service_operation": ("pending", "retryable", "throttled"),
    "selection": (
        "selected",
        "planned",
        "ready",
        "needs_refinement",
        "changes_requested",
        "ruling_required",
        "replan_required",
    ),
    "manual_wake": ("requested", "delivered", "escalated"),
}


def treatment(row: Record) -> str:
    kind, state = row["kind"], row.get("state")
    if kind == "charter":
        return "context"
    if kind == "invocation":
        # A terminal ambiguous reply already consumes its full reservation.
        # Keep the uncertainty visible without waiting for a second reply.
        if row["outcome"] == "dispatching" or row["accounting_status"] == "reserved":
            return "settle"
        return "accounting"
    if kind in ("worker_storage", "provider_reservation") or state in _SETTLE.get(
        kind, ()
    ):
        return "settle"
    if state in _HOLD.get(kind, ()):
        return "hold"
    return "archive"


def _selection(ids: object) -> frozenset[str]:
    if not isinstance(ids, (list, tuple)) or len(ids) > 64:
        raise ValidationError("select at most 64 IDs per list")
    for value in ids:
        require_string(value, field="selected ID", max_bytes=128)
    selected = frozenset(ids)
    if len(selected) != len(ids):
        raise ValidationError("duplicate selection")
    return selected


@dataclass(frozen=True)
class Choices:
    freeze_version: int
    knowledge: frozenset[str]
    threads: frozenset[str]

    @classmethod
    def parse(
        cls, expected_version: int, carry: object, propose_threads: object
    ) -> Choices:
        if type(expected_version) is not int or not 1 <= expected_version < 2**63:
            raise ValidationError("expected a positive freeze version")
        return cls(expected_version, _selection(carry), _selection(propose_threads))


def confirmation(db: sqlite3.Connection, event: Record) -> Record | None:
    row = db.execute(
        "SELECT project_id,generation,freeze_version,sequence,recorded_by,"
        "authority_version,recorded_at,plan_sha256,justification "
        "FROM project_recovery_confirmations "
        "WHERE project_id=? AND generation=? AND freeze_version=? "
        "ORDER BY sequence DESC LIMIT 1",
        (event["project_id"], event["generation"], event["version"]),
    ).fetchone()
    return dict(row) if row is not None else None


def frozen_inputs(
    db: sqlite3.Connection, event: Record, current: Record, choices: Choices
) -> Record:
    if not event["frozen"]:
        raise ConflictError("project must be frozen before planning a successor")
    if event["version"] != choices.freeze_version:
        raise ConcurrentUpdateError("recovery freeze changed")
    proposal = event["preview"]
    observed = current["observation"]
    # A new observation may refresh the same replacement, never retarget a freeze.
    if (
        current["prior"] != proposal["prior"]
        or observed["remote"] != proposal["proposed"]
        or any(
            observed[key] != proposal["observation"][key]
            for key in ("source_id", "ref")
        )
    ):
        raise ConflictError("target differs from the frozen proposal")
    previous = confirmation(db, event)
    return {
        "reason": proposal["reason"],
        "restoration_attempts": proposal["restoration_attempts"],
        "frozen_reconciliation_sha256": event["reconciliation_sha256"],
        "previous_confirmation": previous["sequence"] if previous else 0,
    }


def prepare(preview: Record, records: list[Record], choices: Choices) -> list[Record]:
    grant = preview["authority"]
    generation = grant["generation"]
    if generation == 2**63 - 1:
        raise ConflictError("no successor generation available")
    identity = {"project_id": grant["project_id"], "generation": generation}
    knowledge = []
    proposals = []
    # The work inventory emits every item's versions in ascending order.
    latest = {
        r["work_item_id"]: r["id"] for r in records if r["kind"] == "item_version"
    }
    rows = []
    for row in records:
        kind = row["kind"]
        action = treatment(row)
        if kind in ("log", "checkpoint") and row["id"] in choices.knowledge:
            action = "reference"
            knowledge.append(
                {"kind": kind, "id": row["id"], "content_sha256": row["content_sha256"]}
            )
        if (
            kind == "thread"
            and row["state"] == "active"
            and row["id"] in choices.threads
        ):
            action = "proposal"
            item = row["work_item_id"]
            proposals.append(
                {
                    "thread_id": row["id"],
                    "work_item_id": item,
                    "work_item_version_id": latest[item],
                }
            )
        rows.append(row | {"treatment": action})
    if len(knowledge) != len(choices.knowledge) or len(proposals) != len(
        choices.threads
    ):
        raise ConflictError(
            "select only this project's log entries, checkpoints and active threads"
        )
    preview["succession"] = {
        "predecessor": identity,
        "successor": identity | {"generation": generation + 1},
        "freeze_version": choices.freeze_version,
        "previous_confirmation": preview.pop("previous_confirmation"),
        "knowledge": knowledge,
        "proposals": proposals,
        "counts": dict(Counter(r["treatment"] for r in rows)),
        "transfer_permissions": False,
        "preserve_spend": True,
    }
    return rows


def record_confirmation(
    db: sqlite3.Connection,
    preview: Record,
    *,
    plan_sha256: str,
    justification: str,
    at: str,
    preview_json: str,
    evidence_json: str,
) -> Record:
    grant = preview["authority"]
    plan = preview["succession"]
    row = db.execute(
        "INSERT INTO project_recovery_confirmations "
        "(project_id,generation,freeze_version,sequence,recorded_by,authority_version,"
        "recorded_at,plan_sha256,justification,preview_json,evidence_json) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?) "
        "RETURNING project_id,generation,freeze_version,sequence,recorded_by,"
        "authority_version,recorded_at,plan_sha256,justification",
        (
            grant["project_id"],
            grant["generation"],
            plan["freeze_version"],
            plan["previous_confirmation"] + 1,
            grant["user_id"],
            grant["version"],
            at,
            plan_sha256,
            justification,
            preview_json,
            evidence_json,
        ),
    ).fetchone()
    return dict(row)
