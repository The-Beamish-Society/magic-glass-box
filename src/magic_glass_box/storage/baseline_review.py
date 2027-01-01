"""Compare stored evidence with the admitted source in the caller's transaction."""

from __future__ import annotations

import sqlite3
from typing import Any

from ..domain import canonical_json
from .baseline import _record as observation_record
from .baseline_dispatch import admitted_pin
from .errors import ConflictError


def pin_policy(db: sqlite3.Connection, policy: str, project: str) -> None:
    """An idempotent policy replay must never acquire a newer generation."""
    db.execute(
        "INSERT INTO baseline_policy_pins(policy_id, change_sequence) "
        "SELECT ?, MAX(sequence) FROM baseline_changes WHERE project_id=? "
        "HAVING MAX(sequence) IS NOT NULL",
        (policy, project),
    )


def latest_observation(db: sqlite3.Connection, project: str) -> dict[str, Any] | None:
    """A read from another mirror cannot attest freshness on the selected source."""
    row = db.execute(
        """
        WITH selected AS (SELECT o.ref,o.source_id FROM baseline_decisions d
        JOIN project_observations o ON o.sequence=d.observation_sequence
        WHERE d.project_id=? AND d.decision='admit' ORDER BY d.sequence DESC LIMIT 1)
        SELECT o.* FROM project_observations o LEFT JOIN selected s ON 1
        WHERE o.project_id=? AND (s.ref IS NULL OR (s.ref=o.ref AND
            s.source_id=o.source_id))
        ORDER BY o.sequence DESC LIMIT 1""",
        (project, project),
    ).fetchone()
    return observation_record(row) if row else None


def review_status(db: sqlite3.Connection, policy_id: str) -> dict[str, Any]:
    row = db.execute(
        """SELECT p.project_id, p.expected_base_revision, p.context_version_id,
            (SELECT id FROM project_context_versions WHERE project_id=p.project_id
             ORDER BY version DESC LIMIT 1) AS current_context,
            r.current_revision, pin.change_sequence, d.decision_sequence AS deferred,
            CASE WHEN b.correction_round>0 AND p.expected_base_revision=c.base_revision
                 THEN e.source_revision ELSE p.expected_base_revision END AS review_base
        FROM integration_gate_policies p
        JOIN integration_candidates c ON c.id=p.candidate_id
        LEFT JOIN workflow_run_bindings b ON b.run_id=c.producer_run_id
        LEFT JOIN workflow_executions e ON e.id=b.execution_id
        LEFT JOIN baseline_policy_pins pin ON pin.policy_id=p.id
        LEFT JOIN integration_refs r ON r.project_id=p.project_id
            AND r.integration_ref=p.integration_ref
        LEFT JOIN baseline_deferred_targets d ON d.ref_id=r.id
        WHERE p.id=?""",
        (policy_id,),
    ).fetchone()
    pin = admitted_pin(db, row["project_id"])
    reasons = []
    if pin is not None:
        # A receipt can advance the integration lane before the next project
        # admission. A workflow correction may start on a prior candidate.
        # Its separate chain proof is still required for actual landing.
        target = row["current_revision"] or pin["head"]
        if len(row["expected_base_revision"]) != len(pin["head"]):
            reasons.append("integration_object_format")
        if (
            row["review_base"] != target
            or row["change_sequence"] != pin["change_sequence"]
        ):
            reasons.append("project_baseline")
        if row["deferred"] is not None:
            reasons.append("landing_reconciliation")
        if row["context_version_id"] != row["current_context"]:
            reasons.append("project_context")
    disposition = db.execute(
        "SELECT * FROM baseline_dispositions WHERE work_thread_id=("
        "SELECT work_thread_id FROM integration_gate_policies WHERE id=?) "
        "ORDER BY version DESC LIMIT 1",
        (policy_id,),
    ).fetchone()
    if disposition and disposition["disposition"] != "unaffected":
        reasons.append(disposition["disposition"])
    return {
        "admitted_baseline": pin,
        "observation": latest_observation(db, row["project_id"]),
        "stale_reasons": reasons,
        "disposition": dict(disposition) if disposition else None,
    }


def align_integration(
    db: sqlite3.Connection, decision: sqlite3.Row, *, upgrade: bool = False
) -> None:
    """Route an explicit admission through the queue without changing issued work."""
    project = decision["project_id"]
    target = db.execute(
        """SELECT r.id,r.current_revision,r.object_format,
            json_extract(o.facts_json,'$.remote.head') AS head,
            EXISTS(SELECT 1 FROM baseline_deferred_targets WHERE ref_id=r.id)
            AS deferred,
            EXISTS(SELECT 1 FROM integration_queue_items WHERE integration_ref_id=r.id
                   AND state='awaiting_receipt') AS issued
        FROM project_observations o JOIN integration_refs r
        ON r.project_id=o.project_id AND r.integration_ref=o.ref
        WHERE o.sequence=? AND o.project_id=?""",
        (decision["observation_sequence"], project),
    ).fetchone()
    if target is None:
        return
    head = target["head"]
    seq = decision["sequence"]
    prior = db.execute(
        "SELECT json_extract(preview_json,'$.prior.revision.head') FROM "
        "baseline_decisions WHERE sequence=?",
        (seq,),
    ).fetchone()[0]
    if not (upgrade or target["deferred"]) and (
        prior == head or (prior is None and target["current_revision"] == head)
    ):
        return
    if (
        upgrade
        and target["current_revision"] == head
        and not db.execute(
            "SELECT 1 FROM baseline_changes WHERE project_id=?", (project,)
        ).fetchone()
    ):
        return
    # A pre-v69 landing can be newer than the admission. Do not rewind
    # a receipted ref during migration or infer remote ordering from clocks.
    ambiguous = (
        upgrade
        and target["current_revision"] != head
        and db.execute(
            "SELECT 1 FROM integration_queue_items WHERE "
            "integration_ref_id=? AND state='landed' LIMIT 1",
            (target["id"],),
        ).fetchone()
        is not None
    )
    incompatible = len(head) != len(target["current_revision"])
    # v68 allowed independent admission and queue formats. Keep this ref
    # held for reconciliation without making the other projects unopenable.
    if target["issued"] or ambiguous or (upgrade and incompatible):
        # Settlement must still see the original ref and queue version. Only
        # another fresh decision after settlement can release this hold.
        db.execute(
            "INSERT OR REPLACE INTO "
            "baseline_deferred_targets(ref_id,decision_sequence) VALUES (?,?)",
            (target["id"], seq),
        )
        return
    if incompatible:
        raise ConflictError(
            f"integration object format differs on project {project}, "
            f"ref {target['id']}. Check the repository and recovery history."
        )
    db.execute("DELETE FROM baseline_deferred_targets WHERE ref_id=?", (target["id"],))
    now = decision["decided_at"]
    db.execute(
        "UPDATE integration_refs SET "
        "current_revision=?,version=version+1,updated_at=? WHERE id=?",
        (head, now, target["id"]),
    )
    db.execute(
        """INSERT INTO integration_queue_events
        (queue_item_id,sequence,kind,from_state,to_state,actor,metadata_json,created_at)
        SELECT id,event_sequence+1,'queue.refold_required',state,'refold_required',?,?,?
        FROM integration_queue_items WHERE integration_ref_id=?
        AND state IN ('queued','claimed','refold_required')""",
        (
            decision["recorded_by"],
            canonical_json({"baseline_decision": seq, "new_base_revision": head}),
            now,
            target["id"],
        ),
    )
    db.execute(
        """UPDATE integration_queue_items SET
            state='refold_required',current_fold_id=NULL,
        owner_id=NULL,lease_expires_at=NULL,version=version+1,
            event_sequence=event_sequence+1,updated_at=?
        WHERE integration_ref_id=? AND state IN
            ('queued','claimed','refold_required')""",
        (now, target["id"]),
    )


def upgrade_reviews(db: sqlite3.Connection) -> None:
    # Version 68 did not pin review generations. Never guess a fresh approval.
    rows = db.execute("""
        SELECT * FROM baseline_decisions WHERE sequence IN (
            SELECT MAX(d.sequence) FROM baseline_decisions d JOIN current_projects p
            ON p.id=d.project_id WHERE d.decision='admit'
            AND EXISTS(SELECT 1 FROM integration_refs r WHERE r.project_id=p.id)
            GROUP BY d.project_id
        )""")
    for decision in rows:
        align_integration(db, decision, upgrade=True)
