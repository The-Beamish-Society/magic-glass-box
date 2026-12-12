from __future__ import annotations

import unittest
from contextlib import closing

from magic_glass_box.db import ConflictError
from magic_glass_box.work_planning import WorkPlan, WorkReadinessAssessment
from magic_glass_box.workflows import WorkflowConfigurationSpec
from tests.planning_execution_helpers import (
    PlanningExecutionFixture,
    plan_value,
    readiness_value,
)


class PlannerAuthorBindingTests(PlanningExecutionFixture):
    """The storage kernel accepts authored records only from the bound run."""

    def unbound_planner_attempt(self) -> tuple[str, dict[str, object]]:
        run = self.database.create_run(
            project_key="planning-execution",
            profile_name="Planner",
            work_item_id=self.work_item["id"],
            requested_by=self.operator["id"],
            source_revision=self.SOURCE_REVISION,
        )
        preparing = self.database.begin_run_attempt(
            run["id"],
            runtime_adapter="command",
            owner_id="unbound-planner",
            expected_run_version=run["version"],
        )
        attempt = self.database.start_run_attempt(
            preparing["id"],
            owner_id="unbound-planner",
            expected_attempt_version=preparing["version"],
            expected_run_version=preparing["run_version"],
            source_revision=self.SOURCE_REVISION,
            container_id="unbound-planner-container",
            container_name="unbound-planner",
            image_id="planner@sha256:abc",
        )
        return run["id"], attempt

    def record_readiness(
        self, selection: dict[str, object], run_id: str, attempt: dict[str, object]
    ) -> dict[str, object]:
        return self.database.record_work_readiness(
            selection["id"],
            assessment=WorkReadinessAssessment.from_mapping(readiness_value()),
            author_run_id=run_id,
            author_attempt_id=attempt["id"],
            expected_selection_version=selection["version"],
        )

    def record_plan(
        self,
        selection: dict[str, object],
        run_id: str,
        attempt: dict[str, object],
        *,
        revision: int = 1,
    ) -> dict[str, object]:
        return self.database.record_work_plan(
            selection["id"],
            plan=WorkPlan.from_mapping(plan_value(revision=revision)),
            author_run_id=run_id,
            author_attempt_id=attempt["id"],
            expected_selection_version=selection["version"],
        )

    def test_bound_run_authors_readiness_and_plan_through_the_kernel(self) -> None:
        selected = self.select()
        _director, run_id, attempt = self.start_planner_attempt(selected)

        self.record_readiness(self.current(selected), run_id, attempt)
        self.record_plan(self.current(selected), run_id, attempt)

        planned = self.current(selected)
        self.assertEqual((planned["state"], planned["version"]), ("planned", 4))
        self.assertEqual(planned["readiness"]["author_run_id"], run_id)
        self.assertEqual(planned["current_plan"]["author_run_id"], run_id)

    def test_kernel_refuses_readiness_from_a_run_that_was_never_bound(self) -> None:
        selected = self.select()
        run_id, attempt = self.unbound_planner_attempt()

        with self.assertRaisesRegex(
            ConflictError,
            "planning author run is not bound to this selection and plan sequence",
        ):
            self.record_readiness(selected, run_id, attempt)

        self.assertEqual(self.current(selected), selected)

    def test_kernel_refuses_a_plan_from_a_run_that_was_never_bound(self) -> None:
        selected = self.select()
        _director, bound_run_id, bound_attempt = self.start_planner_attempt(selected)
        self.record_readiness(self.current(selected), bound_run_id, bound_attempt)
        ready = self.current(selected)
        run_id, attempt = self.unbound_planner_attempt()

        with self.assertRaisesRegex(
            ConflictError,
            "planning author run is not bound to this selection and plan sequence",
        ):
            self.record_plan(ready, run_id, attempt)

        self.assertEqual(self.current(selected), ready)
        self.assertEqual(ready["plans"], [])

    def test_kernel_refuses_an_author_bound_to_another_selection(self) -> None:
        self.database.create_workflow_configuration(
            project_key="planning-execution",
            name="alternate",
            spec=WorkflowConfigurationSpec.from_mapping(
                {
                    "schema_version": 1,
                    "review_separation": "different_profile_and_identity",
                    "maintainer_approval": True,
                    "validations": [],
                    "max_correction_rounds": 2,
                    "landing_mode": "manual",
                }
            ),
            producer_profile_name="Producer",
            reviewer_profile_name="Reviewer",
            created_by=self.operator["id"],
        )
        first = self.select()
        _director, first_run_id, first_attempt = self.start_planner_attempt(first)
        second = self.select(
            configuration_name="alternate",
            idempotency_key="select-alternate-configuration",
        )
        self.assertNotEqual(second["id"], first["id"])

        with self.assertRaisesRegex(
            ConflictError,
            "planning author run is not bound to this selection and plan sequence",
        ):
            self.record_readiness(second, first_run_id, first_attempt)

        self.assertEqual(self.current(second), second)

    def test_kernel_refuses_a_correction_from_the_run_bound_to_the_first_plan(
        self,
    ) -> None:
        selected = self.select()
        _director, run_id, attempt = self.start_planner_attempt(selected)
        self.record_readiness(self.current(selected), run_id, attempt)
        self.record_plan(self.current(selected), run_id, attempt)
        self.finish_attempt(attempt, workspace_name="workspace-first-plan")
        changes = self.request_plan_changes(self.current(selected), round_number=1)
        self.assertEqual(changes["state"], "changes_requested")
        # A finished run can no longer author anything. Revive it directly in
        # storage so that only the plan-sequence binding stands in its way.
        with closing(self.database.connect()) as connection:
            connection.execute(
                "UPDATE runs SET state = 'running' WHERE id = ?", (run_id,)
            )
            connection.execute(
                "UPDATE run_attempts SET state = 'running', finished_at = NULL "
                "WHERE id = ?",
                (attempt["id"],),
            )
            connection.commit()
        revived = self.current(selected)

        with self.assertRaisesRegex(
            ConflictError,
            "planning author run is not bound to this selection and plan sequence",
        ):
            self.record_plan(revived, run_id, attempt, revision=2)

        self.assertEqual(self.current(selected), revived)
        self.assertEqual(len(revived["plans"]), 1)


if __name__ == "__main__":
    unittest.main()
