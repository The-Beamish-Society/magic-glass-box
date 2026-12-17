"""Bind implementation to one human disposition, never to a mutable latest plan."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .errors import ConflictError
from .work_planning import WorkPlanningStorage


def bind_approved_plan(
    connection: sqlite3.Connection, execution_id: str
) -> dict[str, Any]:
    """Resolve authority once, in the transaction that inserts the execution."""
    row = connection.execute(
        "SELECT s.version, d.id AS disposition_id "
        "FROM workflow_executions e "
        "JOIN work_planning_selections s ON s.work_thread_id = e.work_thread_id "
        "AND s.project_id = e.project_id AND s.work_item_id = e.work_item_id "
        "AND s.thread_generation = e.work_thread_generation "
        "AND s.work_item_version_id = e.work_item_version_id "
        "AND s.configuration_version_id = e.configuration_version_id "
        "AND s.context_version_id = e.context_version_id "
        "AND s.source_revision = e.source_revision "
        "JOIN work_plans p ON p.selection_id = s.id "
        # Schema 57 could record a disposition before either author finished.
        "JOIN work_readiness_assessments a ON a.id = p.readiness_assessment_id "
        "JOIN runs readiness_author ON readiness_author.id = a.author_run_id "
        "JOIN runs plan_author ON plan_author.id = p.author_run_id "
        "JOIN work_plan_dispositions d ON d.plan_id = p.id "
        "JOIN work_planning_events selected ON selected.selection_id = s.id "
        "AND selected.kind = 'work_planning.selected' "
        "WHERE e.id = ? AND s.state = 'approved' AND d.decision = 'approved' "
        "AND readiness_author.state = 'succeeded' AND plan_author.state = 'succeeded' "
        "ORDER BY selected.id DESC, p.sequence DESC LIMIT 1",
        (execution_id,),
    ).fetchone()
    if row is None:
        raise ConflictError("implementation requires a current approved work plan")
    connection.execute(
        "INSERT INTO workflow_plan_bindings "
        "(workflow_execution_id, disposition_id, selection_version) VALUES (?, ?, ?)",
        (execution_id, row["disposition_id"], row["version"]),
    )
    require_producer_plan(connection, execution_id, 0)
    return workflow_plan_binding(connection, execution_id)


def require_producer_plan(
    connection: sqlite3.Connection, execution_id: str, correction_round: int
) -> None:
    """Recheck the original selection under the producer writer's lock."""
    selection = connection.execute(
        "SELECT s.*, e.state AS execution_state, e.stage, e.correction_round "
        "FROM workflow_plan_bindings b "
        "JOIN workflow_executions e ON e.id = b.workflow_execution_id "
        "JOIN work_plan_dispositions d ON d.id = b.disposition_id "
        "JOIN work_planning_selections s ON s.id = d.selection_id "
        "JOIN projects project ON project.id = s.project_id "
        "WHERE b.workflow_execution_id = ? AND project.active = 1 "
        "AND s.version = b.selection_version AND s.state = 'approved'",
        (execution_id,),
    ).fetchone()
    if selection is None:
        raise ConflictError("implementation requires a current approved work plan")
    if selection["execution_state"] != "active":
        raise ConflictError("workflow execution is not active")
    if selection["stage"] != "build":
        raise ConflictError("workflow is no longer building")
    if selection["correction_round"] != correction_round:
        raise ConflictError("workflow correction round changed")
    WorkPlanningStorage._require_current_planning_pins(connection, selection)
    unavailable = connection.execute(
        "SELECT 1 FROM workflow_configuration_role_bindings b "
        "JOIN agent_profile_versions v ON v.id = b.profile_version_id "
        "JOIN agent_profiles p ON p.id = v.profile_id "
        "WHERE b.configuration_version_id = ? AND p.active = 0 LIMIT 1",
        (selection["configuration_version_id"],),
    ).fetchone()
    if unavailable:
        raise ConflictError("workflow role profile is inactive")


def require_producer_launch(
    connection: sqlite3.Connection, run_id: str, source_revision: str | None
) -> None:
    """Check both manual transitions and attempt-controlled worker starts."""
    producer = connection.execute(
        "SELECT binding.execution_id, binding.correction_round, run.source_revision "
        "FROM runs run "
        "JOIN workflow_run_bindings binding ON binding.run_id = run.id "
        "WHERE run.id = ? AND binding.role = 'producer'",
        (run_id,),
    ).fetchone()
    if producer is None:
        return
    # A correction may have a different base from the initial producer.
    # Run creation already pinned the exact candidate from changes requested.
    if source_revision is not None and producer["source_revision"] != source_revision:
        raise ConflictError("workflow producer source revision changed")
    require_producer_plan(
        connection, producer["execution_id"], producer["correction_round"]
    )


# A single projection serves workflow reads and the candidate, policy and
# evidence lists. Follow immutable foreign keys, even after a later replan.
_PLAN_IDENTITY = """
SELECT json_object(
    'selection_id', s.id, 'selection_version', b.selection_version,
    'selection_sha256', s.content_sha256, 'environment_sha256', s.environment_sha256,
    'readiness_assessment_id', p.readiness_assessment_id,
    'plan_id', p.id, 'plan_sequence', p.sequence, 'plan_sha256', p.content_sha256,
    'disposition_id', d.id, 'disposition_sha256', d.content_sha256
) AS plan_binding_json
FROM workflow_plan_bindings b
JOIN work_plan_dispositions d ON d.id = b.disposition_id
JOIN work_plans p ON p.id = d.plan_id
JOIN work_planning_selections s ON s.id = p.selection_id
"""


def workflow_plan_binding(
    connection: sqlite3.Connection, execution_id: str
) -> dict[str, Any] | None:
    row = connection.execute(
        _PLAN_IDENTITY + " WHERE b.workflow_execution_id = ?", (execution_id,)
    ).fetchone()
    return None if row is None else json.loads(row["plan_binding_json"])


def candidate_plan_column(candidate_id_column: str) -> str:
    """Correlate a storage-owned candidate column within the same snapshot."""
    return (
        ", ("
        + _PLAN_IDENTITY
        + " JOIN workflow_run_bindings wr ON wr.execution_id = b.workflow_execution_id "
        " JOIN integration_candidates input_candidate "
        " ON input_candidate.producer_run_id = wr.run_id "
        f" WHERE input_candidate.id = {candidate_id_column}) AS plan_binding_json"
    )


def candidate_plan_fields(row: sqlite3.Row) -> dict[str, Any]:
    # Standalone and historical candidates have no planning authority.
    value = row["plan_binding_json"]
    return {} if value is None else {"plan_binding": json.loads(value)}
