from __future__ import annotations

import re
import unittest
from contextlib import closing
from itertools import combinations
from unittest import mock

from magic_glass_box.db import ConcurrentUpdateError, ConflictError, NotFoundError
from magic_glass_box.domain import (
    AgentProfileSpec,
    ProjectContext,
    ValidationError,
    WorkItemEnvelope,
    WorkLogEntry,
)
from magic_glass_box.planning_director import PLANNING_RUN_SUPERVISION
from magic_glass_box.work_planning import WorkPlan, WorkReadinessAssessment
from magic_glass_box.workflows import WorkflowConfigurationSpec
from tests.planning_execution_helpers import (
    PlanningExecutionFixture,
    fail_after_statement,
    plan_value,
    readiness_value,
)

NOT_AWAITING = "work-planning selection is not awaiting this planner run"
OWNER_RULING_REQUIRED = "work-planning correction requires an owner ruling"
PROFILE_CONTRACT = "work-planning profile lacks its read-only gateway contract"
PLANNING_CAPABILITIES = (
    "run.describe",
    "planning.readiness.submit",
    "planning.plan.submit",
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


class PlannerRunAdmissionFixture(PlanningExecutionFixture):
    """Bind planner runs the one way storage allows: `create_run` with a binding."""

    def admit(
        self, selection: dict[str, object], **overrides: object
    ) -> dict[str, object]:
        arguments: dict[str, object] = {
            "project_key": selection["project_key"],
            "profile_name": selection["planner_profile_name"],
            "work_item_id": selection["work_item_id"],
            "requested_by": self.operator["id"],
            "source_revision": selection["source_revision"],
            "supervision_policy": PLANNING_RUN_SUPERVISION,
            "planning_selection_id": selection["id"],
            "planning_selection_version": selection["version"],
            "planning_plan_sequence": 1,
        }
        arguments.update(overrides)
        return self.database.create_run(**arguments)

    def stored(self, selection: dict[str, object]) -> dict[str, object]:
        """Everything a refused admission must leave exactly as it was."""

        with closing(self.database.connect()) as connection:
            tables = {
                table: [tuple(row) for row in connection.execute(query)]
                for table, query in (
                    ("runs", "SELECT * FROM runs ORDER BY id"),
                    ("run_events", "SELECT * FROM run_events ORDER BY id"),
                    (
                        "work_planning_run_bindings",
                        "SELECT * FROM work_planning_run_bindings ORDER BY run_id",
                    ),
                    (
                        "work_planning_events",
                        "SELECT * FROM work_planning_events ORDER BY id",
                    ),
                )
            }
        return {"selection": self.current(selection), **tables}

    def assert_refused(
        self,
        selection: dict[str, object],
        error: type[Exception],
        message: str,
        **overrides: object,
    ) -> None:
        before = self.stored(selection)
        with self.assertRaises(error) as refusal:
            self.admit(selection, **overrides)
        self.assertIs(type(refusal.exception), error)
        self.assertEqual(str(refusal.exception), message)
        self.assertEqual(self.stored(selection), before)

    def bindings(self, selection: dict[str, object]) -> list[dict[str, object]]:
        with closing(self.database.connect()) as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM work_planning_run_bindings "
                    "WHERE selection_id = ? ORDER BY plan_sequence",
                    (selection["id"],),
                )
            ]

    def start_attempt(self, run: dict[str, object]) -> dict[str, object]:
        preparing = self.database.begin_run_attempt(
            run["id"],
            runtime_adapter="command",
            owner_id="planning-director",
            expected_run_version=run["version"],
        )
        return self.database.start_run_attempt(
            preparing["id"],
            owner_id="planning-director",
            expected_attempt_version=preparing["version"],
            expected_run_version=preparing["run_version"],
            source_revision=self.SOURCE_REVISION,
            container_id=f"container-{run['id']}",
            container_name=f"planner-{run['id']}",
            image_id="planner@sha256:abc",
        )

    def author_plan(self, selection: dict[str, object]) -> dict[str, object]:
        """Admit the next planner run and let it author its plan to completion."""

        current = self.current(selection)
        plan_sequence = len(current["plans"]) + 1
        run = self.admit(current, planning_plan_sequence=plan_sequence)
        attempt = self.start_attempt(run)
        gateway = self.gateway(run["id"])
        if plan_sequence == 1:
            self.submit_readiness(gateway, key="readiness-authored")
        self.submit_plan(gateway, key="plan-authored", revision=plan_sequence)
        self.finish_attempt(attempt, workspace_name=f"workspace-{run['id']}")
        planned = self.current(selection)
        self.assertEqual(
            (planned["state"], len(planned["plans"])), ("planned", plan_sequence)
        )
        return planned

    def plan_then_request_changes(
        self, selection: dict[str, object]
    ) -> dict[str, object]:
        planned = self.author_plan(selection)
        return self.request_plan_changes(planned, round_number=len(planned["plans"]))

    def open_ruling(self, selection: dict[str, object]) -> dict[str, object]:
        self.assertTrue(
            self.database.open_work_planning_ruling_if_required(
                selection["id"], expected_selection_version=selection["version"]
            )
        )
        return self.current(selection)

    def fail_selection(self, selection: dict[str, object]) -> dict[str, object]:
        return self.database.fail_work_planning_selection(
            selection["id"],
            expected_selection_version=selection["version"],
            reason="Planning cannot continue for this selection.",
        )

    def reach(self, selection: dict[str, object], state: str) -> dict[str, object]:
        """Drive a freshly selected selection to `state` through the real writers."""

        if state == "selected":
            return selection
        if state in {"needs_refinement", "ready"}:
            run = self.admit(selection)
            self.start_attempt(run)
            gateway = self.gateway(run["id"])
            if state == "ready":
                self.submit_readiness(gateway, key="readiness-authored")
            else:
                self.submit_needs_refinement(gateway, key="readiness-authored")
            return self.current(selection)
        if state == "planned":
            return self.author_plan(selection)
        if state == "approved":
            return self.approve(self.author_plan(selection))
        changes = self.plan_then_request_changes(selection)
        if state == "changes_requested":
            return changes
        ruling_required = self.open_ruling(self.plan_then_request_changes(selection))
        if state == "ruling_required":
            return ruling_required
        decision = {"replan_required": "replan", "cancelled": "cancel"}[state]
        return self.resolve_ruling(ruling_required, decision=decision)

    def alternate_configuration(self, *, max_correction_rounds: int) -> None:
        self.database.create_workflow_configuration(
            project_key="planning-execution",
            name="alternate",
            spec=WorkflowConfigurationSpec.from_mapping(
                {
                    "schema_version": 1,
                    "review_separation": "different_profile_and_identity",
                    "maintainer_approval": True,
                    "validations": [],
                    "max_correction_rounds": max_correction_rounds,
                    "landing_mode": "manual",
                }
            ),
            producer_profile_name="Producer",
            reviewer_profile_name="Reviewer",
            created_by=self.operator["id"],
        )


class PlannerRunAdmissionTests(PlannerRunAdmissionFixture):
    """What storage records when it admits a bound planner run."""

    def test_first_planner_run_stores_its_exact_binding(self) -> None:
        selected = self.select()

        run = self.admit(selected)

        self.assertEqual(
            self.bindings(selected),
            [
                {
                    "run_id": run["id"],
                    "selection_id": selected["id"],
                    "plan_sequence": 1,
                    "selection_version": 1,
                    "feedback_plan_id": None,
                    "feedback_disposition_id": None,
                    "created_at": run["created_at"],
                }
            ],
        )

    def test_admission_moves_the_selection_one_version_and_names_the_run(
        self,
    ) -> None:
        selected = self.select()

        run = self.admit(selected)

        bound = self.current(selected)
        self.assertEqual(
            (bound["state"], bound["version"], bound["updated_at"]),
            ("selected", 2, run["created_at"]),
        )
        self.assertEqual(bound["events"][:-1], selected["events"])
        self.assertEqual(
            bound["events"][-1],
            {
                "sequence": 2,
                "kind": "work_planning.planner_run_created",
                "from_state": "selected",
                "to_state": "selected",
                "metadata": {
                    "run_id": run["id"],
                    "plan_sequence": 1,
                    "feedback_plan_id": None,
                    "feedback_disposition_id": None,
                },
                "actor_user": None,
                "actor_run_id": run["id"],
                "actor_attempt_id": None,
                "created_at": run["created_at"],
            },
        )

    def test_planner_run_creation_event_carries_its_planning_provenance(
        self,
    ) -> None:
        selected = self.select()

        run = self.admit(selected)

        self.assertEqual(
            run["events"],
            [
                {
                    "sequence": 1,
                    "kind": "run.created",
                    "from_state": None,
                    "to_state": "queued",
                    "created_at": run["created_at"],
                    "metadata": {
                        "planning_selection_id": selected["id"],
                        "planning_plan_sequence": 1,
                        "supervision_policy_sha256": PLANNING_RUN_SUPERVISION.digest,
                    },
                }
            ],
        )

    def test_planner_run_keeps_the_selection_pins_and_its_supervision_policy(
        self,
    ) -> None:
        selected = self.select()

        run = self.admit(selected)

        self.assertEqual(
            {
                field: run[field]
                for field in (
                    "state",
                    "version",
                    "project_key",
                    "requested_by",
                    "profile_name",
                    "profile_version_id",
                    "context_version_id",
                    "work_item_id",
                    "work_item_version_id",
                    "work_thread_id",
                    "source_revision",
                    "supervision_policy",
                )
            },
            {
                "state": "queued",
                "version": 1,
                "project_key": "planning-execution",
                "requested_by": "operator",
                "profile_name": "Planner",
                "profile_version_id": selected["planner_profile_version_id"],
                "context_version_id": selected["context_version_id"],
                "work_item_id": selected["work_item_id"],
                "work_item_version_id": selected["work_item_version_id"],
                "work_thread_id": selected["work_thread_id"],
                "source_revision": self.SOURCE_REVISION,
                "supervision_policy": PLANNING_RUN_SUPERVISION.to_dict(),
            },
        )

    def test_correction_run_is_bound_to_the_plan_and_disposition_it_answers(
        self,
    ) -> None:
        changes = self.plan_then_request_changes(self.select())
        self.assertEqual(
            (changes["state"], changes["version"]), ("changes_requested", 5)
        )
        plan = changes["current_plan"]
        disposition = changes["current_disposition"]

        run = self.admit(changes, planning_plan_sequence=2)

        self.assertEqual(
            self.bindings(changes)[1],
            {
                "run_id": run["id"],
                "selection_id": changes["id"],
                "plan_sequence": 2,
                "selection_version": 5,
                "feedback_plan_id": plan["id"],
                "feedback_disposition_id": disposition["id"],
                "created_at": run["created_at"],
            },
        )
        bound = self.current(changes)
        self.assertEqual((bound["state"], bound["version"]), ("changes_requested", 6))
        self.assertEqual(bound["events"][:-1], changes["events"])
        self.assertEqual(
            bound["events"][-1],
            {
                "sequence": 6,
                "kind": "work_planning.planner_run_created",
                "from_state": "changes_requested",
                "to_state": "changes_requested",
                "metadata": {
                    "run_id": run["id"],
                    "plan_sequence": 2,
                    "feedback_plan_id": plan["id"],
                    "feedback_disposition_id": disposition["id"],
                },
                "actor_user": None,
                "actor_run_id": run["id"],
                "actor_attempt_id": None,
                "created_at": run["created_at"],
            },
        )
        self.assertEqual(
            run["events"][0]["metadata"],
            {
                "planning_selection_id": changes["id"],
                "planning_plan_sequence": 2,
                "supervision_policy_sha256": PLANNING_RUN_SUPERVISION.digest,
            },
        )

    def test_owner_ruling_admits_exactly_the_sequence_it_authorised(self) -> None:
        selected = self.select()
        self.plan_then_request_changes(selected)
        ruling_required = self.open_ruling(self.plan_then_request_changes(selected))
        continued = self.resolve_ruling(ruling_required, decision="continue")
        self.assertEqual(
            (continued["state"], len(continued["plans"])), ("changes_requested", 2)
        )

        run = self.admit(continued, planning_plan_sequence=3)

        self.assertEqual(
            self.bindings(continued)[2],
            {
                "run_id": run["id"],
                "selection_id": continued["id"],
                "plan_sequence": 3,
                "selection_version": continued["version"],
                "feedback_plan_id": continued["current_plan"]["id"],
                "feedback_disposition_id": continued["current_disposition"]["id"],
                "created_at": run["created_at"],
            },
        )
        self.assertEqual(self.current(continued)["version"], continued["version"] + 1)

    def test_tenth_plan_sequence_is_admitted_at_the_widest_ceiling(self) -> None:
        # Eight correction rounds are the most a configuration may pin, and one
        # owner ruling adds one more: plan sequence ten is the last one that
        # can ever be authorised.
        self.alternate_configuration(max_correction_rounds=8)
        selected = self.select(
            configuration_name="alternate", idempotency_key="select-widest-ceiling"
        )
        for _plan in range(9):
            at_ceiling = self.plan_then_request_changes(selected)
        continued = self.resolve_ruling(
            self.open_ruling(at_ceiling), decision="continue"
        )

        run = self.admit(continued, planning_plan_sequence=10)

        tenth = self.bindings(continued)[9]
        self.assertEqual((tenth["run_id"], tenth["plan_sequence"]), (run["id"], 10))


class PlannerRunBindingArgumentTests(PlannerRunAdmissionFixture):
    """Planning bindings that are refused from their arguments alone."""

    def test_partial_planning_binding_is_refused(self) -> None:
        selected = self.select()
        binding = (
            "planning_selection_id",
            "planning_selection_version",
            "planning_plan_sequence",
        )
        for size in (1, 2):
            for missing in combinations(binding, size):
                with self.subTest(missing=missing):
                    self.assert_refused(
                        selected,
                        ValidationError,
                        "work-planning run binding is incomplete",
                        **dict.fromkeys(missing),
                    )

    def test_planning_binding_cannot_join_another_directed_execution(self) -> None:
        selected = self.select()
        # The refusal is decided from the arguments, before any execution is
        # looked up, so these executions do not need to exist.
        for label, other in (
            (
                "workflow",
                {
                    "workflow_execution_id": "wfx_" + "1" * 32,
                    "workflow_round": 0,
                    "workflow_role": "producer",
                },
            ),
            (
                "discovery",
                {
                    "discovery_execution_id": "dsx_" + "2" * 32,
                    "discovery_role": "investigator",
                },
            ),
            (
                "advisory",
                {
                    "advisory_execution_id": "avx_" + "3" * 32,
                    "advisory_stage": "blind_review",
                    "advisory_role": "reviewer_one",
                },
            ),
        ):
            with self.subTest(other=label):
                self.assert_refused(
                    selected,
                    ValidationError,
                    "a run cannot bind work planning and another directed execution",
                    **other,
                )

    def test_planning_binding_cannot_join_an_integration_gate_policy(self) -> None:
        selected = self.select()
        for label, policy in (
            ("independent review", {"gate_policy_id": "igp_" + "4" * 32}),
            (
                "changes requested by a reviewer",
                {
                    "change_policy_id": "igp_" + "4" * 32,
                    "change_review_evidence_id": "ige_" + "5" * 32,
                    "change_review_entry_id": "wle_" + "6" * 32,
                },
            ),
            (
                "changes requested by a maintainer",
                {
                    "change_policy_id": "igp_" + "4" * 32,
                    "change_maintainer_review_id": "imr_" + "7" * 32,
                },
            ),
        ):
            with self.subTest(policy=label):
                self.assert_refused(
                    selected,
                    ValidationError,
                    "a work-planning run cannot bind an integration gate policy",
                    **policy,
                )

    def test_planning_binding_cannot_receive_krab_routing(self) -> None:
        selected = self.select()
        session = "ses_" + "8" * 32
        claim = "clm_" + "9" * 32
        for label, routing in (
            ("session", {"krab_session_id": session}),
            ("claim", {"krab_claim_id": claim}),
            ("session and claim", {"krab_session_id": session, "krab_claim_id": claim}),
        ):
            with self.subTest(routing=label):
                self.assert_refused(
                    selected,
                    ValidationError,
                    "a work-planning run cannot receive Krab routing",
                    **routing,
                )

    def test_selection_version_must_be_a_positive_integer(self) -> None:
        selected = self.select()
        self.assertEqual(selected["version"], 1)
        for version in (True, False, 0, -1, 1.0, "1"):
            with self.subTest(version=version):
                self.assert_refused(
                    selected,
                    ValidationError,
                    "planning_selection_version must be a positive integer",
                    planning_selection_version=version,
                )

    def test_plan_sequence_must_be_an_integer_from_one_to_ten(self) -> None:
        selected = self.select()
        for plan_sequence in (True, False, 0, -1, 11, 1.0, "1"):
            with self.subTest(plan_sequence=plan_sequence):
                self.assert_refused(
                    selected,
                    ValidationError,
                    "planning_plan_sequence must be between 1 and 10",
                    planning_plan_sequence=plan_sequence,
                )


class PlannerRunSelectionStateTests(PlannerRunAdmissionFixture):
    """Admission follows the selection's version, state, sequence and ceiling."""

    def test_unknown_selection_is_refused(self) -> None:
        selected = self.select()
        unknown = "wps_" + "0" * 32

        self.assert_refused(
            selected,
            NotFoundError,
            f"work-planning selection not found: {unknown}",
            planning_selection_id=unknown,
        )

    def test_selection_version_that_is_not_current_is_refused(self) -> None:
        changes = self.plan_then_request_changes(self.select())
        self.assertEqual(changes["version"], 5)
        for label, version in (("superseded", 4), ("not yet reached", 6)):
            with self.subTest(version=label):
                self.assert_refused(
                    changes,
                    ConcurrentUpdateError,
                    "work-planning selection version changed",
                    planning_selection_version=version,
                    planning_plan_sequence=2,
                )

    def test_first_run_is_refused_unless_the_selection_is_selected(self) -> None:
        for index, state in enumerate(
            (
                "needs_refinement",
                "ready",
                "planned",
                "changes_requested",
                "ruling_required",
                "replan_required",
                "approved",
                "cancelled",
                "failed",
            )
        ):
            with self.subTest(state=state):
                selection = self.select_other_work_item(f"FIRST-RUN-{index}")
                selection = (
                    self.fail_selection(selection)
                    if state == "failed"
                    else self.reach(selection, state)
                )
                self.assertEqual(selection["state"], state)

                self.assert_refused(selection, ConflictError, NOT_AWAITING)

    def test_correction_is_refused_unless_changes_were_requested(self) -> None:
        for index, state in enumerate(
            (
                "selected",
                "needs_refinement",
                "ready",
                "planned",
                "approved",
                "ruling_required",
                "replan_required",
                "cancelled",
                "failed",
            )
        ):
            with self.subTest(state=state):
                selection = self.select_other_work_item(f"CORRECTION-{index}")
                selection = (
                    self.fail_selection(self.reach(selection, "changes_requested"))
                    if state == "failed"
                    else self.reach(selection, state)
                )
                self.assertEqual(selection["state"], state)

                self.assert_refused(
                    selection,
                    ConflictError,
                    NOT_AWAITING,
                    planning_plan_sequence=max(2, len(selection["plans"]) + 1),
                )

    def test_plan_sequence_that_is_not_the_next_one_is_refused(self) -> None:
        # Three plans fit under this ceiling, so only the sequence check can
        # refuse a correction that skips ahead or repeats an earlier one.
        self.alternate_configuration(max_correction_rounds=2)
        selected = self.select(
            configuration_name="alternate", idempotency_key="select-plan-sequence"
        )
        one_plan = self.plan_then_request_changes(selected)

        with self.subTest(requested="skips the next sequence"):
            self.assert_refused(
                one_plan,
                ConflictError,
                "work-planning plan sequence changed",
                planning_plan_sequence=3,
            )

        two_plans = self.plan_then_request_changes(selected)
        with self.subTest(requested="repeats an earlier sequence"):
            self.assert_refused(
                two_plans,
                ConflictError,
                "work-planning plan sequence changed",
                planning_plan_sequence=2,
            )

    def test_second_run_for_a_bound_plan_sequence_is_refused(self) -> None:
        selected = self.select()
        self.admit(selected)
        bound = self.current(selected)
        self.assertEqual((bound["state"], len(bound["runs"])), ("selected", 1))

        self.assert_refused(bound, ConflictError, "run could not be created")

    def test_correction_past_the_ceiling_is_refused_without_an_owner_ruling(
        self,
    ) -> None:
        selected = self.select()
        self.plan_then_request_changes(selected)
        at_ceiling = self.plan_then_request_changes(selected)
        self.assertEqual(
            (at_ceiling["state"], len(at_ceiling["plans"]), at_ceiling["rulings"]),
            ("changes_requested", 2, []),
        )

        self.assert_refused(
            at_ceiling,
            ConflictError,
            OWNER_RULING_REQUIRED,
            planning_plan_sequence=3,
        )

    def test_correction_after_the_used_extension_is_refused_again(self) -> None:
        selected = self.select()
        self.plan_then_request_changes(selected)
        ruling_required = self.open_ruling(self.plan_then_request_changes(selected))
        self.resolve_ruling(ruling_required, decision="continue")
        extension_used = self.plan_then_request_changes(selected)
        self.assertEqual(
            (extension_used["state"], len(extension_used["plans"])),
            ("changes_requested", 3),
        )
        self.assertEqual(
            [run["plan_sequence"] for run in extension_used["runs"]], [1, 2, 3]
        )

        self.assert_refused(
            extension_used,
            ConflictError,
            OWNER_RULING_REQUIRED,
            planning_plan_sequence=4,
        )


class PlannerRunPinTests(PlannerRunAdmissionFixture):
    """A planner run must match every pin its selection recorded."""

    def test_changed_project_context_is_refused(self) -> None:
        selected = self.select()
        self.change_project_context()

        self.assert_refused(selected, ConflictError, "project context changed")

    def test_changed_work_item_version_is_refused(self) -> None:
        selected = self.select()
        self.database.import_work_item(
            project_key="planning-execution",
            envelope=WorkItemEnvelope.from_mapping(
                {
                    "schema_version": 1,
                    "source": "manual",
                    "external_id": "PLAN-EXEC-1",
                    "source_updated_at": "2026-12-12T12:00:00Z",
                    "title": "Execute a pinned planner",
                    "brief": "Produce a bounded plan after the brief changed.",
                    "acceptance_criteria": ["The planner is read-only."],
                }
            ),
            imported_by=self.operator["id"],
        )

        self.assert_refused(selected, ConflictError, "work item version changed")

    def complete_work_thread(self, selected: dict[str, object]) -> None:
        """Seal the selection's work thread the way its owner does.

        A thread is sealed only after a run has recorded its outcome, so an
        ordinary run on the work item records one and finishes first.
        """

        run = self.database.create_run(
            project_key=selected["project_key"],
            profile_name=selected["planner_profile_name"],
            work_item_id=selected["work_item_id"],
            requested_by=self.operator["id"],
            source_revision=selected["source_revision"],
        )
        attempt = self.start_attempt(run)
        self.database.append_work_log(
            run["id"],
            WorkLogEntry.from_mapping(
                {
                    "schema_version": 1,
                    "kind": "outcome",
                    "summary": "The work item needs no plan after all.",
                    "details": [],
                    "artifacts": [],
                    "related_interaction_ids": [],
                    "candidate_revision": None,
                }
            ),
            idempotency_key="outcome-recorded",
        )
        self.finish_attempt(attempt, workspace_name="outcome")
        self.database.complete_work_item(
            selected["work_item_id"],
            completed_by=self.operator["id"],
            expected_thread_version=self.work_thread(selected)["version"],
        )

    def work_thread(self, selected: dict[str, object]) -> dict[str, object]:
        return self.database.get_work_item(selected["work_item_id"])["work_thread"]

    def test_completed_work_thread_is_refused(self) -> None:
        selected = self.select()
        self.complete_work_thread(selected)
        sealed = self.work_thread(selected)
        self.assertEqual((sealed["generation"], sealed["state"]), (1, "completed"))

        self.assert_refused(
            selected, ConflictError, "work thread generation or state changed"
        )

    def test_reopened_work_item_is_refused(self) -> None:
        selected = self.select()
        self.complete_work_thread(selected)
        self.database.reopen_work_item(
            selected["work_item_id"],
            reopened_by=self.operator["id"],
            expected_thread_version=self.work_thread(selected)["version"],
        )
        reopened = self.work_thread(selected)
        self.assertEqual((reopened["generation"], reopened["state"]), (2, "active"))

        self.assert_refused(
            selected, ConflictError, "work thread generation or state changed"
        )

    def test_superseded_selection_is_refused(self) -> None:
        selected = self.select()
        self.alternate_configuration(max_correction_rounds=2)
        self.select(
            configuration_name="alternate", idempotency_key="select-superseding"
        )

        self.assert_refused(
            selected, ConflictError, "work-planning selection was superseded"
        )

    def test_revised_planner_profile_is_refused(self) -> None:
        selected = self.select()
        self.database.add_agent_profile_version(
            name="Planner",
            spec=AgentProfileSpec.create(
                image="planner@sha256:def",
                command=["planner", "run"],
                workspace_mode="read_only",
                network_mode="gateway_only",
                gateway_capabilities=list(PLANNING_CAPABILITIES),
            ),
            krab_identity_id=self.planner_identity["id"],
            created_by=self.operator["id"],
        )

        self.assert_refused(selected, ConflictError, "planner profile changed")

    def test_revised_implementation_configuration_is_refused(self) -> None:
        selected = self.select()
        self.database.revise_workflow_configuration(
            project_key="planning-execution",
            name="default",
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

        self.assert_refused(
            selected, ConflictError, "implementation configuration changed"
        )

    def test_selection_of_another_project_is_refused(self) -> None:
        selected = self.select()
        self.database.create_project(
            instance_id=self.instance["id"],
            krab_project_id="prj_" + "5" * 32,
            krab_project_key="another-project",
            display_name="Another Project",
            context=ProjectContext.from_mapping(
                {
                    "purpose": "Hold work that is planned elsewhere.",
                    "instructions": ["Stay separate."],
                }
            ),
            created_by=self.operator["id"],
        )

        self.assert_refused(
            selected,
            ConflictError,
            "work-planning selection belongs to another project",
            project_key="another-project",
        )

    def test_selection_of_another_work_item_is_refused(self) -> None:
        selected = self.select()
        other = self.import_other_work_item("PLAN-EXEC-2")

        self.assert_refused(
            selected,
            ConflictError,
            "work-planning selection belongs to another work item",
            work_item_id=other["id"],
        )

    def test_requester_other_than_the_selector_is_refused(self) -> None:
        selected = self.select()

        self.assert_refused(
            selected,
            ConflictError,
            "work-planning requester changed",
            requested_by=self.other["id"],
        )

    def test_source_revision_other_than_the_pinned_one_is_refused(self) -> None:
        selected = self.select()
        for label, source_revision in (("another", "c" * 40), ("none", None)):
            with self.subTest(source_revision=label):
                self.assert_refused(
                    selected,
                    ConflictError,
                    "work-planning run source revision changed",
                    source_revision=source_revision,
                )

    def test_profile_other_than_the_pinned_planner_is_refused(self) -> None:
        selected = self.select()

        self.assert_refused(
            selected,
            ConflictError,
            "work-planning run profile changed",
            profile_name="Reviewer",
        )


class PlannerProfileContractTests(PlannerRunAdmissionFixture):
    """Only a read-only, gateway-only planner with all three capabilities runs."""

    def repinned_selection(self, name: str, **profile: object) -> dict[str, object]:
        """Return a selected selection pinned to a new profile named `name`.

        The selection writer refuses a planner profile outside the contract, so
        no API call can produce this pin. Schema 57 admitted any read-only
        planner profile; such a stored selection is reproduced here by copying
        a real selection row and pinning the copy to the other profile version.
        """

        created = self.database.create_agent_profile(
            name=name,
            spec=AgentProfileSpec.create(
                image="legacy-planner@sha256:abc",
                command=["legacy-planner", "run"],
                **profile,
            ),
            krab_identity_id=self.planner_identity["id"],
            created_by=self.operator["id"],
        )
        template = self.database.get_work_planning_selection(self.select()["id"])
        selection_id = self.database.new_id("wps")
        with closing(self.database.connect()) as connection:
            connection.execute(
                "INSERT INTO work_planning_selections "
                "(id, project_id, work_item_id, work_item_version_id, "
                "work_thread_id, thread_generation, thread_version, "
                "context_version_id, planner_profile_version_id, "
                "configuration_version_id, source_revision, environment_json, "
                "environment_sha256, request_json, content_sha256, selected_by, "
                "idempotency_key, state, version, created_at, updated_at) "
                "SELECT ?, project_id, work_item_id, work_item_version_id, "
                "work_thread_id, thread_generation, thread_version, "
                "context_version_id, ?, configuration_version_id, "
                "source_revision, environment_json, environment_sha256, "
                "request_json, content_sha256, selected_by, ?, 'selected', 1, "
                "created_at, created_at FROM work_planning_selections WHERE id = ?",
                (
                    selection_id,
                    created["profile_version_id"],
                    f"select-{name}",
                    template["id"],
                ),
            )
            connection.execute(
                "INSERT INTO work_planning_events "
                "(selection_id, sequence, kind, from_state, to_state, "
                "metadata_json, actor_user_id, created_at) "
                "SELECT ?, 1, kind, from_state, to_state, metadata_json, "
                "actor_user_id, created_at FROM work_planning_events "
                "WHERE selection_id = ? AND sequence = 1",
                (selection_id, template["id"]),
            )
            connection.commit()
        repinned = self.database.get_work_planning_selection(selection_id)
        self.assertEqual(
            (
                repinned["state"],
                repinned["stale_reasons"],
                repinned["planner_profile_name"],
            ),
            ("selected", [], name),
        )
        return repinned

    def test_repinned_selection_with_a_conforming_profile_is_admitted(self) -> None:
        repinned = self.repinned_selection(
            "Second Planner",
            workspace_mode="read_only",
            network_mode="gateway_only",
            gateway_capabilities=list(PLANNING_CAPABILITIES),
        )

        run = self.admit(repinned)

        self.assertEqual(run["profile_name"], "Second Planner")
        self.assertEqual(
            [binding["run_id"] for binding in self.bindings(repinned)], [run["id"]]
        )

    def test_planner_with_a_writable_workspace_is_refused(self) -> None:
        # No release admitted a writable planner, so this pin has no stored
        # origin; it isolates the workspace half of the contract.
        repinned = self.repinned_selection(
            "Writable Planner",
            workspace_mode="copy_on_write",
            network_mode="gateway_only",
            gateway_capabilities=list(PLANNING_CAPABILITIES),
        )

        self.assert_refused(repinned, ConflictError, PROFILE_CONTRACT)

    def test_planner_without_gateway_only_networking_is_refused(self) -> None:
        for network_mode in ("krab_only", "none"):
            with self.subTest(network_mode=network_mode):
                repinned = self.repinned_selection(
                    f"Planner on {network_mode}",
                    workspace_mode="read_only",
                    network_mode=network_mode,
                )

                self.assert_refused(repinned, ConflictError, PROFILE_CONTRACT)

    def test_planner_without_every_planning_capability_is_refused(self) -> None:
        for missing in PLANNING_CAPABILITIES:
            with self.subTest(missing=missing):
                repinned = self.repinned_selection(
                    f"Planner without {missing}",
                    workspace_mode="read_only",
                    network_mode="gateway_only",
                    gateway_capabilities=[
                        capability
                        for capability in PLANNING_CAPABILITIES
                        if capability != missing
                    ],
                )

                self.assert_refused(repinned, ConflictError, PROFILE_CONTRACT)


class PlannerRunAtomicityTests(PlannerRunAdmissionFixture):
    """A planner run and its binding are written together or not at all."""

    def test_failure_while_binding_rolls_back_the_whole_run_creation(self) -> None:
        selected = self.select()
        before = self.stored(selected)
        for fragment in (
            "INSERT INTO work_planning_run_bindings",
            "UPDATE work_planning_selections SET version = version + 1",
            "INSERT INTO work_planning_events",
            "INSERT INTO run_events",
        ):
            with self.subTest(failed_after=fragment):
                with (
                    mock.patch.object(
                        self.database,
                        "_connection",
                        new=lambda connection=None, fragment=fragment: (
                            fail_after_statement(self.database, fragment)
                        ),
                    ),
                    self.assertRaisesRegex(
                        RuntimeError, "injected failure after " + re.escape(fragment)
                    ),
                ):
                    self.admit(selected)

                self.assertEqual(self.stored(selected), before)

        run = self.admit(selected)
        self.assertEqual(
            [binding["run_id"] for binding in self.bindings(selected)], [run["id"]]
        )


if __name__ == "__main__":
    unittest.main()
