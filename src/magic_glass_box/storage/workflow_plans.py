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
    require_workflow_plan(connection, execution_id, producer_round=0)
    binding = workflow_plan_binding(connection, execution_id)
    assert binding is not None
    return binding


def require_workflow_plan(
    connection: sqlite3.Connection,
    execution_id: str,
    *,
    producer_round: int | None = None,
) -> None:
    """Recheck the original approval in the transaction granting new authority.

    A producer must still be in its build round. Review, landing and closeout
    use the same approval without inheriting that producer-only condition.
    """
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
    if producer_round is not None:
        if selection["stage"] != "build":
            raise ConflictError("workflow is no longer building")
        if selection["correction_round"] != producer_round:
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


def workflow_plan_blocker(
    connection: sqlite3.Connection, execution_id: str, state: str
) -> str | None:
    """Expose the reason new work is blocked without invalidating historical reads."""
    if state != "active":
        return None
    try:
        require_workflow_plan(connection, execution_id)
    except ConflictError as exc:
        return str(exc)
    return None


def require_bound_run_plan(
    connection: sqlite3.Connection, binding: sqlite3.Row
) -> None:
    """Only producers are restricted to the current build round."""
    require_workflow_plan(
        connection,
        binding["execution_id"],
        producer_round=binding["correction_round"]
        if binding["role"] == "producer"
        else None,
    )


def require_planner_launch(
    connection: sqlite3.Connection, run_id: str, source_revision: str | None
) -> None:
    """Revalidate a queued planner when claimed and again at actual launch."""
    selection = connection.execute(
        "SELECT s.* FROM work_planning_run_bindings b "
        "JOIN work_planning_selections s ON s.id=b.selection_id WHERE b.run_id=?",
        (run_id,),
    ).fetchone()
    if selection is not None:
        if (
            source_revision is not None
            and source_revision != selection["source_revision"]
        ):
            raise ConflictError("planner source revision changed")
        WorkPlanningStorage._require_current_planning_pins(connection, selection)


def require_workflow_run_plan(
    connection: sqlite3.Connection, run_id: str, source_revision: str | None
) -> None:
    """Check a worker start or a new candidate against its run's original pin."""
    binding = connection.execute(
        "SELECT binding.execution_id, binding.correction_round, binding.role, "
        "run.source_revision FROM runs run "
        "JOIN workflow_run_bindings binding ON binding.run_id = run.id "
        "WHERE run.id = ?",
        (run_id,),
    ).fetchone()
    if binding is None:
        require_planner_launch(connection, run_id, source_revision)
        # Standalone runs have no workflow-run row. A legacy workflow still
        # has that row, so its missing plan is rejected by the check below.
        return
    # Corrections and reviewers use the candidate pinned at run creation.
    if source_revision is not None and binding["source_revision"] != source_revision:
        raise ConflictError(f"workflow {binding['role']} source revision changed")
    require_bound_run_plan(connection, binding)


def require_candidate_plan(connection: sqlite3.Connection, candidate_id: str) -> None:
    """Follow the producing run, even before the queue is bound to its workflow."""
    binding = connection.execute(
        "SELECT b.execution_id FROM integration_candidates c "
        "JOIN workflow_run_bindings b ON b.run_id = c.producer_run_id "
        "WHERE c.id = ?",
        (candidate_id,),
    ).fetchone()
    # A standalone producer has no workflow authority to validate. For a
    # workflow producer this check applies even before a landing is bound.
    if binding is not None:
        require_workflow_plan(connection, binding["execution_id"])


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
