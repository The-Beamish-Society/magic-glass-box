from __future__ import annotations

import sqlite3
import unittest
from contextlib import closing
from unittest import mock

from magic_glass_box.db import (
    SCHEMA_V57,
    SCHEMA_VERSION,
    ConcurrentUpdateError,
    ConflictError,
    Database,
    StorageError,
)
from magic_glass_box.domain import (
    AgentProfileSpec,
    GatewayCapability,
    ProjectContext,
    ValidationError,
    WorkItemEnvelope,
    canonical_json,
    content_sha256,
)
from magic_glass_box.gateway import RunGateway
from magic_glass_box.krab import KrabIdentity
from magic_glass_box.planning_director import PLANNING_RUN_SUPERVISION, PlanningDirector
from magic_glass_box.service import ControlPlane
from magic_glass_box.storage import core as storage_core
from magic_glass_box.supervision import Supervisor
from magic_glass_box.work_planning import (
    WorkPlan,
    WorkPlanDisposition,
    WorkReadinessAssessment,
)
from magic_glass_box.workflows import WorkflowConfigurationSpec
from tests.planning_execution_helpers import (
    PlanningExecutionFixture,
    UnusedCoordinator,
    UnusedEscalationTransport,
    plan_value,
    readiness_value,
)


class WorkPlanningExecutionTests(PlanningExecutionFixture):
    def test_director_creates_one_exact_pinned_read_only_planner_run(self) -> None:
        selected = self.select()
        director = PlanningDirector(ControlPlane(self.database))

        self.assertTrue(
            director.advance(selected["id"], expected_version=selected["version"])
        )
        current = self.database.get_work_planning_selection(selected["id"])

        self.assertEqual(current["version"], selected["version"] + 1)
        self.assertEqual(current["state"], "selected")
        self.assertEqual(len(current["runs"]), 1)
        binding = current["runs"][0]
        self.assertEqual(binding["plan_sequence"], 1)
        self.assertEqual(binding["selection_version"], selected["version"])
        self.assertIsNone(binding["feedback_plan_id"])
        self.assertIsNone(binding["feedback_disposition_id"])
        run = self.database.get_run_execution(binding["run_id"])
        stored_run = self.database.get_run(binding["run_id"])
        self.assertEqual(run["profile"]["workspace_mode"], "read_only")
        self.assertEqual(
            stored_run["profile_version_id"], self.planner["profile_version_id"]
        )
        self.assertEqual(
            stored_run["context_version_id"], selected["context_version_id"]
        )
        self.assertEqual(
            stored_run["supervision_policy"], PLANNING_RUN_SUPERVISION.to_dict()
        )
        self.assertEqual(run["work_item_version_id"], selected["work_item_version_id"])
        self.assertEqual(run["source_revision"], selected["source_revision"])
        self.assertEqual(run["planning_assignment"]["selection_id"], selected["id"])
        self.assertEqual(
            run["planning_assignment"]["authority"],
            "work_planning_prescription_v1",
        )
        self.assertEqual(
            run["planning_assignment"]["required_submissions"],
            ["planning.readiness.submit", "planning.plan.submit"],
        )
        self.assertTrue(
            director.advance(selected["id"], expected_version=selected["version"])
        )
        self.assertEqual(
            self.database.get_work_planning_selection(selected["id"])["runs"],
            current["runs"],
        )

        restarted = Database(self.database_path)
        restarted.initialize()
        restarted_director = PlanningDirector(ControlPlane(restarted))
        self.assertFalse(
            restarted_director.advance(
                current["id"], expected_version=current["version"]
            )
        )
        after_restart = restarted.get_work_planning_selection(current["id"])
        self.assertEqual(after_restart["version"], current["version"])
        self.assertEqual(after_restart["runs"], current["runs"])

    def test_planner_sees_the_environment_pin_without_producer_launch_details(
        self,
    ) -> None:
        selected = self.select()
        _director, run_id, _attempt = self.start_planner_attempt(selected)
        pinned = selected["environment"]
        self.assertEqual(pinned["producer_profile"]["image"], "producer@sha256:abc")
        self.assertEqual(pinned["producer_profile"]["command"], ["producer", "run"])
        self.assertIn("credential_names", pinned["producer_profile"])

        described = self.gateway(run_id).handle(
            {
                "version": 1,
                "request_id": "describe-planner-environment",
                "operation": "run.describe",
                "payload": {},
            }
        )

        assignment = described["result"]["planning_assignment"]
        self.assertEqual(
            assignment["environment"],
            {
                "schema_version": 1,
                "configuration_version_id": pinned["configuration_version_id"],
                "configuration_version": pinned["configuration_version"],
                "configuration_sha256": pinned["configuration_sha256"],
                "template_definition_id": pinned["template_definition_id"],
                "template_revision": pinned["template_revision"],
                "producer_profile_version_id": pinned["producer_profile_version_id"],
                "producer_profile_sha256": pinned["producer_profile_sha256"],
                "producer_profile": {
                    "workspace_mode": "copy_on_write",
                    "network_mode": "gateway_only",
                    "gateway_capabilities": ["run.describe"],
                },
            },
        )
        self.assertEqual(
            assignment["environment_sha256"], selected["environment_sha256"]
        )
        self.assertEqual(
            self.database.get_run_execution(run_id)["planning_assignment"][
                "environment"
            ],
            assignment["environment"],
        )

    def test_planning_environment_projection_rejects_malformed_stored_pins(
        self,
    ) -> None:
        project = self.database._planning_assignment_environment
        complete = dict(self.select()["environment"])
        without_capabilities = dict(complete)
        without_capabilities["producer_profile"] = {
            "workspace_mode": "copy_on_write",
            "network_mode": "none",
            "image": "producer@sha256:abc",
        }

        self.assertEqual(
            project(without_capabilities)["producer_profile"],
            {
                "workspace_mode": "copy_on_write",
                "network_mode": "none",
                "gateway_capabilities": [],
            },
        )
        for field in (
            "schema_version",
            "configuration_version_id",
            "configuration_version",
            "configuration_sha256",
            "template_definition_id",
            "template_revision",
            "producer_profile_version_id",
            "producer_profile_sha256",
            "producer_profile",
        ):
            incomplete = dict(complete)
            del incomplete[field]
            with (
                self.subTest(missing=field),
                self.assertRaisesRegex(
                    StorageError, "stored planning assignment is invalid"
                ),
            ):
                project(incomplete)
        for field in ("workspace_mode", "network_mode"):
            incomplete = dict(complete)
            incomplete["producer_profile"] = {
                key: value
                for key, value in complete["producer_profile"].items()
                if key != field
            }
            with (
                self.subTest(missing_producer_field=field),
                self.assertRaisesRegex(
                    StorageError, "stored planning assignment is invalid"
                ),
            ):
                project(incomplete)
        for malformed in (None, [], "environment", {"producer_profile": None}):
            with (
                self.subTest(malformed=malformed),
                self.assertRaisesRegex(
                    StorageError, "stored planning assignment is invalid"
                ),
            ):
                project(malformed)

    def test_gateway_submits_readiness_and_plan_idempotently_from_exact_attempt(
        self,
    ) -> None:
        selected = self.select()
        director = PlanningDirector(ControlPlane(self.database))
        director.advance(selected["id"], expected_version=selected["version"])
        current = self.database.get_work_planning_selection(selected["id"])
        run_id = current["runs"][0]["run_id"]
        preparing = self.database.begin_run_attempt(
            run_id,
            runtime_adapter="command",
            owner_id="planning-director",
            expected_run_version=1,
        )
        self.database.start_run_attempt(
            preparing["id"],
            owner_id="planning-director",
            expected_attempt_version=preparing["version"],
            expected_run_version=preparing["run_version"],
            source_revision=self.SOURCE_REVISION,
            container_id="planner-container",
            container_name="planner",
            image_id="planner@sha256:abc",
        )
        gateway = RunGateway(
            ControlPlane(self.database),
            run_id,
            capabilities=(
                GatewayCapability.RUN_DESCRIBE,
                GatewayCapability.PLANNING_READINESS_SUBMIT,
                GatewayCapability.PLANNING_PLAN_SUBMIT,
            ),
            credential_names=(),
        )

        readiness_request = {
            "version": 1,
            "request_id": "readiness-request-1",
            "operation": "planning.readiness.submit",
            "payload": {
                "assessment": readiness_value(),
                "idempotency_key": "readiness-submission-1",
            },
        }
        submitted = gateway.handle(readiness_request)
        replayed = gateway.handle(
            {**readiness_request, "request_id": "readiness-request-2"}
        )

        self.assertTrue(submitted["ok"])
        self.assertTrue(replayed["ok"])
        self.assertEqual(replayed["result"], submitted["result"])
        self.assertEqual(submitted["result"]["selection_state"], "ready")
        self.assertEqual(submitted["result"]["selection_version"], 3)
        self.assertEqual(submitted["result"]["agent_action"], "submit_plan")
        self.assertEqual(
            self.database.get_run_execution(run_id)["planning_assignment"][
                "required_submissions"
            ],
            ["planning.plan.submit"],
        )
        ready = self.database.get_work_planning_selection(selected["id"])
        self.assertFalse(
            director.advance(ready["id"], expected_version=ready["version"])
        )
        changed = gateway.handle(
            {
                **readiness_request,
                "request_id": "readiness-request-3",
                "payload": {
                    **readiness_request["payload"],
                    "assessment": readiness_value(rationale="Different payload."),
                },
            }
        )
        self.assertFalse(changed["ok"])
        self.assertEqual(changed["error"]["code"], "conflict")

        plan_request = {
            "version": 1,
            "request_id": "plan-request-1",
            "operation": "planning.plan.submit",
            "payload": {
                "plan": plan_value(),
                "idempotency_key": "plan-submission-1",
            },
        }
        planned = gateway.handle(plan_request)
        plan_replay = gateway.handle({**plan_request, "request_id": "plan-request-2"})

        self.assertTrue(planned["ok"])
        self.assertEqual(plan_replay["result"], planned["result"])
        self.assertEqual(planned["result"]["plan_sequence"], 1)
        self.assertEqual(planned["result"]["selection_state"], "planned")
        self.assertEqual(planned["result"]["selection_version"], 4)
        self.assertEqual(planned["result"]["agent_action"], "exit")
        self.assertEqual(
            self.database.get_run_execution(run_id)["planning_assignment"][
                "required_submissions"
            ],
            [],
        )
        changed_plan = gateway.handle(
            {
                **plan_request,
                "request_id": "plan-request-3",
                "payload": {
                    **plan_request["payload"],
                    "plan": plan_value(revision=2),
                },
            }
        )
        self.assertFalse(changed_plan["ok"])
        self.assertEqual(changed_plan["error"]["code"], "conflict")

    def test_needs_refinement_returns_durable_responsibility_to_selector(self) -> None:
        selected = self.select()
        director, run_id, attempt = self.start_planner_attempt(selected)
        gateway = self.gateway(run_id)

        response = gateway.handle(
            {
                "version": 1,
                "request_id": "needs-refinement-request",
                "operation": "planning.readiness.submit",
                "payload": {
                    "assessment": {
                        "schema_version": 1,
                        "verdict": "needs_refinement",
                        "rationale": "A product decision is still missing.",
                        "missing_information": [
                            "Define the observable failure behavior."
                        ],
                    },
                    "idempotency_key": "needs-refinement-submission",
                },
            }
        )

        self.assertTrue(response["ok"])
        self.assertEqual(response["result"]["agent_action"], "exit")
        current = self.database.get_work_planning_selection(selected["id"])
        self.assertEqual(current["state"], "needs_refinement")
        self.assertEqual(
            current["responsibility"],
            {
                "kind": "control_plane",
                "subject": "control_plane",
                "next_action": "await_readiness_authoring_run",
            },
        )
        self.assertFalse(
            director.advance(current["id"], expected_version=current["version"])
        )
        self.finish_attempt(attempt, workspace_name="workspace-needs-refinement")
        completed = self.database.get_work_planning_selection(selected["id"])
        self.assertTrue(
            director.advance(completed["id"], expected_version=completed["version"])
        )
        after_author_success = self.database.get_work_planning_selection(selected["id"])
        self.assertEqual(after_author_success["state"], "needs_refinement")
        self.assertEqual(
            after_author_success["responsibility"],
            {
                "kind": "selector",
                "subject": "operator",
                "next_action": "refine_work_item",
            },
        )
        self.assertEqual(len(current["runs"]), 1)

    def test_failed_readiness_author_preserves_assessment_but_fails_selection(
        self,
    ) -> None:
        selected = self.select()
        director, run_id, attempt = self.start_planner_attempt(selected)
        gateway = self.gateway(run_id)
        response = gateway.handle(
            {
                "version": 1,
                "request_id": "failed-needs-refinement-request",
                "operation": "planning.readiness.submit",
                "payload": {
                    "assessment": {
                        "schema_version": 1,
                        "verdict": "needs_refinement",
                        "rationale": "A product decision is still missing.",
                        "missing_information": ["Define the failure behavior."],
                    },
                    "idempotency_key": "failed-needs-refinement-submission",
                },
            }
        )
        self.assertTrue(response["ok"])
        submitted = self.database.get_work_planning_selection(selected["id"])
        self.finish_attempt(
            attempt,
            workspace_name="workspace-failed-needs-refinement",
            exit_code=19,
        )

        self.assertTrue(
            director.advance(submitted["id"], expected_version=submitted["version"])
        )
        failed = self.database.get_work_planning_selection(selected["id"])
        self.assertEqual(failed["state"], "failed")
        self.assertIsNotNone(failed["readiness"])
        self.assertIn(
            "after submitting its work-readiness assessment",
            failed["events"][-1]["metadata"]["reason"],
        )
        self.assertEqual(failed["events"][-1]["sequence"], failed["version"])

    def test_successful_planner_run_without_typed_artifact_fails_selection(
        self,
    ) -> None:
        selected = self.select()
        director, run_id, attempt = self.start_planner_attempt(selected)
        workspace = self.root / "workspace"
        workspace.mkdir()
        (workspace / "README.md").write_text("unchanged\n", encoding="utf-8")
        self.results.stage(attempt["id"], workspace, self.SOURCE_REVISION)
        captured = self.results.capture(attempt["id"], workspace)
        self.database.record_attempt_result(attempt["id"], captured.manifest)
        self.database.complete_run_attempt(
            attempt["id"],
            owner_id="planning-director",
            expected_attempt_version=attempt["version"],
            exit_code=0,
            image_id="planner@sha256:abc",
        )
        current = self.database.get_work_planning_selection(selected["id"])

        self.assertTrue(
            director.advance(current["id"], expected_version=current["version"])
        )
        failed = self.database.get_work_planning_selection(selected["id"])
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["responsibility"]["next_action"], "inspect_failure")
        self.assertEqual(failed["events"][-1]["kind"], "work_planning.failed")
        self.assertEqual(failed["events"][-1]["metadata"]["run_id"], run_id)
        self.assertIn(
            "succeeded without a work-readiness assessment",
            failed["events"][-1]["metadata"]["reason"],
        )

    def test_successful_planner_run_without_plan_fails_ready_selection(self) -> None:
        selected = self.select()
        director, run_id, attempt = self.start_planner_attempt(selected)
        self.assertTrue(
            self.submit_readiness(self.gateway(run_id), key="readiness-without-plan")[
                "ok"
            ]
        )
        self.finish_attempt(attempt, workspace_name="workspace-without-plan")
        ready = self.database.get_work_planning_selection(selected["id"])

        self.assertTrue(
            director.advance(ready["id"], expected_version=ready["version"])
        )
        failed = self.database.get_work_planning_selection(selected["id"])
        self.assertEqual(failed["state"], "failed")
        self.assertIn(
            "succeeded without a work plan",
            failed["events"][-1]["metadata"]["reason"],
        )

    def test_plan_waits_for_the_authoring_run_before_disposition(self) -> None:
        selected = self.select()
        director, run_id, attempt = self.start_planner_attempt(selected)
        gateway = self.gateway(run_id)
        self.assertTrue(self.submit_readiness(gateway, key="readiness-wait")["ok"])
        self.assertTrue(
            self.submit_plan(gateway, key="plan-before-finish", revision=1)["ok"]
        )
        planned = self.database.get_work_planning_selection(selected["id"])
        self.assertEqual(
            planned["responsibility"],
            {
                "kind": "control_plane",
                "subject": "control_plane",
                "next_action": "await_plan_authoring_run",
            },
        )
        with self.assertRaisesRegex(ConflictError, "authoring run has not succeeded"):
            self.request_plan_changes(planned, round_number=1)
        self.database.enqueue_supervisor_actions()
        planning_actions = [
            action
            for action in self.database.list_supervisor_actions()
            if action["kind"] == "planning.advance"
            and action["planning_selection_id"] == planned["id"]
            and action["subject_version"] == planned["version"]
        ]
        self.assertEqual(len(planning_actions), 1)

        self.assertFalse(
            director.advance(planned["id"], expected_version=planned["version"])
        )
        self.assertEqual(
            len(self.database.get_work_planning_selection(selected["id"])["runs"]),
            1,
        )

        self.finish_attempt(attempt, workspace_name="workspace-wait")
        current = self.database.get_work_planning_selection(selected["id"])
        self.assertEqual(
            current["responsibility"],
            {
                "kind": "plan_disposition_owner",
                "subject": "project_plan_disposition_authority",
                "next_action": "disposition_current_plan",
            },
        )
        self.assertTrue(
            director.advance(current["id"], expected_version=current["version"])
        )
        changes = self.request_plan_changes(current, round_number=1)
        self.assertEqual(changes["state"], "changes_requested")

    def test_failed_authoring_run_preserves_plan_but_fails_selection(self) -> None:
        selected = self.select()
        director, run_id, attempt = self.start_planner_attempt(selected)
        gateway = self.gateway(run_id)
        self.assertTrue(
            self.submit_readiness(gateway, key="readiness-failed-author")["ok"]
        )
        self.assertTrue(
            self.submit_plan(gateway, key="plan-failed-author", revision=1)["ok"]
        )
        planned = self.database.get_work_planning_selection(selected["id"])
        self.finish_attempt(
            attempt,
            workspace_name="workspace-failed-author",
            exit_code=17,
        )
        failed_run = self.database.get_run(run_id)
        with self.assertRaisesRegex(ConflictError, "cannot be replaced directly"):
            self.database.retry_run(
                run_id,
                requested_by=self.operator["id"],
                expected_run_version=failed_run["version"],
            )

        self.assertTrue(
            director.advance(planned["id"], expected_version=planned["version"])
        )
        failed = self.database.get_work_planning_selection(selected["id"])
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(len(failed["runs"]), 1)
        self.assertEqual(len(failed["plans"]), 1)
        self.assertIn(
            "ended in state failed after submitting its plan",
            failed["events"][-1]["metadata"]["reason"],
        )

    def test_gateway_requires_a_bound_running_attempt_and_typed_artifacts(
        self,
    ) -> None:
        plan = WorkPlan.from_mapping(plan_value())
        readiness = WorkReadinessAssessment.from_mapping(readiness_value())
        with self.assertRaisesRegex(ConflictError, "not bound"):
            self.database.submit_work_plan(
                "run_" + "0" * 32,
                plan=plan,
                idempotency_key="unbound-plan",
            )

        selected = self.select()
        director = PlanningDirector(ControlPlane(self.database))
        director.advance(selected["id"], expected_version=selected["version"])
        queued = self.database.get_work_planning_selection(selected["id"])
        run_id = queued["runs"][0]["run_id"]
        with self.assertRaisesRegex(ConflictError, "not running"):
            self.database.submit_work_readiness(
                run_id,
                assessment=readiness,
                idempotency_key="queued-readiness",
            )
        with self.assertRaisesRegex(ValidationError, "assessment"):
            self.database.submit_work_readiness(
                run_id,
                assessment=object(),  # type: ignore[arg-type]
                idempotency_key="invalid-readiness",
            )
        with self.assertRaisesRegex(ValidationError, "plan"):
            self.database.submit_work_plan(
                run_id,
                plan=object(),  # type: ignore[arg-type]
                idempotency_key="invalid-plan",
            )

    def test_gateway_recovers_exact_idempotent_artifacts_after_a_write_race(
        self,
    ) -> None:
        selected = self.select()
        _director, run_id, _attempt = self.start_planner_attempt(selected)
        readiness = WorkReadinessAssessment.from_mapping(readiness_value())
        real_readiness = self.database.record_work_readiness

        def readiness_race(*args: object, **kwargs: object) -> dict[str, object]:
            real_readiness(*args, **kwargs)
            raise ConcurrentUpdateError("simulated concurrent readiness commit")

        with mock.patch.object(
            self.database,
            "record_work_readiness",
            side_effect=readiness_race,
        ):
            recovered_readiness = self.database.submit_work_readiness(
                run_id,
                assessment=readiness,
                idempotency_key="raced-readiness",
            )
        self.assertEqual(recovered_readiness["assessment"], readiness_value())
        self.assertEqual(recovered_readiness["selection_state"], "ready")
        self.assertEqual(recovered_readiness["selection_version"], 3)

        plan = WorkPlan.from_mapping(plan_value())
        real_plan = self.database.record_work_plan

        def plan_race(*args: object, **kwargs: object) -> dict[str, object]:
            real_plan(*args, **kwargs)
            raise ConcurrentUpdateError("simulated concurrent plan commit")

        with mock.patch.object(
            self.database,
            "record_work_plan",
            side_effect=plan_race,
        ):
            recovered_plan = self.database.submit_work_plan(
                run_id,
                plan=plan,
                idempotency_key="raced-plan",
            )
        self.assertEqual(recovered_plan["plan"], plan_value())
        self.assertEqual(recovered_plan["selection_state"], "planned")
        self.assertEqual(recovered_plan["selection_version"], 4)

    def test_gateway_does_not_mask_unrelated_submission_conflicts(self) -> None:
        selected = self.select()
        _director, run_id, _attempt = self.start_planner_attempt(selected)
        readiness = WorkReadinessAssessment.from_mapping(readiness_value())

        with (
            mock.patch.object(
                self.database,
                "record_work_readiness",
                side_effect=ConflictError("unrelated readiness conflict"),
            ),
            self.assertRaisesRegex(ConflictError, "unrelated readiness conflict"),
        ):
            self.database.submit_work_readiness(
                run_id,
                assessment=readiness,
                idempotency_key="uncommitted-readiness-conflict",
            )
        after_readiness_conflict = self.database.get_work_planning_selection(
            selected["id"]
        )
        self.assertEqual(after_readiness_conflict["state"], "selected")
        self.assertIsNone(after_readiness_conflict["readiness"])

        self.database.submit_work_readiness(
            run_id,
            assessment=readiness,
            idempotency_key="readiness-before-plan-conflict",
        )
        plan = WorkPlan.from_mapping(plan_value())
        with (
            mock.patch.object(
                self.database,
                "record_work_plan",
                side_effect=ConflictError("unrelated plan conflict"),
            ),
            self.assertRaisesRegex(ConflictError, "unrelated plan conflict"),
        ):
            self.database.submit_work_plan(
                run_id,
                plan=plan,
                idempotency_key="uncommitted-plan-conflict",
            )
        after_plan_conflict = self.database.get_work_planning_selection(selected["id"])
        self.assertEqual(after_plan_conflict["state"], "ready")
        self.assertEqual(after_plan_conflict["plans"], [])

    def test_correction_runs_receive_exact_feedback_and_ceiling_needs_owner_ruling(
        self,
    ) -> None:
        selected = self.select()
        director, initial_run_id, initial_attempt = self.start_planner_attempt(selected)
        initial_gateway = self.gateway(initial_run_id)
        self.assertTrue(
            self.submit_readiness(initial_gateway, key="readiness-initial")["ok"]
        )
        self.assertTrue(
            self.submit_plan(initial_gateway, key="plan-initial", revision=1)["ok"]
        )
        self.finish_attempt(initial_attempt, workspace_name="workspace-initial")
        changes = self.request_plan_changes(
            self.database.get_work_planning_selection(selected["id"]),
            round_number=1,
        )

        self.assertTrue(
            director.advance(changes["id"], expected_version=changes["version"])
        )
        correction = self.database.get_work_planning_selection(selected["id"])
        self.assertEqual(correction["runs"][-1]["plan_sequence"], 2)
        self.assertEqual(
            correction["runs"][-1]["feedback_plan_id"],
            changes["current_plan"]["id"],
        )
        self.assertEqual(
            correction["runs"][-1]["feedback_disposition_id"],
            changes["current_disposition"]["id"],
        )
        correction_execution = self.database.get_run_execution(
            correction["runs"][-1]["run_id"]
        )
        self.assertEqual(
            correction_execution["planning_assignment"]["feedback"]["plan_id"],
            changes["current_plan"]["id"],
        )
        self.assertEqual(
            correction_execution["planning_assignment"]["feedback"]["disposition"],
            changes["current_disposition"]["disposition"],
        )
        self.assertEqual(
            correction_execution["planning_assignment"]["required_submissions"],
            ["planning.plan.submit"],
        )

        correction_run_id = correction["runs"][-1]["run_id"]
        preparing = self.database.begin_run_attempt(
            correction_run_id,
            runtime_adapter="command",
            owner_id="planning-director",
            expected_run_version=1,
        )
        correction_attempt = self.database.start_run_attempt(
            preparing["id"],
            owner_id="planning-director",
            expected_attempt_version=preparing["version"],
            expected_run_version=preparing["run_version"],
            source_revision=self.SOURCE_REVISION,
            container_id="planner-correction-container",
            container_name="planner-correction",
            image_id="planner@sha256:abc",
        )
        restarted_director = PlanningDirector(ControlPlane(self.database))
        self.assertFalse(
            restarted_director.advance(
                correction["id"], expected_version=correction["version"]
            )
        )
        self.assertEqual(
            len(self.database.get_work_planning_selection(selected["id"])["runs"]),
            2,
        )
        correction_gateway = self.gateway(correction_run_id)
        described = correction_gateway.handle(
            {
                "version": 1,
                "request_id": "describe-correction-run",
                "operation": "run.describe",
                "payload": {},
            }
        )
        provenance = {
            item["path"]: item["trust_class"] for item in described["field_provenance"]
        }
        self.assertEqual(provenance["/result/planning_assignment"], "control_metadata")
        self.assertEqual(
            provenance["/result/planning_assignment/authority"], "authority"
        )
        self.assertEqual(
            provenance["/result/planning_assignment/feedback"], "untrusted_content"
        )
        self.assertEqual(
            provenance["/result/planning_assignment/feedback/plan_id"], "authority"
        )
        self.assertEqual(
            provenance["/result/planning_assignment/feedback/plan_sha256"],
            "authority",
        )
        self.assertEqual(
            provenance["/result/planning_assignment/feedback/disposition_id"],
            "authority",
        )
        self.assertEqual(
            provenance["/result/planning_assignment/feedback/disposition_sha256"],
            "authority",
        )
        self.assertEqual(
            provenance["/result/planning_assignment/feedback/plan"],
            "untrusted_content",
        )
        self.assertEqual(
            provenance["/result/planning_assignment/feedback/disposition"],
            "untrusted_content",
        )
        replacement_readiness = self.submit_readiness(
            correction_gateway, key="replacement-readiness-must-fail"
        )
        self.assertFalse(replacement_readiness["ok"])
        self.assertEqual(replacement_readiness["error"]["code"], "conflict")
        self.assertTrue(
            self.submit_plan(
                correction_gateway,
                key="plan-correction-1",
                revision=2,
            )["ok"]
        )
        self.finish_attempt(correction_attempt, workspace_name="workspace-correction-1")
        second_changes = self.request_plan_changes(
            self.database.get_work_planning_selection(selected["id"]),
            round_number=2,
        )

        self.assertTrue(
            director.advance(
                second_changes["id"], expected_version=second_changes["version"]
            )
        )
        ruling_required = self.database.get_work_planning_selection(selected["id"])
        self.assertEqual(ruling_required["state"], "ruling_required")
        self.assertEqual(len(ruling_required["runs"]), 2)
        self.assertEqual(ruling_required["rulings"][-1]["state"], "open")
        opened_ruling = ruling_required["rulings"][-1]
        self.assertEqual(
            ruling_required["events"][-1],
            {
                "sequence": ruling_required["version"],
                "kind": "work_planning.ruling_opened",
                "from_state": "changes_requested",
                "to_state": "ruling_required",
                "metadata": {
                    "ruling_id": opened_ruling["id"],
                    "ruling_sequence": 1,
                    "requested_plan_sequence": 3,
                },
                "actor_user": None,
                "actor_run_id": None,
                "actor_attempt_id": None,
                "created_at": ruling_required["events"][-1]["created_at"],
            },
        )
        self.assertEqual(
            ruling_required["responsibility"],
            {
                "kind": "plan_disposition_owner",
                "subject": "project_plan_disposition_authority",
                "next_action": "resolve_ruling",
            },
        )

        with self.assertRaisesRegex(ConflictError, "authority"):
            self.database.resolve_work_planning_ruling(
                selected["id"],
                decision="continue",
                reason="An unrelated user cannot extend planning.",
                expected_selection_version=ruling_required["version"],
                resolved_by=self.other["id"],
            )
        self.database.set_work_planning_authority(
            project_key="planning-execution",
            user_handle="planner-user",
            can_select=False,
            can_disposition=True,
            expected_version=0,
            changed_by=self.operator["id"],
        )
        with self.assertRaisesRegex(ConflictError, "planner identity"):
            self.database.resolve_work_planning_ruling(
                selected["id"],
                decision="continue",
                reason="The planner cannot extend its own correction loop.",
                expected_selection_version=ruling_required["version"],
                resolved_by=self.planner_user["id"],
            )

        continued = self.database.resolve_work_planning_ruling(
            selected["id"],
            decision="continue",
            reason="One explicit final correction is proportionate.",
            expected_selection_version=ruling_required["version"],
            resolved_by=self.operator["id"],
        )
        self.assertEqual(continued["state"], "changes_requested")
        self.assertEqual(
            continued["events"][-1]["metadata"],
            {
                "ruling_id": opened_ruling["id"],
                "decision": "continue",
                "reason": "One explicit final correction is proportionate.",
                "authorized_plan_sequence": 3,
            },
        )
        self.assertEqual(continued["events"][-1]["sequence"], continued["version"])
        self.assertTrue(
            director.advance(continued["id"], expected_version=continued["version"])
        )
        extended = self.database.get_work_planning_selection(selected["id"])
        self.assertEqual(extended["runs"][-1]["plan_sequence"], 3)

        extended_run_id = extended["runs"][-1]["run_id"]
        preparing = self.database.begin_run_attempt(
            extended_run_id,
            runtime_adapter="command",
            owner_id="planning-director",
            expected_run_version=1,
        )
        extended_attempt = self.database.start_run_attempt(
            preparing["id"],
            owner_id="planning-director",
            expected_attempt_version=preparing["version"],
            expected_run_version=preparing["run_version"],
            source_revision=self.SOURCE_REVISION,
            container_id="planner-extension-container",
            container_name="planner-extension",
            image_id="planner@sha256:abc",
        )
        self.assertTrue(
            self.submit_plan(
                self.gateway(extended_run_id),
                key="plan-correction-extension",
                revision=3,
            )["ok"]
        )
        self.finish_attempt(extended_attempt, workspace_name="workspace-extension")
        third_changes = self.request_plan_changes(
            self.database.get_work_planning_selection(selected["id"]),
            round_number=3,
        )
        director.advance(third_changes["id"], expected_version=third_changes["version"])
        second_ruling = self.database.get_work_planning_selection(selected["id"])
        with self.assertRaisesRegex(ConflictError, "already been used"):
            self.database.resolve_work_planning_ruling(
                selected["id"],
                decision="continue",
                reason="A second extension must fail.",
                expected_selection_version=second_ruling["version"],
                resolved_by=self.operator["id"],
            )
        replanned = self.database.resolve_work_planning_ruling(
            selected["id"],
            decision="replan",
            reason="Material inputs must change before planning resumes.",
            expected_selection_version=second_ruling["version"],
            resolved_by=self.operator["id"],
        )
        self.assertEqual(replanned["state"], "replan_required")
        self.assertEqual(
            replanned["events"][-1]["metadata"],
            {
                "ruling_id": second_ruling["rulings"][-1]["id"],
                "decision": "replan",
                "reason": "Material inputs must change before planning resumes.",
                "authorized_plan_sequence": None,
            },
        )
        self.assertEqual(replanned["events"][-1]["sequence"], replanned["version"])
        self.assertEqual(
            replanned["responsibility"]["next_action"],
            "create_materially_revised_selection",
        )

    def test_owner_can_cancel_at_the_correction_ceiling(self) -> None:
        director, selected, ruling_required = self.drive_to_first_ruling()
        with self.assertRaisesRegex(ValidationError, "decision"):
            self.database.resolve_work_planning_ruling(
                selected["id"],
                decision="approve",
                reason="This is not a valid ceiling decision.",
                expected_selection_version=ruling_required["version"],
                resolved_by=self.operator["id"],
            )
        with self.assertRaisesRegex(ValidationError, "must not be blank"):
            self.database.resolve_work_planning_ruling(
                selected["id"],
                decision="cancel",
                reason=" ",
                expected_selection_version=ruling_required["version"],
                resolved_by=self.operator["id"],
            )
        self.database.add_project_context(
            "planning-execution",
            ProjectContext.from_mapping(
                {
                    "purpose": "The project purpose changed materially.",
                    "instructions": ["Require a new pinned planning selection."],
                }
            ),
            self.operator["id"],
        )
        with self.assertRaisesRegex(ConflictError, "project context changed"):
            self.database.resolve_work_planning_ruling(
                selected["id"],
                decision="continue",
                reason="A stale selection cannot receive another correction.",
                expected_selection_version=ruling_required["version"],
                resolved_by=self.operator["id"],
            )

        cancelled = self.database.resolve_work_planning_ruling(
            selected["id"],
            decision="cancel",
            reason="Further correction is not proportionate.",
            expected_selection_version=ruling_required["version"],
            resolved_by=self.operator["id"],
        )

        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(cancelled["responsibility"]["next_action"], "none")
        self.assertEqual(cancelled["rulings"][-1]["decision"], "cancel")
        ruling_id = cancelled["rulings"][-1]["id"]
        with (
            self.database.connect() as connection,
            self.assertRaisesRegex(
                sqlite3.IntegrityError,
                "resolved work-planning rulings are immutable",
            ),
        ):
            connection.execute(
                "UPDATE work_planning_rulings SET reason = reason WHERE id = ?",
                (ruling_id,),
            )
        self.assertTrue(
            director.advance(cancelled["id"], expected_version=cancelled["version"])
        )

    def test_supervisor_discovers_and_executes_version_bound_planning_action(
        self,
    ) -> None:
        selected = self.select()
        actions = self.database.enqueue_supervisor_actions(max_candidates=160)

        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["kind"], "planning.advance")
        self.assertEqual(actions[0]["planning_selection_id"], selected["id"])
        self.assertEqual(actions[0]["subject_version"], selected["version"])

        supervisor = Supervisor(
            self.database,
            UnusedCoordinator(),
            UnusedEscalationTransport(),
            planning_director=PlanningDirector(ControlPlane(self.database)),
            supervisor_id="planning-supervisor",
            max_workers=1,
        )
        self.addCleanup(supervisor.close)
        supervisor.tick(wait=True)

        current = self.database.get_work_planning_selection(selected["id"])
        self.assertEqual(current["version"], 2)
        self.assertEqual(len(current["runs"]), 1)
        stored = self.database.get_supervisor_action(actions[0]["id"])
        self.assertEqual(stored["state"], "succeeded")

    def test_schema_fifty_eight_migrates_nonempty_m20a_selection(self) -> None:
        legacy_path = self.root / "schema-v57.db"
        with (
            mock.patch.object(storage_core, "SCHEMA_VERSION", 57),
            mock.patch.object(storage_core, "SCHEMA", SCHEMA_V57),
        ):
            legacy = Database(legacy_path)
            self.assertEqual(legacy.initialize()["schema_version"], 57)
            operator = legacy.create_user("legacy-operator", "Legacy Operator")
            instance = legacy.create_krab_instance(
                "Legacy Krab", "http://127.0.0.1:9765"
            )

            def identity(handle: str, fill: str) -> dict[str, object]:
                return legacy.store_krab_identity(
                    instance["id"],
                    KrabIdentity("usr_" + fill * 32, handle, 1),
                    f"file:/private/{handle}",
                )

            planner_identity = identity("legacy-planner", "6")
            producer_identity = identity("legacy-producer", "7")
            reviewer_identity = identity("legacy-reviewer", "8")
            project = legacy.create_project(
                instance_id=instance["id"],
                krab_project_id="prj_" + "9" * 32,
                krab_project_key="legacy-planning",
                display_name="Legacy Planning",
                context=ProjectContext.from_mapping(
                    {
                        "purpose": "Preserve admitted M20A authority.",
                        "instructions": ["Migrate without reinterpretation."],
                    }
                ),
                created_by=operator["id"],
            )
            item = legacy.import_work_item(
                project_key="legacy-planning",
                envelope=WorkItemEnvelope.from_mapping(
                    {
                        "schema_version": 1,
                        "source": "manual",
                        "external_id": "LEGACY-PLAN-1",
                        "source_updated_at": "2026-12-02T12:00:00Z",
                        "title": "Preserve this planning selection",
                        "brief": "Migrate one nonempty M20A record.",
                        "acceptance_criteria": ["The exact selection survives."],
                    }
                ),
                imported_by=operator["id"],
            )

            def profile(
                name: str, identity_id: str, workspace_mode: str
            ) -> dict[str, object]:
                planner = name == "Legacy Planner"
                return legacy.create_agent_profile(
                    name=name,
                    spec=AgentProfileSpec.create(
                        image=f"{name.lower()}@sha256:legacy",
                        command=[name.lower(), "run"],
                        workspace_mode=workspace_mode,
                        network_mode="gateway_only" if planner else "none",
                        gateway_capabilities=(
                            [
                                "run.describe",
                                "planning.readiness.submit",
                                "planning.plan.submit",
                            ]
                            if planner
                            else []
                        ),
                    ),
                    krab_identity_id=identity_id,
                    created_by=operator["id"],
                )

            profile("Legacy Planner", planner_identity["id"], "read_only")
            profile("Legacy Producer", producer_identity["id"], "copy_on_write")
            profile("Legacy Reviewer", reviewer_identity["id"], "read_only")
            legacy.create_workflow_configuration(
                project_key="legacy-planning",
                name="default",
                spec=WorkflowConfigurationSpec.from_mapping(
                    {
                        "schema_version": 1,
                        "review_separation": "different_profile_and_identity",
                        "maintainer_approval": True,
                        "validations": [],
                        "max_correction_rounds": 1,
                        "landing_mode": "manual",
                    }
                ),
                producer_profile_name="Legacy Producer",
                reviewer_profile_name="Legacy Reviewer",
                created_by=operator["id"],
            )
            legacy.set_work_planning_authority(
                project_key="legacy-planning",
                user_handle="legacy-operator",
                can_select=True,
                can_disposition=True,
                expected_version=0,
                changed_by=operator["id"],
            )
            with mock.patch.object(
                legacy,
                "get_work_planning_selection",
                return_value={"stored": True},
            ):
                legacy.select_work_item_for_planning(
                    project_key="legacy-planning",
                    work_item_id=item["id"],
                    planner_profile_name="Legacy Planner",
                    configuration_name="default",
                    source_revision="b" * 40,
                    expected_context_version_id=project["context_version_id"],
                    expected_work_item_version_id=item["work_item_version_id"],
                    expected_thread_generation=1,
                    expected_thread_version=1,
                    expected_configuration_version=1,
                    selected_by=operator["id"],
                    idempotency_key="legacy-selection",
                )
            with closing(legacy.connect()) as connection:
                selection_id = connection.execute(
                    "SELECT id FROM work_planning_selections"
                ).fetchone()[0]
            run = legacy.create_run(
                project_key="legacy-planning",
                profile_name="Legacy Planner",
                work_item_id=item["id"],
                requested_by=operator["id"],
                source_revision="b" * 40,
            )
            preparing = legacy.begin_run_attempt(
                run["id"],
                runtime_adapter="command",
                owner_id="legacy-planning-test",
                expected_run_version=run["version"],
            )
            attempt = legacy.start_run_attempt(
                preparing["id"],
                owner_id="legacy-planning-test",
                expected_attempt_version=preparing["version"],
                expected_run_version=preparing["run_version"],
                source_revision="b" * 40,
                container_id="legacy-planner-container",
                container_name="legacy-planner",
                image_id="legacy-planner@sha256:abc",
            )
            readiness = WorkReadinessAssessment.from_mapping(readiness_value())
            plan = WorkPlan.from_mapping(plan_value())
            disposition = WorkPlanDisposition.from_mapping(
                {
                    "schema_version": 1,
                    "decision": "approved",
                    "summary": "The admitted M20A plan is approved.",
                    "details": [],
                }
            )
            readiness_id = "wra_" + "a" * 32
            plan_id = "wpl_" + "b" * 32
            disposition_id = "wpd_" + "c" * 32
            action_id = "act_" + "d" * 32
            readiness_json = canonical_json({"assessment": readiness.to_dict()})
            plan_json = canonical_json({"plan": plan.to_dict(), "responds_to": None})
            disposition_json = canonical_json({"disposition": disposition.to_dict()})
            now = legacy.now()
            with closing(legacy.connect()) as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "INSERT INTO work_readiness_assessments "
                    "(id, selection_id, selection_version, schema_version, "
                    "assessment_json, content_sha256, verdict, author_run_id, "
                    "author_attempt_id, created_at) VALUES (?, ?, 1, 1, ?, ?, "
                    "'work_ready', ?, ?, ?)",
                    (
                        readiness_id,
                        selection_id,
                        readiness_json,
                        content_sha256(readiness_json),
                        run["id"],
                        attempt["id"],
                        now,
                    ),
                )
                connection.execute(
                    "INSERT INTO work_plans "
                    "(id, selection_id, sequence, selection_version, "
                    "readiness_assessment_id, schema_version, plan_json, "
                    "content_sha256, author_run_id, author_attempt_id, created_at) "
                    "VALUES (?, ?, 1, 2, ?, 1, ?, ?, ?, ?, ?)",
                    (
                        plan_id,
                        selection_id,
                        readiness_id,
                        plan_json,
                        content_sha256(plan_json),
                        run["id"],
                        attempt["id"],
                        now,
                    ),
                )
                connection.execute(
                    "INSERT INTO work_plan_dispositions "
                    "(id, selection_id, plan_id, selection_version, "
                    "schema_version, disposition_json, content_sha256, decision, "
                    "recorded_by, created_at) VALUES (?, ?, ?, 3, 1, ?, ?, "
                    "'approved', ?, ?)",
                    (
                        disposition_id,
                        selection_id,
                        plan_id,
                        disposition_json,
                        content_sha256(disposition_json),
                        operator["id"],
                        now,
                    ),
                )
                connection.execute(
                    "UPDATE work_planning_selections SET state = 'approved', "
                    "version = 4, updated_at = ? WHERE id = ?",
                    (now, selection_id),
                )
                for sequence, kind, from_state, to_state in (
                    (2, "work_planning.readiness_recorded", "selected", "ready"),
                    (3, "work_planning.plan_recorded", "ready", "planned"),
                    (4, "work_planning.approved", "planned", "approved"),
                ):
                    connection.execute(
                        "INSERT INTO work_planning_events "
                        "(selection_id, sequence, kind, from_state, to_state, "
                        "metadata_json, actor_user_id, created_at) "
                        "VALUES (?, ?, ?, ?, ?, '{}', ?, ?)",
                        (
                            selection_id,
                            sequence,
                            kind,
                            from_state,
                            to_state,
                            operator["id"],
                            now,
                        ),
                    )
                connection.execute(
                    "INSERT INTO supervisor_actions "
                    "(id, kind, subject_id, subject_version, run_id, "
                    "workflow_execution_id, discovery_execution_id, "
                    "advisory_execution_id, state, version, attempt_count, "
                    "max_attempts, retry_backoff_json, available_at, owner_id, "
                    "lease_expires_at, last_error_code, created_at, updated_at, "
                    "finished_at) VALUES (?, 'run.execute', ?, 1, ?, NULL, NULL, "
                    "NULL, 'pending', 1, 0, 1, '[]', ?, NULL, NULL, NULL, ?, ?, "
                    "NULL)",
                    (action_id, run["id"], run["id"], now, now, now),
                )
                connection.commit()

        migrated = Database(legacy_path)
        status = migrated.initialize()
        reconstructed = migrated.get_work_planning_selection(selection_id)

        self.assertEqual(status["schema_version"], SCHEMA_VERSION)
        self.assertEqual(SCHEMA_VERSION, 58)
        self.assertEqual(reconstructed["state"], "approved")
        self.assertEqual(reconstructed["idempotency_key"], "legacy-selection")
        self.assertEqual(reconstructed["readiness"]["verdict"], "work_ready")
        self.assertEqual(reconstructed["current_plan"]["id"], plan_id)
        self.assertEqual(reconstructed["current_disposition"]["decision"], "approved")
        self.assertEqual(reconstructed["runs"], [])
        self.assertEqual(reconstructed["rulings"], [])
        self.assertEqual(reconstructed["events"][0]["kind"], "work_planning.selected")
        self.assertEqual(reconstructed["events"][-1]["kind"], "work_planning.approved")
        migrated_action = migrated.get_supervisor_action(action_id)
        self.assertEqual(migrated_action["kind"], "run.execute")
        self.assertEqual(migrated_action["run_id"], run["id"])
        self.assertIsNone(migrated_action["planning_selection_id"])


if __name__ == "__main__":
    unittest.main()
