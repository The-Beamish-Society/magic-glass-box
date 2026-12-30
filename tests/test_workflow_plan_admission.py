from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import Any
from unittest import mock

from magic_glass_box.db import ConflictError, Database, NotFoundError
from magic_glass_box.domain import (
    AgentProfileSpec,
    GatewayCapability,
    RunState,
    ValidationError,
    WorkItemEnvelope,
)
from magic_glass_box.gateway import RunGateway
from magic_glass_box.results import ResultManifest
from magic_glass_box.runtime import BOOTSTRAP_PROMPT
from magic_glass_box.service import ControlPlane
from magic_glass_box.workflow_director import WorkflowDirector
from magic_glass_box.workflows import WorkflowConfigurationSpec
from tests.planning_execution_helpers import (
    PlanningExecutionFixture,
    build_schema_57_planning_database,
    fail_after_statement,
)
from tests.schema_helpers import drop_krab_recovery


class WorkflowPlanAdmissionTests(PlanningExecutionFixture):
    def start(self, **changes: Any) -> dict[str, Any]:
        request = {
            "project_key": "planning-execution",
            "configuration_name": "default",
            "work_item_id": self.work_item["id"],
            "source_revision": self.SOURCE_REVISION,
            "expected_configuration_version": 1,
            "expected_context_version_id": self.project["context_version_id"],
            "expected_work_item_version_id": self.work_item["work_item_version_id"],
            "expected_thread_generation": 1,
            "expected_thread_version": 1,
            "idempotency_key": "implement-approved-plan",
            "requested_by_handle": self.other["handle"],
        }
        return ControlPlane(self.database).start_workflow_execution(
            **(request | changes)
        )

    def advance(self, execution: dict[str, Any]) -> bool:
        return WorkflowDirector(
            ControlPlane(self.database), self.results, object(), object()
        ).advance(execution["id"], expected_version=execution["version"])

    def approved(self) -> dict[str, Any]:
        _, planned = self.drive_to_planned()
        return self.approve(planned)

    def test_reconcile_landed_checks_request_bounds_before_landing_lookup(self) -> None:
        self.approved()
        execution = self.start()
        request = {
            "expected_version": execution["version"],
            "receipt_id": "r" * 64,
            "reason": "é" * 512,
            "resolved_by": self.other["id"],
        }
        for field, value in (
            ("receipt_id", "r" * 65),
            ("resolved_by", "u" * 65),
            ("reason", "é" * 512 + "x"),
            ("reason", "  "),
            ("declaration", {}),
        ):
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ValidationError, "^" + field + " "),
            ):
                self.database.reconcile_landed_workflow(
                    execution["id"], **(request | {field: value})
                )
        with self.assertRaisesRegex(NotFoundError, "landing completion"):
            self.database.reconcile_landed_workflow(execution["id"], **request)
        self.assertEqual(
            self.database.get_workflow_execution(execution["id"]), execution
        )

    def create_producer(self, execution: dict[str, Any]) -> dict[str, Any]:
        return self.database.create_run(
            project_key="planning-execution",
            profile_name="Producer",
            work_item_id=self.work_item["id"],
            requested_by=self.other["id"],
            source_revision=self.SOURCE_REVISION,
            workflow_execution_id=execution["id"],
            workflow_round=0,
            workflow_role="producer",
        )

    def assert_no_execution(self) -> None:
        with closing(self.database.connect()) as connection, connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM workflow_executions"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM workflow_execution_events"
                ).fetchone()[0],
                0,
            )

    def test_missing_plan_cannot_start_implementation(self) -> None:
        with self.assertRaisesRegex(ConflictError, "approved work plan"):
            self.start()
        self.assert_no_execution()

    def test_unapproved_plan_cannot_start(self) -> None:
        self.drive_to_planned()
        with self.assertRaisesRegex(ConflictError, "approved work plan"):
            self.start()
        self.assert_no_execution()

    def test_correction_binds_only_the_approved_revision_across_restarts(self) -> None:
        _, first = self.drive_to_planned()
        changes = self.request_plan_changes(first, round_number=1)
        _, run_id, attempt = self.start_planner_attempt(changes)
        self.submit_plan(self.gateway(run_id), key="plan-corrected", revision=2)
        self.finish_attempt(attempt, workspace_name="corrected")
        approved = self.approve(self.current(changes))
        plan = approved["current_plan"]
        disposition = approved["current_disposition"]
        binding = {
            "selection_id": approved["id"],
            "selection_version": approved["version"],
            "selection_sha256": approved["content_sha256"],
            "environment_sha256": approved["environment_sha256"],
            "readiness_assessment_id": approved["readiness"]["id"],
            "plan_id": plan["id"],
            "plan_sequence": 2,
            "plan_sha256": plan["content_sha256"],
            "disposition_id": disposition["id"],
            "disposition_sha256": disposition["content_sha256"],
        }
        execution = self.start()
        self.assertEqual(execution["plan_binding"], binding)
        self.assertEqual(execution["events"][0]["metadata"]["plan_binding"], binding)
        self.database = Database(self.database_path)
        self.assertEqual(self.start(), execution)
        self.assertFalse(self.advance(execution))
        self.database = Database(self.database_path)
        producer = self.database.find_workflow_run(execution["id"], 0, "producer")
        assignment = self.database.get_run_execution(producer["id"])[
            "workflow_assignment"
        ]
        self.assertEqual(assignment["plan_binding"], binding)
        self.assertEqual(assignment["approved_plan"], plan["plan"])
        self.assertNotIn("producer_profile", assignment)
        self.assertEqual(len(self.database.list_workflow_runs(execution["id"])), 1)

    def test_approval_cannot_cross_source_or_work_item(self) -> None:
        self.approved()
        other = self.import_other_work_item("OTHER-ITEM")
        for changes in (
            {"source_revision": "b" * 40, "idempotency_key": "wrong-source"},
            {
                "work_item_id": other["id"],
                "expected_work_item_version_id": other["work_item_version_id"],
            },
        ):
            with (
                self.subTest(changes=changes),
                self.assertRaisesRegex(ConflictError, "approved work plan"),
            ):
                self.start(**changes)
        self.assert_no_execution()

    def test_approval_cannot_cross_configuration_identity(self) -> None:
        alternate = self.database.create_workflow_configuration(
            project_key="planning-execution",
            name="alternate",
            spec=WorkflowConfigurationSpec.from_mapping(
                self.configuration["spec"] | {"max_correction_rounds": 2}
            ),
            producer_profile_name="Producer",
            reviewer_profile_name="Reviewer",
            created_by=self.operator["id"],
        )
        self.assertEqual(alternate["version"], self.configuration["version"])
        approved = self.approved()
        with self.assertRaisesRegex(ConflictError, "approved work plan"):
            self.start(configuration_name="alternate")
        self.assert_no_execution()
        self.assertEqual(self.start()["plan_binding"]["selection_id"], approved["id"])

    def revise_planner(self) -> None:
        self.database.add_agent_profile_version(
            name="Planner",
            spec=AgentProfileSpec.from_mapping(
                self.planner["spec"] | {"image": "planner@sha256:def"}
            ),
            krab_identity_id=self.planner_identity["id"],
            created_by=self.operator["id"],
        )

    def test_replanning_with_same_execution_pins_binds_newest_approval(self) -> None:
        original = self.approved()
        self.revise_planner()
        selected = self.select(idempotency_key="replan-after-planner-drift")
        _, run_id, attempt = self.start_planner_attempt(selected)
        gateway = self.gateway(run_id)
        self.submit_readiness(gateway, key="readiness-replan")
        self.submit_plan(gateway, key="plan-replan", revision=1)
        self.finish_attempt(attempt, workspace_name="workspace-replan")
        approved = self.approve(self.current(selected))
        self.assertFalse(self.current(original)["approval_effective"])
        self.assertNotEqual(approved["id"], original["id"])
        binding = self.start()["plan_binding"]
        self.assertEqual(binding["selection_id"], approved["id"])
        self.assertEqual(
            binding["disposition_id"], approved["current_disposition"]["id"]
        )

    def test_planner_revision_invalidates_approved_admission(self) -> None:
        approved = self.approved()
        self.revise_planner()
        current = self.current(approved)
        self.assertFalse(current["approval_effective"])
        self.assertEqual(
            current["current_disposition"], approved["current_disposition"]
        )
        with self.assertRaisesRegex(ConflictError, "planner profile changed"):
            self.start()
        self.assert_no_execution()

    def test_historical_approval_survives_disposition_grant_revocation(self) -> None:
        approved = self.approved()
        self.database.set_work_planning_authority(
            project_key="planning-execution",
            user_handle=self.operator["handle"],
            can_select=True,
            can_disposition=False,
            expected_version=1,
            changed_by=self.operator["id"],
        )
        self.assertTrue(self.current(approved)["approval_effective"])
        with closing(self.database.connect()) as connection, connection:
            connection.execute(
                "UPDATE users SET active = 0 WHERE id = ?", (self.operator["id"],)
            )
        # A different, active operator starts work on the signed-off inputs.
        execution = self.start()
        self.assertEqual(
            execution["plan_binding"]["disposition_id"],
            approved["current_disposition"]["id"],
        )
        self.assertEqual(self.create_producer(execution)["state"], "queued")

    def test_newer_selection_never_falls_back_to_a_previous_approval(self) -> None:
        self.approved()
        self.select(source_revision="b" * 40, idempotency_key="superseding")
        with self.assertRaisesRegex(ConflictError, "superseded"):
            self.start()
        self.assert_no_execution()

    def test_stale_workflow_replay_retains_history_but_director_cannot_queue(
        self,
    ) -> None:
        self.approved()
        execution = self.start()
        self.change_project_context()
        self.assertEqual(self.start()["id"], execution["id"])
        with self.assertRaisesRegex(ConflictError, "project context changed"):
            self.advance(execution)
        self.assertEqual(self.database.list_workflow_runs(execution["id"]), [])

    def test_configuration_drift_blocks_direct_storage_admission(self) -> None:
        self.approved()
        execution = self.start()
        self.database.revise_workflow_configuration(
            project_key="planning-execution",
            name="default",
            spec=WorkflowConfigurationSpec.from_mapping(
                self.configuration["spec"] | {"max_correction_rounds": 2}
            ),
            producer_profile_name="Producer",
            reviewer_profile_name="Reviewer",
            created_by=self.operator["id"],
        )
        with self.assertRaisesRegex(
            ConflictError, "implementation configuration changed"
        ):
            self.create_producer(execution)
        self.assertEqual(self.database.list_workflow_runs(execution["id"]), [])

    def test_superseded_queue_cannot_begin_an_attempt(self) -> None:
        self.approved()
        execution = self.start()
        run = self.create_producer(execution)
        self.select(source_revision="b" * 40, idempotency_key="superseding")
        with self.assertRaisesRegex(ConflictError, "superseded"):
            self.database.begin_run_attempt(
                run["id"],
                owner_id="producer",
                expected_run_version=run["version"],
                runtime_adapter="command",
            )
        self.assertEqual(self.database.get_run(run["id"])["state"], "queued")

    def set_project_active(self, active: bool) -> None:
        with closing(self.database.connect()) as connection, connection:
            connection.execute(
                "UPDATE projects SET active = ? WHERE id = ?",
                (int(active), self.project["id"]),
            )

    def test_inactive_project_blocks_queued_producer(self) -> None:
        self.approved()
        execution = self.start()
        run = self.create_producer(execution)
        self.set_project_active(False)
        self.database = Database(self.database_path)
        with self.assertRaisesRegex(ConflictError, "approved work plan"):
            self.database.begin_run_attempt(
                run["id"],
                owner_id="producer",
                expected_run_version=run["version"],
                runtime_adapter="command",
            )
        self.assertEqual(self.database.get_run(run["id"]), run)
        blocked = self.database.get_workflow_execution(execution["id"])
        self.assertTrue(blocked["plan_blocker"])
        self.assertEqual(blocked["plan_binding"], execution["plan_binding"])

    def test_inactive_project_blocks_prepared_launch(self) -> None:
        self.approved()
        run = self.create_producer(self.start())
        attempt = self.database.begin_run_attempt(
            run["id"],
            owner_id="producer",
            expected_run_version=run["version"],
            runtime_adapter="command",
        )
        self.set_project_active(False)
        with self.assertRaisesRegex(ConflictError, "approved work plan"):
            self.launch_producer(attempt)
        self.assertEqual(self.database.get_run_attempt(attempt["id"]), attempt)
        self.set_project_active(True)
        self.assertEqual(self.launch_producer(attempt)["state"], "running")

    def launch_producer(
        self, attempt: dict[str, Any], source: str | None = None
    ) -> dict[str, Any]:
        return self.database.start_run_attempt(
            attempt["id"],
            owner_id="producer",
            expected_attempt_version=attempt["version"],
            expected_run_version=attempt["run_version"],
            source_revision=self.SOURCE_REVISION if source is None else source,
            container_id="producer-container",
            container_name="producer",
            image_id="producer-image",
        )

    def test_preparing_producer_cannot_switch_source_at_launch(self) -> None:
        self.approved()
        run = self.create_producer(self.start())
        attempt = self.database.begin_run_attempt(
            run["id"],
            owner_id="producer",
            expected_run_version=run["version"],
            runtime_adapter="command",
        )

        with self.assertRaisesRegex(ConflictError, "source revision"):
            self.launch_producer(attempt, "b" * 40)
        self.assertEqual(self.launch_producer(attempt)["state"], "running")

    def test_manual_preparation_rechecks_the_work_item_version(self) -> None:
        self.approved()
        run = self.create_producer(self.start())
        self.database.import_work_item(
            project_key="planning-execution",
            envelope=WorkItemEnvelope.from_mapping(
                {
                    "schema_version": 1,
                    "source": "manual",
                    "external_id": "PLAN-EXEC-1",
                    "source_updated_at": "2026-12-12T12:00:00Z",
                    "title": "Changed scope",
                    "brief": "Review the revised scope before implementation.",
                    "acceptance_criteria": ["A fresh plan is approved."],
                }
            ),
            imported_by=self.operator["id"],
        )
        with self.assertRaisesRegex(ConflictError, "work item version changed"):
            self.database.transition_run(
                run["id"], target=RunState.PREPARING, expected_version=run["version"]
            )
        self.assertEqual(self.database.get_run(run["id"]), run)

    def test_manual_launch_preserves_source_and_rechecks_approval(self) -> None:
        self.approved()
        run = self.create_producer(self.start())
        preparing = self.database.transition_run(
            run["id"], target=RunState.PREPARING, expected_version=run["version"]
        )
        with self.assertRaisesRegex(ConflictError, "source revision"):
            self.database.transition_run(
                run["id"],
                target=RunState.RUNNING,
                expected_version=preparing["version"],
                source_revision="b" * 40,
            )
        self.change_project_context()
        with self.assertRaisesRegex(ConflictError, "project context changed"):
            self.database.transition_run(
                run["id"],
                target=RunState.RUNNING,
                expected_version=preparing["version"],
            )
        self.assertEqual(self.database.get_run(run["id"]), preparing)

    def test_reassignment_cannot_replace_a_plan_pinned_role(self) -> None:
        self.approved()
        execution = self.start()
        run = self.create_producer(execution)
        stopped = self.database.transition_run(
            run["id"], target=RunState.CANCELLED, expected_version=run["version"]
        )
        with self.assertRaisesRegex(ConflictError, "profile is pinned"):
            self.database.reassign_run(
                run["id"],
                expected_run_version=stopped["version"],
                requested_by=self.other["id"],
                profile_name="Reviewer",
            )
        self.assertEqual(self.database.get_run(run["id"]), stopped)
        self.assertEqual(len(self.database.list_workflow_runs(execution["id"])), 1)

    def test_queued_producer_cannot_start_after_build_ends(self) -> None:
        self.approved()
        execution = self.start()
        run = self.create_producer(execution)
        self.database.advance_workflow_execution(
            execution["id"],
            expected_version=execution["version"],
            expected_stage="build",
            expected_correction_round=0,
            target_stage="review",
            target_correction_round=0,
            event_kind="workflow.review_started",
            metadata={},
        )
        with self.assertRaisesRegex(ConflictError, "no longer building"):
            self.database.begin_run_attempt(
                run["id"],
                owner_id="worker",
                expected_run_version=run["version"],
                runtime_adapter="command",
            )
        self.assertEqual(self.database.get_run(run["id"]), run)

    def test_direct_retry_cannot_reuse_a_superseded_plan(self) -> None:
        self.approved()
        execution = self.start()
        run = self.create_producer(execution)
        attempt = self.database.begin_run_attempt(
            run["id"],
            owner_id="producer",
            expected_run_version=run["version"],
            runtime_adapter="command",
        )
        self.database.fail_run_attempt(
            attempt["id"],
            owner_id="producer",
            expected_attempt_version=attempt["version"],
            reason="worker transport failed",
            failure_class="gateway_timeout",
        )
        failed = self.database.get_run(run["id"])
        self.select(source_revision="b" * 40, idempotency_key="superseding")
        with self.assertRaisesRegex(ConflictError, "superseded"):
            self.database.retry_run(
                run["id"],
                requested_by=self.other["id"],
                expected_run_version=failed["version"],
            )
        self.assertEqual(self.database.get_run(run["id"]), failed)
        self.assertEqual(len(self.database.list_workflow_runs(execution["id"])), 1)

    def test_binding_and_start_are_atomic_and_immutable(self) -> None:
        self.approved()
        with (
            mock.patch.object(
                self.database,
                "_connection",
                side_effect=lambda: fail_after_statement(
                    self.database, "INSERT INTO workflow_plan_bindings"
                ),
            ),
            self.assertRaisesRegex(RuntimeError, "injected failure"),
        ):
            self.start()
        self.assert_no_execution()
        execution = self.start()
        for statement in (
            "UPDATE workflow_plan_bindings SET disposition_id = disposition_id",
            "DELETE FROM workflow_plan_bindings",
        ):
            with (
                self.subTest(statement=statement),
                closing(self.database.connect()) as connection,
                connection,
                self.assertRaises(sqlite3.IntegrityError),
            ):
                connection.execute(statement)
        self.assertEqual(
            self.database.get_workflow_execution(execution["id"]), execution
        )

    def test_changes_requested_is_not_approval(self) -> None:
        _, planned = self.drive_to_planned()
        self.request_plan_changes(planned, round_number=1)
        with self.assertRaisesRegex(ConflictError, "approved work plan"):
            self.start()
        self.assert_no_execution()

    def test_inactive_bound_reviewer_blocks_the_new_producer(self) -> None:
        self.approved()
        execution = self.start()
        with closing(self.database.connect()) as connection, connection:
            connection.execute(
                "UPDATE agent_profiles SET active=0 WHERE name='Reviewer'"
            )
        with self.assertRaisesRegex(ConflictError, "profile"):
            self.create_producer(execution)

    def test_stale_selection_at_launch_cannot_start_a_preparing_producer(self) -> None:
        self.approved()
        run = self.create_producer(self.start())
        attempt = self.database.begin_run_attempt(
            run["id"],
            owner_id="producer",
            expected_run_version=run["version"],
            runtime_adapter="command",
        )
        self.change_project_context()
        with self.assertRaisesRegex(ConflictError, "project context changed"):
            self.launch_producer(attempt)
        self.assertEqual(self.database.get_run(run["id"])["state"], "preparing")

    def describe_producer(self, run_id: str) -> dict[str, Any]:
        gateway = RunGateway(
            ControlPlane(self.database),
            run_id,
            capabilities=(GatewayCapability.RUN_DESCRIBE,),
            credential_names=(),
        )
        description = gateway.handle(
            {
                "version": 1,
                "request_id": "describe-producer",
                "operation": "run.describe",
                "payload": {},
            }
        )
        self.assertTrue(description["ok"], description)
        return description

    def test_gateway_distinguishes_plan_identity_from_planner_text(self) -> None:
        approved = self.approved()
        execution = self.start()
        run = self.create_producer(execution)
        description = self.describe_producer(run["id"])
        assignment = description["result"]["workflow_assignment"]
        self.assertEqual(assignment["plan_binding"], execution["plan_binding"])
        self.assertEqual(assignment["approved_plan"], approved["current_plan"]["plan"])
        fields = {
            item["path"]: item["trust_class"]
            for item in description["field_provenance"]
        }
        self.assertEqual(
            fields.get("/result/workflow_assignment/plan_binding"), "authority"
        )
        self.assertEqual(
            fields.get("/result/workflow_assignment/approved_plan"), "untrusted_content"
        )
        self.assertIn("workflow_assignment.approved_plan", BOOTSTRAP_PROMPT)

    def test_migrated_inflight_producer_describes_no_plan(self) -> None:
        approved = self.approved()
        execution = self.start()
        producer = self.create_producer(execution)
        preparing = self.database.begin_run_attempt(
            producer["id"],
            owner_id="producer",
            expected_run_version=producer["version"],
            runtime_adapter="command",
        )
        running = self.launch_producer(preparing)
        # Recreate the v58 layout with an existing run and a matching approval.
        # Neither the selection nor the event log can supply a missing binding.
        with closing(self.database.connect()) as connection, connection:
            drop_krab_recovery(connection)
            connection.executescript(
                "DROP TRIGGER project_first_generation; "
                "DROP VIEW frozen_projects; "
                "DROP TABLE project_recovery_confirmations; "
                "DROP TABLE project_recovery_events; "
                "DROP TABLE recovery_authority_versions; "
                "DROP TABLE project_generations; "
                "DROP TABLE baseline_decisions; "
                "DROP TABLE baseline_authority_versions; "
                "DROP TABLE project_observations; "
                "DROP TABLE workflow_plan_bindings; PRAGMA user_version=58;"
            )
        self.database = Database(self.database_path)
        self.database.initialize()
        self.assertTrue(self.current(approved)["approval_effective"])
        description = self.describe_producer(producer["id"])
        assignment = description["result"]["workflow_assignment"]
        self.assertEqual(assignment["execution_id"], execution["id"])
        self.assertEqual(assignment["role"], "producer")
        self.assertIsNone(assignment["plan_binding"])
        self.assertIsNone(assignment["approved_plan"])
        self.assertEqual(self.database.get_run_attempt(running["id"]), running)

    def test_preexisting_workflow_cannot_inherit_approval_on_migration(self) -> None:
        # Schema 58 has the selection and disposition but no workflow binding.
        approved = self.approved()
        now = self.database.now()
        with closing(self.database.connect()) as connection, connection:
            drop_krab_recovery(connection)
            connection.executescript(
                "DROP TRIGGER project_first_generation; "
                "DROP VIEW frozen_projects; "
                "DROP TABLE project_recovery_confirmations; "
                "DROP TABLE project_recovery_events; "
                "DROP TABLE recovery_authority_versions; "
                "DROP TABLE project_generations; "
                "DROP TABLE baseline_decisions; "
                "DROP TABLE baseline_authority_versions; "
                "DROP TABLE project_observations; "
                "DROP TABLE workflow_plan_bindings; PRAGMA user_version=58;"
            )
            connection.execute(
                "INSERT INTO workflow_executions "
                "(id, project_id, template_definition_id, configuration_version_id, "
                "context_version_id, work_item_id, work_item_version_id, "
                "work_thread_id, "
                "work_thread_generation, source_revision, state, stage, version, "
                "request_json, content_sha256, idempotency_key, "
                "requested_by, created_at, updated_at) "
                "SELECT 'wfx_legacy', s.project_id, "
                "c.template_definition_id, s.configuration_version_id, "
                "s.context_version_id, s.work_item_id, "
                "s.work_item_version_id, s.work_thread_id, "
                "s.thread_generation, s.source_revision, 'active','build',1,'{}', ?, "
                "'old-request', ?, ?, ? FROM work_planning_selections s "
                "JOIN workflow_configuration_versions c ON "
                "c.id=s.configuration_version_id WHERE s.id=?",
                ("a" * 64, self.other["id"], now, now, approved["id"]),
            )
            connection.execute(
                "INSERT INTO workflow_execution_events "
                "(execution_id,sequence,kind,to_state,actor,metadata_json,created_at) "
                "VALUES ('wfx_legacy',1,'workflow.started','active',?,'{}',?)",
                (self.other["id"], now),
            )
        self.database = Database(self.database_path)
        first = self.database.initialize()
        self.assertEqual(first, self.database.initialize())
        self.assertEqual(first["schema_version"], 67)
        with closing(self.database.connect()) as connection, connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM workflow_plan_bindings"
                ).fetchone()[0],
                0,
            )
        legacy = self.database.get_workflow_execution("wfx_legacy")
        self.assertIsNone(legacy["plan_binding"])
        self.assertEqual(legacy["events"][0]["metadata"], {})
        self.assertEqual(self.current(approved), approved)
        with self.assertRaisesRegex(ConflictError, "approved work plan"):
            self.advance(legacy)
        self.assertEqual(self.database.list_workflow_runs(legacy["id"]), [])

    def test_cancelling_workflow_with_queued_producer_revokes_launch(self) -> None:
        self.approved()
        execution = self.start()
        producer = self.create_producer(execution)
        self.database.cancel_workflow_execution(
            execution["id"],
            expected_version=1,
            cancelled_by=self.other["id"],
            reason="Stop before the worker starts.",
        )
        with self.assertRaisesRegex(ConflictError, "workflow execution is not active"):
            self.database.begin_run_attempt(
                producer["id"],
                owner_id="worker",
                expected_run_version=1,
                runtime_adapter="command",
            )

        self.assertEqual(self.database.get_run(producer["id"]), producer)
        stopped = self.database.request_run_cancellation(
            producer["id"],
            requested_by=self.other["id"],
            expected_run_version=producer["version"],
            reason="Retire cancelled workflow's queue entry.",
        )
        self.assertEqual(stopped["state"], "cancelled")

    def test_cancelled_execution_does_not_consume_current_approval(self) -> None:
        self.approved()
        first = self.start()
        self.database.cancel_workflow_execution(
            first["id"],
            expected_version=first["version"],
            cancelled_by=self.other["id"],
            reason="Stop this execution only.",
        )
        self.assertEqual(self.start()["state"], "cancelled")
        second = self.start(idempotency_key="fresh-execution")
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual(second["plan_binding"], first["plan_binding"])
        self.assertEqual(second["state"], "active")

    def test_migrated_approval_waits_for_both_artifact_authors(self) -> None:
        for last in ("attempt_id", "plan_attempt_id"):
            with self.subTest(last_author=last):
                self.check_migrated_authors(last)

    def check_migrated_authors(self, last: str) -> None:
        path = self.root / f"two-authors-{last}.db"
        legacy = build_schema_57_planning_database(path, plan_by_second_run=True)
        database = Database(path)
        database.initialize()
        selected = database.get_work_planning_selection(legacy["selection_id"])

        def start() -> dict[str, Any]:
            return database.start_workflow_execution(
                project_key=selected["project_key"],
                configuration_name=selected["configuration_name"],
                work_item_id=selected["work_item_id"],
                source_revision=selected["source_revision"],
                expected_configuration_version=selected["configuration_version"],
                expected_context_version_id=selected["context_version_id"],
                expected_work_item_version_id=selected["work_item_version_id"],
                expected_thread_generation=selected["thread_generation"],
                expected_thread_version=selected["thread_version"],
                requested_by=legacy["operator_id"],
                idempotency_key="migrated-plan-start",
            )

        first = "attempt_id" if last == "plan_attempt_id" else "plan_attempt_id"
        self.assertNotEqual(legacy[first], legacy[last])
        for attempt_id in (legacy[first], legacy[last]):
            with (
                self.subTest(attempt_id=attempt_id),
                self.assertRaisesRegex(ConflictError, "approved work plan"),
            ):
                start()
            attempt = database.get_run_attempt(attempt_id)
            database.record_attempt_result(
                attempt_id,
                ResultManifest(1, attempt_id, selected["source_revision"], ()),
            )
            database.complete_run_attempt(
                attempt_id,
                owner_id="legacy-planning-test",
                expected_attempt_version=attempt["version"],
                exit_code=0,
                image_id="legacy-planner@sha256:abc",
            )
        self.assertEqual(start()["plan_binding"]["plan_id"], legacy["plan_id"])
