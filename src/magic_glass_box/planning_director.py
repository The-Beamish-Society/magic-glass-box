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
            run = self._run_for_sequence(selection, 1)
            if run is None:
                return self._advance_unbound_artifact(
                    selection, 1, author_run_id=selection["readiness"]["author_run_id"]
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
            plan_sequence = selection["current_plan"]["sequence"]
            run = self._run_for_sequence(selection, plan_sequence)
            if run is None:
                return self._advance_unbound_artifact(
                    selection,
                    plan_sequence,
                    author_run_id=selection["current_plan"]["author_run_id"],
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
            # Changes can be requested only once the plan's bound authoring run
            # has succeeded, so a bound previous run needs no further check.
            if self._run_for_sequence(selection, plan_sequence - 1) is None:
                return self._fail_unbound(selection, plan_sequence - 1)
            self._admit_planner_step(selection, plan_sequence)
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
            self._admit_planner_step(selection, plan_sequence)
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
            return self._fail_unbound(selection, plan_sequence)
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

    def _advance_unbound_artifact(
        self, selection: dict[str, Any], plan_sequence: int, *, author_run_id: str
    ) -> bool:
        """Leave a finished schema-57 refinement or plan with the person it awaits.

        Schema 57 recorded these from ordinary planner-profile runs. Once that
        run has succeeded the refinement is its selector's and the plan its
        disposition owner's, as the kernel and the responsibility projection
        already hold, and the director owes nothing. While the run is live the
        selection fails: the director does not wait on a run that was never
        bound to it.
        """

        if self.database.get_run(author_run_id)["state"] == "succeeded":
            return True
        return self._fail_unbound(selection, plan_sequence)

    def _fail_unbound(self, selection: dict[str, Any], plan_sequence: int) -> bool:
        """Fail a selection whose required artifact has no bound planner run.

        Schema 57 recorded readiness and plans from ordinary planner-profile
        runs. Such a selection cannot continue under the bound prescription, so
        it ends with a reason its selector can act on.
        """

        self.database.fail_work_planning_selection(
            selection["id"],
            expected_selection_version=selection["version"],
            reason=(
                "work-planning selection has no bound planner run for "
                f"plan sequence {plan_sequence}; it was admitted before "
                "pinned planner execution and is recovered only by a "
                "materially new selection"
            ),
        )
        return True

    def _admit_planner_step(
        self, selection: dict[str, Any], plan_sequence: int
    ) -> None:
        """Open a required correction ruling or admit the bound planner run.

        A refused admission is a durable outcome, not a supervisor fault: the
        selector must learn why planning cannot start. A lost race or a storage
        fault is neither, and propagates so the supervisor can retry or discard
        the stale action.
        """

        try:
            if (
                plan_sequence > 1
                and self.database.open_work_planning_ruling_if_required(
                    selection["id"], expected_selection_version=selection["version"]
                )
            ):
                return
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
