from __future__ import annotations

from typing import Any

from .db import ConcurrentUpdateError, ConflictError, NotFoundError
from .domain import SupervisionPolicy, ValidationError
from .service import ControlPlane

PLANNING_RUN_SUPERVISION = SupervisionPolicy.from_mapping(
    {
        "schema_version": 1,
        "auto_execute": True,
        "retry_backoff_seconds": [5, 30, 300],
        "interaction_escalation_seconds": [1800, 7200],
        "attempt_idle_escalation_seconds": [1800, 7200],
        "attempt_lease_expired_escalation_seconds": [0, 900],
        "other_attention_escalation_seconds": [1800, 7200],
    }
)

_ACTIVE_RUN_STATES = {
    "queued",
    "preparing",
    "running",
    "waiting_for_input",
    "paused",
}

_TERMINAL_SELECTION_STATES = {
    "ruling_required",
    "replan_required",
    "approved",
    "failed",
    "cancelled",
}


class PlanningDirector:
    """Advance one pinned, read-only planning prescription from durable state."""

    def __init__(self, control: ControlPlane) -> None:
        self.database = control.database

    def advance(self, selection_id: str, *, expected_version: int) -> bool:
        selection = self.database.get_work_planning_selection(selection_id)
        if selection["version"] != expected_version:
            return True
        state = selection["state"]
        if state in _TERMINAL_SELECTION_STATES:
            return True
        if state == "selected":
            return self._advance_awaiting_artifact(
                selection,
                plan_sequence=1,
                missing="work-readiness assessment",
            )
        if state == "needs_refinement":
            readiness = selection["readiness"]
            if readiness is None:
                raise RuntimeError(
                    "stored needs-refinement selection lost its assessment"
                )
            run = self._run_for_sequence(selection, 1)
            if run is None or run["run_id"] != readiness["author_run_id"]:
                raise RuntimeError(
                    "stored work-readiness assessment lost its authoring run"
                )
            if run["state"] in _ACTIVE_RUN_STATES:
                return False
            if run["state"] == "succeeded":
                return True
            self.database.fail_work_planning_selection(
                selection["id"],
                expected_selection_version=selection["version"],
                reason=(
                    f"planner run {run['run_id']} ended in state "
                    f"{run['state']} after submitting its work-readiness assessment"
                ),
                run_id=run["run_id"],
            )
            return True
        if state == "ready":
            return self._advance_existing_run(
                selection,
                plan_sequence=1,
                missing="work plan",
            )
        if state == "planned":
            current_plan = selection["current_plan"]
            if current_plan is None:
                raise RuntimeError("stored planned selection lost its work plan")
            run = self._run_for_sequence(selection, current_plan["sequence"])
            if run is None or run["run_id"] != current_plan["author_run_id"]:
                raise RuntimeError("stored work plan lost its authoring run")
            if run["state"] in _ACTIVE_RUN_STATES:
                return False
            if run["state"] == "succeeded":
                return True
            self.database.fail_work_planning_selection(
                selection["id"],
                expected_selection_version=selection["version"],
                reason=(
                    f"planner run {run['run_id']} ended in state "
                    f"{run['state']} after submitting its plan"
                ),
                run_id=run["run_id"],
            )
            return True
        if state == "changes_requested":
            plan_sequence = len(selection["plans"]) + 1
            matching = self._run_for_sequence(selection, plan_sequence)
            if matching is not None:
                return self._advance_existing_run(
                    selection,
                    plan_sequence=plan_sequence,
                    missing="corrected work plan",
                )
            previous = self._run_for_sequence(selection, plan_sequence - 1)
            if previous is None:
                raise RuntimeError(
                    "stored changes-requested plan lost its authoring run"
                )
            if previous["state"] in _ACTIVE_RUN_STATES:
                return False
            if previous["state"] != "succeeded":
                self.database.fail_work_planning_selection(
                    selection["id"],
                    expected_selection_version=selection["version"],
                    reason=(
                        f"planner run {previous['run_id']} ended in state "
                        f"{previous['state']} after submitting its plan"
                    ),
                    run_id=previous["run_id"],
                )
                return True
            if self.database.open_work_planning_ruling_if_required(
                selection["id"], expected_selection_version=selection["version"]
            ):
                return True
            self._create_planner_run(selection, plan_sequence)
            return True
        raise RuntimeError("stored work-planning selection state is invalid")

    def _advance_awaiting_artifact(
        self,
        selection: dict[str, Any],
        *,
        plan_sequence: int,
        missing: str,
    ) -> bool:
        run = self._run_for_sequence(selection, plan_sequence)
        if run is None:
            self._create_planner_run(selection, plan_sequence)
            return True
        return self._advance_existing_run(
            selection,
            plan_sequence=plan_sequence,
            missing=missing,
        )

    def _advance_existing_run(
        self,
        selection: dict[str, Any],
        *,
        plan_sequence: int,
        missing: str,
    ) -> bool:
        run = self._run_for_sequence(selection, plan_sequence)
        if run is None:
            raise RuntimeError("stored planning selection lost its planner run")
        if run["state"] in _ACTIVE_RUN_STATES:
            return False
        reason = (
            f"planner run {run['run_id']} succeeded without a {missing}"
            if run["state"] == "succeeded"
            else f"planner run {run['run_id']} ended in state {run['state']}"
        )
        self.database.fail_work_planning_selection(
            selection["id"],
            expected_selection_version=selection["version"],
            reason=reason,
            run_id=run["run_id"],
        )
        return True

    def _create_planner_run(
        self, selection: dict[str, Any], plan_sequence: int
    ) -> None:
        """Admit the bound planner run, or fail the selection with the refusal.

        A refused admission is a durable outcome, not a supervisor fault: the
        selector must learn why planning cannot start. A lost race or a storage
        fault is neither, and propagates so the supervisor can retry or discard
        the stale action.
        """

        try:
            requester = self.database.get_user(selection["selected_by"])
            self.database.create_run(
                project_key=selection["project_key"],
                profile_name=selection["planner_profile_name"],
                work_item_id=selection["work_item_id"],
                requested_by=requester["id"],
                source_revision=selection["source_revision"],
                supervision_policy=PLANNING_RUN_SUPERVISION,
                planning_selection_id=selection["id"],
                planning_selection_version=selection["version"],
                planning_plan_sequence=plan_sequence,
            )
        except ConcurrentUpdateError:
            raise
        except (ConflictError, NotFoundError, ValidationError) as refusal:
            self.database.fail_work_planning_selection(
                selection["id"],
                expected_selection_version=selection["version"],
                reason=f"planner run could not be admitted: {refusal}",
            )

    @staticmethod
    def _run_for_sequence(
        selection: dict[str, Any], plan_sequence: int
    ) -> dict[str, Any] | None:
        for run in selection["runs"]:
            if run["plan_sequence"] == plan_sequence:
                return run
        return None
