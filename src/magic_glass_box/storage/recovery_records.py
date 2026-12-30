"""Project work and obligations for a read-only recovery comparison."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from typing import Any

from ..domain import canonical_json, content_sha256
from ..krab_reconciliation import reconcile_records
from ..recovery_review import MAX_BYTES, MAX_RECORDS
from .errors import ConflictError
from .krab import latest_inventory

# Keep the historical owner in each join. In particular, a thread generation is
# local to a work item and an unbound capability can still have an uncertain effect.
# Only select review fields. No session messages, operation bodies, credentials,
# model requests, command lines, local source paths or worker transcripts.
# A heartbeat can renew an attempt, supervisor action, escalation or
# provider reservation during a paged review. Omit just their moving
# deadlines. A takeover changes the version, and reservation release or
# replacement removes its ID. Never use this inventory to decide expiry.
_RECENT_KRAB_OUTCOMES = 64
_KRAB_OPERATIONS = """
        SELECT o.id,o.operation,o.instance_id,o.actor_id,o.session_id,o.target_id,
               o.metadata_json AS request, r.item_id,r.metadata_json AS receipt,
               o.started_at,r.received_at,
               CASE WHEN r.operation_id IS NULL THEN 'uncertain'
                    ELSE 'received' END AS state
        FROM krab_operations o
        LEFT JOIN krab_receipts r ON r.operation_id=o.id
        WHERE o.project_id=?"""
_HISTORY = {
    "krab_operation": _KRAB_OPERATIONS + " ORDER BY o.started_at DESC,o.id",
    "krab_reply_hold": """
        SELECT h.item_id AS id,h.interaction_id,h.observed_at,'held' AS state
        FROM krab_reply_holds h
        JOIN interactions i ON i.id=h.interaction_id
        JOIN runs r ON r.id=i.run_id WHERE r.project_id=?
        ORDER BY h.item_id,h.interaction_id""",
    "baseline_decision": """
        SELECT sequence, observation_sequence, decision, recorded_by, decided_at
        FROM baseline_decisions WHERE project_id=? ORDER BY sequence""",
    "item_version": """
        SELECT v.id, v.work_item_id, v.version, v.content_sha256,
               json_extract(v.content_json, '$.title') AS untrusted_title
        FROM work_items i JOIN work_item_versions v ON v.work_item_id=i.id
        WHERE i.project_id=? ORDER BY i.id,v.version""",
    "thread": """
        SELECT t.id, t.work_item_id, t.generation, t.state, t.version, t.log_sequence,
               t.completed_at
        FROM work_items i JOIN work_threads t ON t.work_item_id=i.id
        WHERE i.project_id=? ORDER BY i.id,t.generation""",
    "thread_event": """
        SELECT e.id, e.work_thread_id, e.sequence, e.kind AS event, e.actor_id,
               json_extract(e.metadata_json, '$.outcome_entry_id') AS outcome_entry_id
        FROM work_items i JOIN work_threads t ON t.work_item_id=i.id
        JOIN work_thread_events e ON e.work_thread_id=t.id
        WHERE i.project_id=? ORDER BY t.id,e.sequence""",
    "checkpoint": """
        SELECT c.id, c.work_thread_id, c.version, c.through_sequence, c.content_sha256,
               json_extract(c.content_json, '$.summary') AS untrusted_summary
        FROM work_items i JOIN work_threads t ON t.work_item_id=i.id
        JOIN work_memory_checkpoints c ON c.work_thread_id=t.id
        WHERE i.project_id=? ORDER BY t.id,c.version""",
    "log": """
        SELECT l.id, l.work_thread_id, l.sequence, l.kind AS entry_kind,
               l.content_sha256,
               l.author_run_id, l.actor_id, l.workflow_execution_id,
               json_extract(l.content_json, '$.summary') AS untrusted_summary,
               json_extract(l.content_json, '$.candidate_revision')
                   AS candidate_revision,
               json_extract(l.content_json, '$.review_outcome') AS review_outcome
        FROM work_items i JOIN work_threads t ON t.work_item_id=i.id
        JOIN work_log_entries l ON l.work_thread_id=t.id
        WHERE i.project_id=? ORDER BY t.id,l.sequence""",
    "assignment": """
        SELECT a.id, a.work_thread_id, a.sequence, a.version, a.state, a.content_sha256,
               a.claimed_by_attempt_id, a.result_entry_id, a.lease_expires_at
        FROM work_items i JOIN work_threads t ON t.work_item_id=i.id
        JOIN work_assignments a ON a.work_thread_id=t.id
        WHERE i.project_id=? ORDER BY t.id,a.sequence""",
    "selection": """
        SELECT id, work_thread_id, work_item_version_id, state, version, content_sha256
        FROM work_planning_selections WHERE project_id=? ORDER BY id""",
    "readiness": """
        SELECT a.id, a.selection_id, a.selection_version, a.verdict, a.content_sha256
        FROM work_planning_selections s
        JOIN work_readiness_assessments a ON a.selection_id=s.id
        WHERE s.project_id=? ORDER BY s.id,a.selection_version,a.id""",
    "plan": """
        SELECT p.id, p.selection_id, p.sequence, p.readiness_assessment_id,
               p.content_sha256, p.author_run_id
        FROM work_planning_selections s JOIN work_plans p ON p.selection_id=s.id
        WHERE s.project_id=? ORDER BY s.id,p.sequence""",
    "plan_disposition": """
        SELECT d.id, d.selection_id, d.plan_id, d.decision, d.recorded_by,
               d.content_sha256
        FROM work_planning_selections s
        JOIN work_plan_dispositions d ON d.selection_id=s.id
        WHERE s.project_id=? ORDER BY s.id,d.selection_version,d.id""",
    "planning_ruling": """
        SELECT r.id, r.selection_id, r.sequence, r.state, r.decision, r.resolved_by
        FROM work_planning_selections s
        JOIN work_planning_rulings r ON r.selection_id=s.id
        WHERE s.project_id=? ORDER BY s.id,r.sequence""",
    "discovery": """
        SELECT id, work_thread_id, stage, state, version, content_sha256
        FROM discovery_executions WHERE project_id=? ORDER BY id""",
    "discovery_ruling": """
        SELECT r.id, r.execution_id, r.sequence, r.disposition AS ruling_disposition,
               r.interaction_id, r.content_sha256
        FROM discovery_executions e JOIN discovery_rulings r ON r.execution_id=e.id
        WHERE e.project_id=? ORDER BY e.id,r.sequence""",
    "advisory": """
        SELECT id, work_thread_id, stage, state, version, content_sha256
        FROM advisory_executions WHERE project_id=? ORDER BY id""",
    "workflow": """
        SELECT id, work_thread_id, state, stage, version, content_sha256
        FROM workflow_executions WHERE project_id=? ORDER BY id""",
    "workflow_ruling": """
        SELECT r.id, r.execution_id, r.kind AS ruling_kind, r.state, r.version,
               r.decision,
               r.resolved_by, r.provider_landing_id, r.landing_plan_id
        FROM workflow_executions e JOIN workflow_rulings r ON r.execution_id=e.id
        WHERE e.project_id=? ORDER BY r.id""",
    "manual_wake": """
        SELECT w.id, w.execution_id, w.run_id, w.state, w.version, w.wake_class
        FROM workflow_executions e JOIN workflow_manual_wakes w ON w.execution_id=e.id
        WHERE e.project_id=? ORDER BY w.id""",
    "completion": """
        SELECT c.execution_id, c.queue_item_id, c.receipt_id, c.outcome_entry_id,
               c.candidate_id, c.policy_id, c.observed_revision, c.completed_by
        FROM workflow_executions e JOIN workflow_completions c ON c.execution_id=e.id
        WHERE e.project_id=? ORDER BY e.id""",
    "closeout": """
        SELECT o.id, o.workflow_execution_id, o.kind AS obligation, o.deadline,
               o.state, o.version, o.resolved_by, o.resolution
        FROM workflow_executions e
        JOIN workflow_closeout_obligations o ON o.workflow_execution_id=e.id
        WHERE e.project_id=? ORDER BY o.id""",
    "run": """
        SELECT id, work_thread_id, work_item_version_id, state, version, source_revision
        FROM runs WHERE project_id=? ORDER BY id""",
    "supervisor_action": """
        SELECT a.id, a.kind AS action, a.subject_id, a.subject_version,
               a.run_id, a.workflow_execution_id, a.discovery_execution_id,
               a.advisory_execution_id, a.planning_selection_id, a.state,
               a.version, a.available_at
        FROM supervisor_actions a
        LEFT JOIN runs r ON r.id=a.run_id
        LEFT JOIN workflow_executions w ON w.id=a.workflow_execution_id
        LEFT JOIN discovery_executions d ON d.id=a.discovery_execution_id
        LEFT JOIN advisory_executions v ON v.id=a.advisory_execution_id
        LEFT JOIN work_planning_selections p ON p.id=a.planning_selection_id
        WHERE a.state!='succeeded'
          AND ? IN (r.project_id,w.project_id,d.project_id,v.project_id,p.project_id)
        ORDER BY a.id""",
    "escalation": """
        SELECT e.id, e.run_id, e.kind AS reason, e.subject_type, e.subject_id,
               e.channel, e.state, e.version, e.attempt_count, e.available_at,
               e.delivered_at
        FROM runs r JOIN supervisor_escalations e ON e.run_id=r.id
        WHERE r.project_id=? ORDER BY e.id""",
    "attempt": """
        SELECT a.id, a.run_id, a.state, a.version, a.source_revision,
               a.cancel_requested_at, b.id AS result_id,
               b.content_sha256 AS result_sha256
        FROM runs r JOIN run_attempts a ON a.run_id=r.id
        LEFT JOIN attempt_results b ON b.attempt_id=a.id
        WHERE r.project_id=? ORDER BY r.id,a.sequence""",
    "interaction": """
        SELECT i.id, i.run_id, i.attempt_id, i.kind AS interaction_kind, i.state,
               i.request_item_id,i.response_item_id,r.krab_session_id,
               reply.reply_to,reply.reply_seq,i.version
        FROM runs r JOIN interactions i ON i.run_id=r.id
        LEFT JOIN krab_interaction_replies reply ON reply.interaction_id=i.id
        WHERE r.project_id=? ORDER BY i.id""",
    "worker_storage": """
        SELECT s.id, s.attempt_id, s.state, s.version, s.max_bytes, s.max_inodes
        FROM runs r JOIN run_attempts a ON a.run_id=r.id
        JOIN worker_storage_reservations s ON s.attempt_id=a.id
        WHERE r.project_id=? AND s.state!='released' ORDER BY s.id""",
    "provider_reservation": """
        SELECT s.id, s.run_id, s.attempt_id
        FROM runs r JOIN provider_dispatch_reservations s ON s.run_id=r.id
        WHERE r.project_id=? ORDER BY s.id""",
    "invocation": """
        SELECT v.id, v.run_id, v.outcome, v.accounting_status, v.reserved_microusd,
               v.accounted_microusd, v.estimated_microusd, v.budget_policy_sha256
        FROM runs r JOIN provider_invocations v ON v.run_id=r.id
        WHERE r.project_id=? ORDER BY v.id""",
    "provider_recovery": """
        SELECT p.id, p.run_id, p.invocation_id, p.state, p.version, p.eligible_at
        FROM runs r JOIN provider_recoveries p ON p.run_id=r.id
        WHERE r.project_id=? ORDER BY p.id""",
    "dependency": """
        SELECT id, dependent_work_item_id, prerequisite_work_item_id, state, version
        FROM work_item_landing_dependencies WHERE project_id=? ORDER BY id""",
    "queue": """
        SELECT q.id, q.work_item_id, q.work_thread_id, q.state, q.version,
               q.event_sequence,
               q.current_fold_id, q.current_policy_id, q.candidate_id,
                   q.landed_receipt_id,
               q.lease_expires_at, r.integration_ref, r.current_revision, r.version AS
                   ref_version
        FROM integration_queue_items q
        JOIN integration_refs r ON r.id=q.integration_ref_id
        WHERE q.project_id=? ORDER BY q.id""",
    "gate_evidence": """
        SELECT v.id, v.policy_id, v.candidate_id, v.head_revision, v.gate_name,
               v.content_sha256, v.outcome, v.recorded_by, v.reviewer_run_id
        FROM integration_gate_policies g
        JOIN integration_gate_evidence v ON v.policy_id=g.id
        WHERE g.project_id=? ORDER BY g.id,v.sequence""",
    "maintainer_review": """
        SELECT v.id, v.policy_id, v.candidate_id, v.head_revision,
               v.content_sha256, v.decision, v.recorded_by
        FROM integration_gate_policies g
        JOIN integration_maintainer_reviews v ON v.policy_id=g.id
        WHERE g.project_id=? ORDER BY g.id,v.sequence""",
    "target_hold": """
        SELECT h.id, h.workflow_execution_id, h.integration_ref_id, h.placement_kind,
               h.state, h.version
        FROM integration_refs r
        JOIN integration_target_holds h ON h.integration_ref_id=r.id
        WHERE r.project_id=? ORDER BY h.id""",
    "landing_plan": """
        SELECT p.id, p.queue_item_id, p.state, p.content_sha256, r.id AS receipt_id,
               r.observed_revision, r.assurance, r.content_sha256 AS receipt_sha256
        FROM integration_queue_items q
        JOIN integration_landing_plans p ON p.queue_item_id=q.id
        LEFT JOIN integration_landing_receipts r ON r.plan_id=p.id
        WHERE q.project_id=? ORDER BY q.id,p.sequence""",
    "provider_landing": """
        SELECT p.id, p.queue_item_id, p.service_operation_id, p.state, p.content_sha256,
               r.id AS receipt_id, r.observed_revision, r.assurance, r.content_sha256 AS
                   receipt_sha256
        FROM integration_queue_items q
        JOIN integration_provider_landings p ON p.queue_item_id=q.id
        LEFT JOIN integration_landing_receipts r ON r.provider_landing_id=p.id
        WHERE q.project_id=? ORDER BY q.id,p.sequence""",
    "service_operation": """
        SELECT o.id, o.state, o.version, o.capability_name, o.capability_mode,
               o.content_sha256,
               b.id AS binding_id, b.version AS binding_version
        FROM project_capability_bindings b JOIN service_operation_capability_bindings x
          ON x.project_capability_binding_id=b.id
        JOIN service_operations o ON o.id=x.operation_id
        WHERE b.project_id=? ORDER BY o.id""",
    "service_attempt": """
        SELECT a.id, a.operation_id, a.sequence, a.phase, a.outcome, a.lease_expires_at,
               a.finished_at, a.receipt_sha256
        FROM project_capability_bindings b JOIN service_operation_capability_bindings x
          ON x.project_capability_binding_id=b.id
        JOIN service_operation_attempts a ON a.operation_id=x.operation_id
        WHERE b.project_id=? ORDER BY a.operation_id,a.sequence""",
    "provider_intent": """
        SELECT i.id, i.workflow_execution_id, i.candidate_id, i.gate_policy_id,
               i.work_item_version_id, i.content_sha256
        FROM workflow_executions e
        JOIN workflow_provider_intents i ON i.workflow_execution_id=e.id
        WHERE e.project_id=? ORDER BY i.id""",
    "provider_effect": """
        SELECT f.id, i.workflow_execution_id, f.intent_id, f.capability_name,
               f.service_operation_id,
               f.state, f.fact_sha256, f.conforms_intent
        FROM workflow_executions e
        JOIN workflow_provider_intents i ON i.workflow_execution_id=e.id
        JOIN workflow_provider_effects f ON f.intent_id=i.id
        WHERE e.project_id=? ORDER BY f.id""",
}

_LANDED = """
    SELECT q.id AS queue_item_id, q.work_item_id, q.work_thread_id, q.candidate_id,
           f.integration_ref, u.work_item_version_id,
           json_extract(v.content_json, '$.title') AS untrusted_title,
           q.current_fold_id, r.id AS receipt_id, r.observed_revision, r.assurance,
           a.id AS result_id, a.content_sha256 AS result_sha256, a.manifest_json
    FROM integration_queue_items q JOIN integration_landing_receipts r ON
        r.id=q.landed_receipt_id
    JOIN integration_candidates c ON c.id=q.candidate_id
    JOIN integration_refs f ON f.id=q.integration_ref_id
    JOIN runs u ON u.id=c.producer_run_id
    LEFT JOIN work_item_versions v ON v.id=u.work_item_version_id
    JOIN attempt_results a ON a.id=c.attempt_result_id
    WHERE q.project_id=? AND q.state='landed' ORDER BY q.id"""


def _expected(state: dict[str, Any] | None) -> dict[str, Any] | None:
    if state is None:
        return None
    if state["kind"] == "symlink":
        data = state["target"].encode("utf-8")
        return {
            "mode": "120000",
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    return {
        "mode": "100755" if state["mode"] == 0o755 else "100644",
        "size": state["size"],
        "sha256": state["sha256"],
    }


def _operation(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data.update(json.loads(data.pop("request")))
    data.update(json.loads(data.pop("receipt") or "{}"))
    if data.get("refused"):
        data["state"] = "refused"
    elif data.get("unlinked"):
        data["state"] = "unlinked"
    elif "observed_through" in data:
        data["state"] = "observed"
    return data


def _records(db: sqlite3.Connection, project_id: str) -> Iterator[dict[str, Any]]:
    context = db.execute(
        "SELECT id, version, context_json, content_sha256 "
        "FROM project_context_versions WHERE project_id=? "
        "ORDER BY version DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    charter = json.loads(context["context_json"])
    yield {
        "kind": "charter",
        "id": context["id"],
        "version": context["version"],
        "content_sha256": context["content_sha256"],
        "purpose": charter["purpose"],
        "instructions": charter["instructions"],
        "default_branch": charter["default_branch"],
    }
    for row in db.execute(
        """
        WITH owners AS (
            SELECT 'run' AS owner,id,krab_session_id,krab_claim_id
            FROM runs WHERE project_id=? AND krab_claim_id IS NOT NULL
            UNION ALL
            SELECT 'discovery',id,krab_session_id,krab_claim_id
            FROM discovery_executions WHERE project_id=? AND krab_claim_id IS NOT NULL
        )
        SELECT owners.*,u.claim_json FROM owners
        LEFT JOIN krab_claim_uses u ON u.owner_id=owners.id ORDER BY owners.id
        """,
        (project_id, project_id),
    ):
        claim = json.loads(row["claim_json"]) if row["claim_json"] else {}
        yield {
            "kind": "krab_pin",
            "id": row["id"],
            "owner": row["owner"],
            "claim_id": row["krab_claim_id"],
            "session_id": row["krab_session_id"],
            "claim_kind": claim.get("kind"),
            "claim_version": claim.get("version"),
            "claim_status": claim.get("status"),
            "reference_sha256": claim.get("reference_sha256"),
            "assignee_id": claim.get("assignee_id"),
            "review_round": claim.get("review_round"),
            "state": "verified" if claim else "unresolved",
        }
    for kind, sql in _HISTORY.items():
        for record in db.execute(sql, (project_id,)):
            data = _operation(record) if kind == "krab_operation" else dict(record)
            yield {"kind": kind, **data}
    for record in db.execute(_LANDED, (project_id,)):
        link = dict(record)
        manifest = json.loads(link.pop("manifest_json"))
        for change in manifest["changes"]:
            yield {
                "kind": "landed_path",
                **link,
                "path": change["path"],
                "expected": _expected(change["after"]),
            }


def _review_records(
    rows: Iterator[dict[str, Any]],
) -> Iterator[dict[str, Any]]:
    """Bind routine history without expelling open obligations from the review."""
    digest = hashlib.sha256()
    counts: dict[str, int] = {}
    recent = 0
    for row in rows:
        if row["kind"] != "krab_operation" or row["state"] not in (
            "received",
            "observed",
            "refused",
        ):
            yield row
            continue
        if recent < _RECENT_KRAB_OUTCOMES:
            recent += 1
            yield row
            continue
        digest.update(canonical_json(row).encode("utf-8") + b"\n")
        key = row["operation"] + "." + row["state"]
        counts[key] = counts.get(key, 0) + 1
    if counts:
        yield {
            "kind": "krab_history",
            "id": "settled",
            "state": "settled",
            "count": sum(counts.values()),
            "counts": counts,
            "sha256": digest.hexdigest(),
        }


def work_records(db: sqlite3.Connection, project_id: str) -> list[dict[str, Any]]:
    """Take the whole inventory in the caller's authorized read snapshot."""
    records = []
    remaining = MAX_BYTES
    inventory = latest_inventory(db, project_id)
    rows = _records(db, project_id)
    if inventory:
        # Use the same SQLite snapshot for both streams. A transition may
        # be much older than the individual receipts retained in the review.
        changes = db.execute(
            _KRAB_OPERATIONS + " AND o.operation IN ('submit', 'review')",
            (project_id,),
        )
        rows = reconcile_records(
            rows,
            json.loads(inventory["inventory_json"]),
            (_operation(r) for r in changes),
        )
    for record in _review_records(rows):
        remaining -= len(canonical_json(record).encode("utf-8"))
        if len(records) >= MAX_RECORDS:
            raise ConflictError(f"work inventory exceeds {MAX_RECORDS} records")
        if remaining < 0:
            raise ConflictError(f"work inventory exceeds {MAX_BYTES} bytes")
        records.append(record)
    # Keep exact transport coordinates private. A reviewer can still
    # compare related records without receiving a usable session/item ID.
    for row in records:
        if row["kind"] not in (
            "krab_operation",
            "krab_pin",
            "krab_reply_hold",
            "interaction",
        ):
            continue
        for key, value in tuple(row.items()):
            if isinstance(value, str) and value.startswith(("itm_", "ses_")):
                if key == "id":
                    row[key] = content_sha256(value)
                else:
                    row[key + "_sha256"] = content_sha256(row.pop(key))
    return records
