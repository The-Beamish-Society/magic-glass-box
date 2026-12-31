"""Baseline checks on the same SQLite snapshot as the authority they guard."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..domain import ValidationError
from .errors import ConflictError, NotFoundError
from .recovery_activation import initial_baseline


class BaselineMismatchError(ConflictError):
    """Retrying this launch cannot update its pinned source or approval."""


class ProjectContextChangedError(ConflictError):
    """The queued work still names an older project context."""


def admitted_pin(db: sqlite3.Connection, project_id: str) -> dict[str, Any] | None:
    """Read compact observation facts, keeping the last actual change across A-B-A."""
    row = db.execute(
        "SELECT d.sequence, json_extract(o.facts_json,'$.remote.head') AS head, "
        "json_extract(o.facts_json,'$.remote.tree') AS tree, "
        "(SELECT MAX(sequence) FROM baseline_changes WHERE project_id=d.project_id) "
        "AS change_sequence FROM baseline_decisions d JOIN project_observations o "
        "ON o.sequence=d.observation_sequence WHERE d.project_id=? "
        "AND d.decision='admit' ORDER BY d.sequence DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    if row is not None:
        return dict(row)
    initial = initial_baseline(db, project_id)
    if initial is None:
        return None
    return initial["preview"]["proposed"] | {"sequence": None, "change_sequence": None}


def selection_stale(selection: sqlite3.Row, pin: dict[str, Any] | None) -> bool:
    if pin is None:
        return False
    # The first admission can confirm the exact source of an existing plan.
    # An intervening change always requires a fresh selection, even on return.
    prior = json.loads(selection["environment_json"]).get("admitted_baseline", {})
    return (
        selection["source_revision"] != pin["head"]
        or prior.get("change_sequence") != pin["change_sequence"]
    )


def require_baseline_source(pin: dict[str, Any] | None, source: str | None) -> None:
    if pin is not None and source != pin["head"]:
        raise BaselineMismatchError(
            "source revision does not match the admitted project baseline"
        )


# An independent candidate stays launchable after the project moves. Use the
# same bindings when checking its source and when recording pending notices.
_CANDIDATE = """(
    EXISTS (SELECT 1 FROM integration_gate_review_runs WHERE run_id=r.id)
    OR EXISTS (SELECT 1 FROM integration_gate_change_runs WHERE run_id=r.id)
    OR EXISTS (SELECT 1 FROM integration_gate_maintainer_change_runs WHERE run_id=r.id)
    OR EXISTS (SELECT 1 FROM advisory_run_bindings WHERE run_id=r.id)
)"""


def require_run_baseline(
    db: sqlite3.Connection, run_id: str, source_revision: str | None
) -> None:
    """Standalone work and discovery use the project base.

    Workflow runs check their bound plan separately. A review, correction or
    advisory assignment has its own exact candidate, not a project checkout.
    """
    row = db.execute(
        f"""
        SELECT r.project_id, r.source_revision, r.context_version_id,
               {_CANDIDATE} AS candidate
        FROM runs r WHERE r.id=?
          AND NOT EXISTS (SELECT 1 FROM workflow_run_bindings WHERE run_id=r.id)
          AND NOT EXISTS (SELECT 1 FROM work_planning_run_bindings WHERE run_id=r.id)
        """,  # noqa: S608 - only the fixed candidate predicate is interpolated
        (run_id,),
    ).fetchone()
    if row is None:
        return
    pin = admitted_pin(db, row["project_id"])
    if pin is None:
        return
    if row["candidate"]:
        if source_revision is not None and source_revision != row["source_revision"]:
            raise ConflictError("candidate source revision changed")
    else:
        require_baseline_source(pin, row["source_revision"])
        if source_revision is not None:
            require_baseline_source(pin, source_revision)
    context = db.execute(
        "SELECT id FROM project_context_versions WHERE project_id=? "
        "ORDER BY version DESC LIMIT 1",
        (row["project_id"],),
    ).fetchone()
    if context["id"] != row["context_version_id"]:
        raise ProjectContextChangedError("project context changed")


def notify_affected_runs(
    db: sqlite3.Connection, project_id: str, decision: int, preview: dict[str, Any]
) -> None:
    """A launch and an admission serialize on the same writer lock."""
    prior = preview["prior"]
    proposed = preview["proposed"]
    if prior and prior["revision"] == proposed:
        return
    db.execute(
        f"""
        INSERT INTO baseline_notices(run_id, decision_sequence, source_revision)
        SELECT id, ?, source_revision FROM runs r WHERE project_id=?
          AND (? OR source_revision IS NOT ?)
          AND (state IN ('running','waiting_for_input','paused') OR (
            state IN ('queued','preparing')
            AND NOT EXISTS (SELECT 1 FROM workflow_run_bindings WHERE run_id=r.id)
            AND {_CANDIDATE}
          ))
        """,  # noqa: S608 - only the fixed candidate predicate is interpolated
        (decision, project_id, prior is not None, proposed["head"]),
    )


_NOTICE = """
    SELECT n.decision_sequence,n.source_revision,r.context_version_id,
           json_extract(o.facts_json,'$.remote.head') AS head,
           json_extract(o.facts_json,'$.remote.tree') AS tree,
           d.observation_sequence,d.decided_at,a.attempt_id,a.acknowledged_at
    FROM baseline_notices n
    JOIN runs r ON r.id=n.run_id
    JOIN baseline_decisions d ON d.sequence=n.decision_sequence
    JOIN project_observations o ON o.sequence=d.observation_sequence
    LEFT JOIN baseline_acknowledgements a USING (run_id,decision_sequence)
    WHERE n.run_id=?
"""


def drift_status(db: sqlite3.Connection, run_id: str) -> dict[str, Any]:
    """Expose the oldest obligation and newest change with bounded output."""
    latest = db.execute(
        _NOTICE + " ORDER BY n.decision_sequence DESC LIMIT 1", (run_id,)
    ).fetchone()
    if latest is None:
        return {"latest": None, "pending_count": 0, "next": None}
    pending = db.execute(
        "SELECT COUNT(*), MIN(n.decision_sequence) FROM baseline_notices n "
        "LEFT JOIN baseline_acknowledgements a USING (run_id,decision_sequence) "
        "WHERE n.run_id=? AND a.run_id IS NULL",
        (run_id,),
    ).fetchone()
    oldest = None
    if pending[0]:
        oldest = dict(
            db.execute(
                _NOTICE + " AND n.decision_sequence=?", (run_id, pending[1])
            ).fetchone()
        )
    return {"latest": dict(latest), "pending_count": pending[0], "next": oldest}


class BaselineDispatchStorage:
    def baseline_notices(self, run_id: str, *, after: int = 0) -> list[dict[str, Any]]:
        """Return one page in admission order, including historical receipts."""
        if type(after) is not int or not 0 <= after < 2**63:
            raise ValidationError("invalid baseline notice cursor")
        with self._read_snapshot() as db:
            self._check_schema_version(db)
            if (
                db.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone()
                is None
            ):
                raise NotFoundError("run not found")
            rows = db.execute(
                _NOTICE + " AND n.decision_sequence>? "
                "ORDER BY n.decision_sequence LIMIT 100",
                (run_id, after),
            )
            return [dict(row) for row in rows]

    def acknowledge_baseline(
        self, run_id: str, *, decision_sequence: int, head: str, tree: str
    ) -> dict[str, Any]:
        """Only the run-scoped gateway can record its own receipt."""
        if type(decision_sequence) is not int or not 1 <= decision_sequence < 2**63:
            raise ValidationError("invalid baseline decision sequence")
        if not isinstance(head, str) or not isinstance(tree, str):
            raise ValidationError("expected baseline head and tree")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            notice = db.execute(
                _NOTICE + " AND n.decision_sequence=? AND r.state='running'",
                (run_id, decision_sequence),
            ).fetchone()
            if notice is None or notice["head"] != head or notice["tree"] != tree:
                raise ConflictError(
                    "baseline notice does not match this running worker"
                )
            worker = db.execute(
                "SELECT id FROM run_attempts WHERE run_id=? AND state='running'",
                (run_id,),
            ).fetchone()
            if worker is None:
                raise ConflictError("baseline receipt requires a running attempt")
            at = notice["acknowledged_at"]
            attempt_id = notice["attempt_id"]
            if at is None:
                at = self.now()
                attempt_id = worker["id"]
                db.execute(
                    "INSERT INTO baseline_acknowledgements "
                    "(run_id,decision_sequence,attempt_id,acknowledged_at) "
                    "VALUES (?,?,?,?)",
                    (run_id, decision_sequence, attempt_id, at),
                )
            db.commit()
        return {
            "decision_sequence": decision_sequence,
            "head": head,
            "tree": tree,
            "attempt_id": attempt_id,
            "acknowledged_at": at,
        }
