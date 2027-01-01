"""Exercise admission through the real Git observer, planner and run ledgers."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
from unittest import mock

from magic_glass_box import cli
from magic_glass_box.control_room import ControlRoom
from magic_glass_box.db import ConflictError, Database, NotFoundError
from magic_glass_box.domain import (
    InteractionKind,
    ProjectContext,
    RunState,
    SupervisionPolicy,
    ValidationError,
    WorkItemEnvelope,
)
from magic_glass_box.gateway import RunGateway
from magic_glass_box.orchestration import RunCoordinator
from magic_glass_box.planning_director import PlanningDirector
from magic_glass_box.service import ControlPlane
from magic_glass_box.supervision import Supervisor
from tests import (
    test_orchestration,
    test_work_memory,
    test_workflow_plan_admission,
)
from tests.baseline_source import ProjectSource, upgrade_from_67
from tests.planning_execution_helpers import (
    PlanningExecutionFixture,
    fail_after_statement,
)

PROJECT = "planning-execution"


class DispatchFixture(PlanningExecutionFixture):
    start = test_workflow_plan_admission.WorkflowPlanAdmissionTests.start
    approved = test_workflow_plan_admission.WorkflowPlanAdmissionTests.approved
    create_producer = (
        test_workflow_plan_admission.WorkflowPlanAdmissionTests.create_producer
    )

    def _profile(self, name, identity_id, *, workspace_mode, capabilities):
        if name == "Producer":
            capabilities = [*capabilities, "baseline.acknowledge"]
        return super()._profile(
            name, identity_id, workspace_mode=workspace_mode, capabilities=capabilities
        )

    def setUp(self):
        super().setUp()
        self.remote = ProjectSource(self.root, self.database, PROJECT)
        self.a = self.SOURCE_REVISION = self.remote.a
        self.b, self.c = self.remote.b, self.remote.c
        self.tree = self.remote.tree
        self.control = self.remote.control
        self.decide = self.remote.decide

    def prepare(self, run_id, *, version=1):
        return self.database.begin_run_attempt(
            run_id,
            runtime_adapter="command",
            owner_id="planning-director",
            expected_run_version=version,
        )

    def launch(self, attempt, revision):
        return self.database.start_run_attempt(
            attempt["id"],
            owner_id="planning-director",
            expected_attempt_version=attempt["version"],
            expected_run_version=attempt["run_version"],
            source_revision=revision,
            container_id="worker",
            container_name="test",
            image_id="planner@sha256:abc",
        )

    def queue_planner(self):
        selection = self.select()
        PlanningDirector(self.control).advance(
            selection["id"], expected_version=selection["version"]
        )
        return self.current(selection)["runs"][0]["run_id"]


class DispatchTests(DispatchFixture):
    def test_observation_decline_and_repeated_admission_preserve_approval(self):
        self.decide(self.a)
        plan = self.approved()
        self.remote.observe(self.b)
        self.assertTrue(self.current(plan)["approval_effective"])
        self.decide(self.b, "decline")
        unchanged = self.current(plan)
        self.assertTrue(unchanged["approval_effective"])
        self.assertEqual(unchanged["admitted_baseline"]["head"], self.a)
        self.decide(self.a)
        self.assertTrue(self.current(plan)["approval_effective"])
        run = self.create_producer(self.start())
        self.assertEqual(
            self.launch(self.prepare(run["id"]), self.a)["state"], "running"
        )

    def test_admission_invalidates_without_rewriting_or_resurrecting_approval(self):
        self.decide(self.a)
        plan = self.approved()
        changed = self.decide(self.b)
        restarted = Database(self.database_path)
        stale = restarted.get_work_planning_selection(plan["id"])
        self.assertFalse(stale["approval_effective"])
        self.assertEqual(stale["state"], "approved")
        self.assertEqual(stale["stale_reasons"], ["project_baseline"])
        self.assertEqual(stale["current_disposition"], plan["current_disposition"])
        self.assertEqual(stale["events"], plan["events"])
        (visible,) = ControlRoom(restarted).snapshot()["planning_selections"]
        for field in (
            "source_revision",
            "selected_baseline",
            "admitted_baseline",
            "approval_effective",
            "stale_reasons",
        ):
            self.assertIn(field, visible)
            self.assertEqual(visible[field], stale[field])
        self.assertEqual(stale["selected_baseline"]["head"], self.a)
        self.assertEqual(stale["selected_baseline"]["tree"], self.tree)
        self.assertEqual(stale["admitted_baseline"]["head"], self.b)
        self.assertEqual(stale["admitted_baseline"]["tree"], self.tree)
        self.assertEqual(stale["admitted_baseline"]["sequence"], changed["sequence"])
        with self.assertRaisesRegex(ConflictError, "baseline"):
            self.start()
        self.decide(self.a)
        self.assertFalse(self.current(plan)["approval_effective"])
        with self.assertRaisesRegex(ConflictError, "baseline"):
            self.start()
        new = self.select(idempotency_key="after-return")
        self.assertNotEqual(new["id"], plan["id"])
        self.assertEqual(new["stale_reasons"], [])
        self.assertEqual(new["state"], "selected")
        self.assertNotEqual(plan["environment_sha256"], new["environment_sha256"])
        self.assertEqual(new["selected_baseline"], new["admitted_baseline"])
        self.decide(self.a)
        self.assertEqual(self.current(new)["stale_reasons"], [])
        with self.assertRaisesRegex(ConflictError, "already exists"):
            self.select(idempotency_key="duplicate-return")

    def test_new_selection_requires_the_admitted_commit_even_for_identical_trees(self):
        self.decide(self.b)
        with self.assertRaisesRegex(ConflictError, "baseline"):
            self.select()
        fresh = self.select(source_revision=self.b)
        self.assertEqual(fresh["source_revision"], self.b)
        self.assertEqual(fresh["stale_reasons"], [])
        self.decide(self.c)
        replay = self.select(source_revision=self.b)
        self.assertEqual(replay["id"], fresh["id"])
        self.assertEqual(replay["stale_reasons"], ["project_baseline"])

    def test_replanning_from_the_new_admission_can_start_a_new_producer(self):
        self.decide(self.a)
        previous = self.approved()
        self.decide(self.b)
        self.SOURCE_REVISION = self.b
        fresh = self.select(idempotency_key="fresh-baseline")
        _, run_id, attempt = self.start_planner_attempt(fresh)
        worker = self.gateway(run_id)
        self.submit_readiness(worker, key="readiness-new")
        self.submit_plan(worker, key="plan-new", revision=1)
        self.finish_attempt(attempt, workspace_name="new-plan")
        admitted = self.approve(self.current(fresh))
        self.assertTrue(admitted["approval_effective"])
        self.assertFalse(self.current(previous)["approval_effective"])
        run = self.create_producer(self.start())
        launched = self.launch(self.prepare(run["id"]), self.b)
        self.assertEqual(launched["source_revision"], self.b)
        self.assertEqual(launched["state"], "running")

    def test_approval_refused_if_first_admission_changes_the_source(self):
        _, planned = self.drive_to_planned()
        self.decide(self.b)
        with self.assertRaisesRegex(ConflictError, "baseline"):
            self.approve(planned)
        self.assertIsNone(self.current(planned)["current_disposition"])

    def test_queued_producer_and_existing_execution_have_no_new_authority(self):
        self.decide(self.a)
        self.approved()
        execution = self.start()
        run = self.create_producer(execution)
        self.decide(self.b)
        replay = self.start()
        self.assertEqual(replay["id"], execution["id"])
        self.assertIn("baseline", replay["plan_blocker"] or "")
        with self.assertRaisesRegex(ConflictError, "baseline") as exc:
            self.prepare(run["id"])
        self.assertEqual(type(exc.exception).__name__, "BaselineMismatchError")
        self.assertEqual(self.database.get_run(run["id"])["state"], "queued")

    def test_advance_between_attempt_claim_and_launch_blocks_producer(self):
        self.decide(self.a)
        self.approved()
        run = self.create_producer(self.start())
        attempt = self.prepare(run["id"])
        self.decide(self.b)
        with self.assertRaisesRegex(ConflictError, "baseline"):
            self.launch(attempt, self.a)
        self.assertEqual(
            self.database.get_run_attempt(attempt["id"])["state"], "preparing"
        )

    def test_queued_planner_cannot_start_even_via_manual_transition(self):
        self.decide(self.a)
        run_id = self.queue_planner()
        self.decide(self.b)
        with self.assertRaisesRegex(ConflictError, "baseline") as exc:
            self.prepare(run_id)
        self.assertEqual(type(exc.exception).__name__, "BaselineMismatchError")
        with self.assertRaisesRegex(ConflictError, "baseline"):
            self.database.transition_run(
                run_id, target=RunState.PREPARING, expected_version=1
            )

    def test_planner_cannot_switch_its_pin_or_launch_after_admission(self):
        self.decide(self.a)
        attempt = self.prepare(self.queue_planner())
        with self.assertRaisesRegex(ConflictError, "source revision"):
            self.launch(attempt, self.b)
        self.decide(self.b)
        with self.assertRaisesRegex(ConflictError, "baseline"):
            self.launch(attempt, self.a)


class RunDriftTests(DispatchFixture):
    def standalone(self, revision=None, *, policy=None, session=None):
        return self.database.create_run(
            project_key=PROJECT,
            profile_name="Producer",
            work_item_id=self.work_item["id"],
            requested_by=self.operator["id"],
            source_revision=revision,
            supervision_policy=policy,
            krab_session_id=session,
        )

    def test_same_checkout_in_two_projects_only_receives_its_own_changes(self):
        self.database.create_project(
            instance_id=self.instance["id"],
            krab_project_id="prj_" + "8" * 32,
            krab_project_key="other-project",
            display_name="Other project",
            context=ProjectContext(purpose="Separate admission history"),
            created_by=self.operator["id"],
        )
        item = self.database.import_work_item(
            project_key="other-project",
            imported_by=self.operator["id"],
            envelope=WorkItemEnvelope.from_mapping(
                {
                    "schema_version": 1,
                    "source": "manual",
                    "external_id": "OTHER-1",
                    "title": "Separate change",
                    "brief": "Use the same repository independently",
                    "source_updated_at": "2026-12-11T12:00:00Z",
                }
            ),
        )
        other = self.database.create_run(
            project_key="other-project",
            profile_name="Producer",
            work_item_id=item["id"],
            requested_by=self.operator["id"],
            source_revision=self.a,
        )
        current = self.standalone(self.a)
        for run in (current, other):
            self.launch(self.prepare(run["id"]), self.a)
        self.decide(self.a)
        self.assertEqual(self.database.baseline_notices(current["id"]), [])
        moved = self.decide(self.b)
        returned = self.decide(self.a)
        self.assertEqual(self.database.baseline_notices(other["id"]), [])
        notices = self.database.baseline_notices(current["id"])
        self.assertEqual(
            [item["decision_sequence"] for item in notices],
            [moved["sequence"], returned["sequence"]],
        )
        self.assertEqual([item["source_revision"] for item in notices], [self.a] * 2)

        latest = self.decide(self.c)
        upgraded = upgrade_from_67(self.database)
        self.assertEqual(upgraded.baseline_notices(other["id"]), [])
        self.assertEqual(
            [n["decision_sequence"] for n in upgraded.baseline_notices(current["id"])],
            [latest["sequence"]],
        )

    def test_unbound_run_defaults_to_admitted_head_and_cannot_switch(self):
        self.decide(self.a)
        self.decide(self.b, "decline")
        with self.assertRaisesRegex(ConflictError, "baseline"):
            self.standalone(self.b)
        run = self.standalone()
        self.assertEqual(run["source_revision"], self.a)
        preparing = self.prepare(run["id"])
        with self.assertRaisesRegex(ConflictError, "baseline"):
            self.launch(preparing, self.b)
        self.decide(self.b)
        with self.assertRaisesRegex(ConflictError, "baseline"):
            self.launch(preparing, self.a)

    def assert_claim_refused(self, run_id, code, message):
        output = StringIO()
        with redirect_stderr(output):
            status = cli.main(
                ["--db", str(self.database_path), "run", "execute", run_id]
            )
        self.assertEqual(status, 2)
        error = json.loads(output.getvalue())["error"]
        self.assertEqual(error["type"], code)
        self.assertIn(message, error["message"])
        self.assertEqual(self.database.get_run(run_id)["state"], "queued")

    def test_cli_explains_stale_queued_work_without_claiming_it(self):
        self.decide(self.a)
        run_id = self.standalone()["id"]
        self.decide(self.b)
        self.assert_claim_refused(
            run_id, "BaselineMismatchError", "admitted project baseline"
        )

    def test_pre_admission_planner_context_refusal_keeps_the_legacy_cli_error(self):
        planner = self.queue_planner()
        self.change_project_context()
        self.assert_claim_refused(
            planner, "RunOrchestrationError", "run could not be claimed for execution"
        )

    def test_cli_distinguishes_stale_context_on_standalone_and_planning_runs(self):
        self.decide(self.a)
        standalone = self.standalone()["id"]
        planner = self.queue_planner()
        self.change_project_context()
        for run_id in (standalone, planner):
            with self.subTest(run=run_id):
                self.assert_claim_refused(
                    run_id, "ProjectContextChangedError", "project context changed"
                )

    def test_supervisor_stops_after_one_stale_claim_and_keeps_the_reason(self):
        self.decide(self.a)
        policy = replace(SupervisionPolicy.disabled(), auto_execute=True)
        run_id = self.standalone(policy=policy)["id"]
        self.decide(self.b)
        executor = test_orchestration.FakeExecutor()
        workspaces = test_orchestration.FakeWorkspaceManager(self.root)
        coordinator = RunCoordinator(
            self.database, executor, workspaces, None, self.results
        )
        supervisor = Supervisor(self.database, coordinator, mock.Mock(), max_workers=1)
        self.addCleanup(supervisor.close)
        with self.assertLogs("magic_glass_box.supervision", level="WARNING"):
            supervisor.tick(wait=True)
            supervisor.tick(wait=True)
        (action,) = self.database.list_supervisor_actions()
        self.assertEqual(action["state"], "exhausted")
        self.assertEqual(action["last_error_code"], "BaselineMismatchError")
        self.assertEqual(action["attempt_count"], 1)
        self.assertEqual(workspaces.prepare_calls, [])
        self.assertEqual(executor.requests, [])
        self.assertEqual(self.database.get_run(run_id)["state"], "queued")

    def test_admission_during_preparation_reports_the_reason_after_cleanup(self):
        self.assert_launch_refusal_after_cleanup(
            lambda: self.decide(self.b),
            "BaselineMismatchError",
            "admitted project baseline",
        )

    def test_context_during_preparation_reports_the_reason_after_cleanup(self):
        self.assert_launch_refusal_after_cleanup(
            self.change_project_context,
            "ProjectContextChangedError",
            "project context changed",
        )

    def assert_launch_refusal_after_cleanup(self, advance, code, message):
        self.database.add_project_context(
            PROJECT,
            ProjectContext.from_mapping(
                {"purpose": "Race launch", "repository_path": str(self.remote.source)}
            ),
            self.operator["id"],
        )
        self.decide(self.a)
        run_id = self.standalone()["id"]
        executor = test_orchestration.FakeExecutor()
        workspaces = test_orchestration.FakeWorkspaceManager(self.root)
        gateway = test_orchestration.FakeGatewayManager(self.root)
        results = test_orchestration.FakeResultStore(self.root)
        coordinator = RunCoordinator(
            self.database, executor, workspaces, gateway, results
        )
        prepare = workspaces.prepare

        def advance_while_preparing(*args):
            prepared = prepare(*args)
            advance()
            return replace(prepared, revision=self.a)

        with (
            mock.patch.object(workspaces, "prepare", advance_while_preparing),
            self.assertRaisesRegex(ConflictError, message) as exc,
        ):
            coordinator.execute(run_id)
        self.assertEqual(type(exc.exception).__name__, code)
        self.assertEqual(self.database.get_run(run_id)["state"], "failed")
        self.assertEqual(executor.cleanup_calls, [run_id])
        self.assertEqual(workspaces.cleanup_calls, [run_id])
        self.assertEqual(gateway.cleanup_calls, [run_id])
        self.assertEqual(results.capture_calls, [])
        self.assertEqual(self.database.baseline_notices(run_id), [])

    def test_admission_blocks_a_queued_run_and_retry_of_a_cancelled_run(self):
        self.decide(self.a)
        queued, cancelled = self.standalone(), self.standalone()
        ended = self.database.request_run_cancellation(
            cancelled["id"],
            requested_by=self.operator["id"],
            expected_run_version=cancelled["version"],
            reason="Hold for update",
        )
        self.decide(self.b)
        with self.assertRaisesRegex(ConflictError, "baseline"):
            self.prepare(queued["id"])
        with self.assertRaisesRegex(ConflictError, "baseline"):
            self.database.retry_run(
                cancelled["id"],
                requested_by=self.operator["id"],
                expected_run_version=ended["version"],
            )
        self.assertEqual(self.database.baseline_notices(queued["id"]), [])
        self.assertEqual(self.database.baseline_notices(cancelled["id"]), [])
        upgraded = upgrade_from_67(self.database)
        self.assertEqual(upgraded.baseline_notices(cancelled["id"]), [])
        self.assertEqual(self.database.get_run(queued["id"])["state"], "queued")

    def test_manual_run_cannot_switch_to_new_baseline_or_launch_on_stale_context(self):
        self.decide(self.a)
        old = self.standalone(self.a)
        self.database.transition_run(
            old["id"], target=RunState.PREPARING, expected_version=1
        )
        self.decide(self.b)
        with self.assertRaisesRegex(ConflictError, "baseline"):
            self.database.transition_run(
                old["id"],
                target=RunState.RUNNING,
                expected_version=2,
                source_revision=self.b,
            )
        fresh = self.standalone(self.b)
        self.change_project_context()
        with self.assertRaisesRegex(ConflictError, "context"):
            self.prepare(fresh["id"])

    def test_first_matching_admission_keeps_the_plan_and_launch_authority(self):
        plan = self.approved()
        self.decide(self.a)
        self.assertTrue(self.current(plan)["approval_effective"])
        with self.assertRaisesRegex(ConflictError, "already exists"):
            self.select(idempotency_key="same-source")
        run = self.create_producer(self.start())
        self.assertEqual(
            self.launch(self.prepare(run["id"]), self.a)["state"], "running"
        )

    def dispatch(self):
        self.decide(self.a)
        plan = self.approved()
        execution = self.start()
        run = self.create_producer(execution)
        attempt = self.launch(self.prepare(run["id"]), self.a)
        return plan, run["id"], attempt

    def request(self, run_id, operation="run.describe", /, **payload):
        gateway = RunGateway(
            ControlPlane(Database(self.database_path)),
            run_id,
            capabilities=["run.describe", "baseline.acknowledge"],
            credential_names=[],
        )
        return gateway.handle(
            dict(
                version=1, request_id="test-drift", operation=operation, payload=payload
            )
        )

    def test_control_room_preserves_the_pinned_worker_and_outstanding_notice(self):
        _, run_id, _ = self.dispatch()
        self.decide(self.b)
        snapshot = ControlRoom(Database(self.database.path)).snapshot()
        run = next(row for row in snapshot["runs"] if row["id"] == run_id)
        self.assertEqual(run["source_revision"], self.a)
        self.assertEqual(run["baseline_drift"]["pending_count"], 1)
        self.assertEqual(run["baseline_drift"]["next"]["head"], self.b)
        self.assertEqual(snapshot["projects"][0]["admitted_baseline"]["head"], self.b)

    def test_exact_worker_receipt_survives_restart_and_never_restores_approval(self):
        plan, run_id, attempt = self.dispatch()
        initial = self.database.get_run(run_id)
        empty = {"next": None, "pending_count": 0, "latest": None}
        self.assertEqual(initial["baseline_drift"], empty)
        self.assertEqual(self.request(run_id)["result"]["baseline_drift"], empty)
        catalog = self.request(run_id, "gateway.catalog", catalog_version=1)
        operations = {op["operation"]: op for op in catalog["result"]["operations"]}
        self.assertEqual(set(operations), {"run.describe", "baseline.acknowledge"})
        contract = operations["baseline.acknowledge"]
        schema = contract["request_schema"]
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(set(schema["required"]), {"decision_sequence", "head", "tree"})
        self.assertEqual(set(schema["properties"]), set(schema["required"]))
        self.assertEqual(
            set(contract["result_schema"]["required"]),
            {"decision_sequence", "head", "tree", "attempt_id", "acknowledged_at"},
        )
        self.remote.observe(self.b)
        self.decide(self.b, "decline")
        self.decide(self.a)
        self.assertIsNone(self.database.get_run(run_id)["baseline_drift"]["next"])
        first = self.decide(self.b)
        notice = self.request(run_id)["result"]["baseline_drift"]["next"]
        self.assertEqual(notice["decision_sequence"], first["sequence"])
        self.assertEqual(notice["head"], self.b)
        self.assertEqual(notice["observation_sequence"], first["observation_sequence"])
        self.assertEqual(notice["decided_at"], first["decided_at"])
        self.assertIsNone(notice["acknowledged_at"])
        self.assertIsNone(notice["attempt_id"])
        self.assertEqual(notice["tree"], self.tree)
        self.assertEqual(notice["source_revision"], self.a)
        self.assertEqual(notice["context_version_id"], initial["context_version_id"])
        self.decide(self.b)
        second = self.decide(self.c)
        self.remote.git("update-ref", "-d", "refs/heads/main")
        gap = ControlPlane(Database(self.database_path)).observe_project(
            PROJECT, source=self.remote.source, baseline=self.a
        )
        self.assertEqual(gap["classification"], "unknown")
        self.assertIsNone(gap["remote"])
        self.assertEqual(gap["previous_remote"]["head"], self.c)
        self.remote.source.rename(self.root / "unavailable")
        self.assertEqual(self.current(plan)["admitted_baseline"]["head"], self.c)
        payload = dict(decision_sequence=first["sequence"], head=self.b, tree=self.tree)
        for key, value in (
            ("decision_sequence", True),
            ("decision_sequence", 0),
            ("decision_sequence", -1),
            ("decision_sequence", 1.0),
            ("tree", []),
            ("head", 1),
            ("decision_sequence", 1 << 63),
            ("head", self.c),
            ("tree", self.b),
            ("run_id", run_id),
            ("attempt_id", attempt["id"]),
        ):
            result = self.request(
                run_id, "baseline.acknowledge", **(payload | {key: value})
            )
            self.assertFalse(result["ok"], (key, value))
        pending = self.request(run_id)["result"]["baseline_drift"]
        self.assertEqual(pending["pending_count"], 2)
        self.assertEqual(pending["next"], notice)
        self.assertEqual(pending["latest"]["head"], self.c)
        ack = self.request(run_id, "baseline.acknowledge", **payload)
        self.assertTrue(ack["ok"], ack)
        self.assertEqual(ack["result"]["decision_sequence"], first["sequence"])
        self.assertEqual(ack["result"]["head"], self.b)
        self.assertEqual(ack["result"]["tree"], self.tree)
        self.assertTrue(ack["result"]["acknowledged_at"])
        self.assertEqual(ack["result"].get("attempt_id"), attempt["id"])
        self.assertEqual(self.request(run_id, "baseline.acknowledge", **payload), ack)
        restarted = Database(self.database_path)
        current = restarted.get_run(run_id)
        remaining = current["baseline_drift"]
        self.assertEqual(remaining["next"]["decision_sequence"], second["sequence"])
        self.assertEqual(remaining["pending_count"], 1)
        self.assertEqual(current["source_revision"], self.a)
        self.assertEqual(current["version"], initial["version"])
        self.assertEqual(restarted.get_run_attempt(attempt["id"]), attempt)
        self.assertFalse(self.current(plan)["approval_effective"])
        ack2 = self.request(
            run_id,
            "baseline.acknowledge",
            decision_sequence=second["sequence"],
            head=self.c,
            tree=self.tree,
        )
        self.assertTrue(ack2["ok"])
        final = restarted.get_run(run_id)["baseline_drift"]
        self.assertIsNone(final["next"])
        self.assertEqual(final["pending_count"], 0)
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(
                cli.main(
                    ["--db", str(self.database_path), "run", "baseline-notices", run_id]
                ),
                0,
            )
        rows = json.loads(output.getvalue())
        self.assertEqual(
            [row["decision_sequence"] for row in rows],
            [first["sequence"], second["sequence"]],
        )
        self.assertEqual(rows[0]["acknowledged_at"], ack["result"]["acknowledged_at"])
        self.assertEqual(rows[0]["attempt_id"], attempt["id"])
        self.assertEqual(
            restarted.baseline_notices(run_id, after=first["sequence"]), rows[1:]
        )
        self.assertEqual(
            restarted.baseline_notices(run_id, after=second["sequence"]), []
        )
        self.assertEqual(
            final["latest"]["acknowledged_at"], ack2["result"]["acknowledged_at"]
        )
        self.assertFalse(self.current(plan)["approval_effective"])

    def test_receipt_cannot_dispose_of_a_pending_owner_ruling(self):
        self.decide(self.a)
        _, _, held = self.drive_to_first_ruling()
        run_id = self.standalone()["id"]
        self.launch(self.prepare(run_id), self.a)
        moved = self.decide(self.b)
        receipt = self.request(
            run_id,
            "baseline.acknowledge",
            decision_sequence=moved["sequence"],
            head=self.b,
            tree=self.tree,
        )
        self.assertTrue(receipt["ok"], receipt)
        still_held = self.current(held)
        self.assertEqual(still_held["state"], "ruling_required")
        self.assertEqual(still_held["rulings"], held["rulings"])

    def open_question(self, run_id, attempt):
        return self.database.open_interaction(
            run_id,
            kind=InteractionKind.QUESTION,
            recipient_krab_identity_id=self.planner_identity["id"],
            request_item_id="itm_" + "5" * 32,
            expected_run_version=attempt["run_version"],
        )

    def test_replacement_replays_the_prior_receipt_but_signs_its_own(self):
        self.decide(self.a)
        run_id = self.standalone(session="ses_" + "4" * 32)["id"]
        first = self.launch(self.prepare(run_id), self.a)
        changed = self.decide(self.b)
        args = dict(decision_sequence=changed["sequence"], head=self.b, tree=self.tree)
        receipt = self.request(run_id, "baseline.acknowledge", **args)
        self.assertEqual(receipt["result"]["attempt_id"], first["id"])

        question = self.open_question(run_id, first)
        self.finish_attempt(first, workspace_name="parked")
        # Returning to A permits this standalone run to resume its pinned
        # source. No workflow approval is involved.
        returned = self.decide(self.a)
        self.database.answer_interaction(
            question["id"], response_item_id="itm_" + "6" * 32, expected_version=1
        )
        queued = self.database.get_run(run_id)
        self.assertEqual(queued["state"], "queued")
        claimed = self.prepare(run_id, version=queued["version"])
        checkpoint = claimed["recovery_checkpoint"]
        self.assertEqual(checkpoint["source_attempt_id"], first["id"])
        replacement = self.root / "replacement"
        replacement.mkdir()
        (replacement / "README.md").write_text("unchanged\n", encoding="utf-8")
        self.results.apply(
            first["id"], replacement, expected_digest=checkpoint["content_sha256"]
        )
        self.database.record_recovery_checkpoint_application(
            claimed["id"], owner_id="planning-director"
        )
        second = self.launch(claimed, self.a)
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.request(run_id, "baseline.acknowledge", **args), receipt)
        latest = self.request(
            run_id,
            "baseline.acknowledge",
            decision_sequence=returned["sequence"],
            head=self.a,
            tree=self.tree,
        )
        self.assertEqual(latest["result"]["attempt_id"], second["id"])
        self.assertEqual(
            [n["attempt_id"] for n in self.database.baseline_notices(run_id)],
            [first["id"], second["id"]],
        )

    def test_parked_run_cannot_acknowledge_even_with_a_running_attempt(self):
        self.decide(self.a)
        run_id = self.standalone(session="ses_" + "4" * 32)["id"]
        attempt = self.launch(self.prepare(run_id), self.a)
        self.open_question(run_id, attempt)

        moved = self.decide(self.b)
        self.assertEqual(self.database.get_run(run_id)["state"], "waiting_for_input")
        self.assertEqual(
            self.database.get_run_attempt(attempt["id"])["state"], "running"
        )
        denied = self.request(
            run_id,
            "baseline.acknowledge",
            decision_sequence=moved["sequence"],
            head=self.b,
            tree=self.tree,
        )
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error"]["code"], "conflict")
        drift = self.database.get_run(run_id)["baseline_drift"]
        self.assertEqual(drift["pending_count"], 1)
        self.assertIsNone(drift["latest"]["acknowledged_at"])

    def test_manual_state_change_has_no_worker_to_acknowledge(self):
        self.decide(self.a)
        self.assert_no_manual_receipt(self.standalone()["id"])

    def test_manual_restart_cannot_sign_as_a_finished_attempt(self):
        self.decide(self.a)
        run_id = self.standalone(session="ses_" + "4" * 32)["id"]
        first = self.launch(self.prepare(run_id), self.a)
        question = self.open_question(run_id, first)
        self.finish_attempt(first, workspace_name="finished")
        self.database.answer_interaction(
            question["id"], response_item_id="itm_" + "6" * 32, expected_version=1
        )
        self.assertNotEqual(
            self.database.get_run_attempt(first["id"])["state"], "running"
        )
        self.assert_no_manual_receipt(run_id)

    def assert_no_manual_receipt(self, run_id):
        queued = self.database.get_run(run_id)
        self.assertEqual(queued["state"], "queued")
        for version, target in enumerate(
            (RunState.PREPARING, RunState.RUNNING), queued["version"]
        ):
            self.database.transition_run(
                run_id, target=target, expected_version=version
            )
        moved = self.decide(self.b)
        denied = self.request(
            run_id,
            "baseline.acknowledge",
            decision_sequence=moved["sequence"],
            head=self.b,
            tree=self.tree,
        )
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error"]["code"], "conflict")
        self.assertEqual(
            self.database.get_run(run_id)["baseline_drift"]["pending_count"], 1
        )

    def test_acknowledgement_is_scoped_to_running_work_and_granted_gateway(self):
        _, run_id, attempt = self.dispatch()
        moved = self.decide(self.b)
        args = dict(decision_sequence=moved["sequence"], head=self.b, tree=self.tree)
        forbidden = self.gateway(run_id).handle(
            dict(
                version=1,
                request_id="test-denied",
                operation="baseline.acknowledge",
                payload=args,
            )
        )
        self.assertEqual(forbidden["error"]["code"], "forbidden")
        other = self.standalone(self.b)
        self.launch(self.prepare(other["id"]), self.b)
        self.assertEqual(
            self.request(other["id"], "baseline.acknowledge", **args)["error"]["code"],
            "conflict",
        )
        self.finish_attempt(attempt, workspace_name="finished-before-ack")
        late = self.request(run_id, "baseline.acknowledge", **args)
        self.assertEqual(late["error"]["code"], "conflict")
        self.decide(self.c)
        closed = self.database.get_run(run_id)
        self.assertEqual(closed["state"], "succeeded")
        self.assertEqual(closed["baseline_drift"]["pending_count"], 1)
        self.assertEqual(closed["baseline_drift"]["latest"]["head"], self.b)
        self.assertEqual(
            self.database.get_run(other["id"])["baseline_drift"]["next"]["head"], self.c
        )

    def test_admission_and_notification_commit_together(self):
        plan, run_id, _ = self.dispatch()
        with (
            mock.patch.object(
                self.database,
                "_connection",
                side_effect=lambda *args: fail_after_statement(
                    self.database, "INSERT INTO baseline_notices"
                ),
            ),
            self.assertRaisesRegex(RuntimeError, "injected failure"),
        ):
            self.decide(self.b)
        restarted = Database(self.database_path)
        self.assertEqual(restarted.baseline_anchor(self.project["id"])["head"], self.a)
        self.assertIsNone(restarted.get_run(run_id)["baseline_drift"]["latest"])
        self.assertTrue(self.current(plan)["approval_effective"])
        self.decide(self.b)
        self.assertEqual(
            restarted.get_run(run_id)["baseline_drift"]["pending_count"], 1
        )

    def test_upgrade_from_67_shows_existing_mismatch_once_and_never_invents_receipt(
        self,
    ):
        self.decide(self.a)
        plan = self.approved()
        run = self.create_producer(self.start())
        self.launch(self.prepare(run["id"]), self.a)
        queued = self.standalone()["id"]
        preparing = self.standalone()["id"]
        self.prepare(preparing)
        waiting = self.standalone(session="ses_" + "4" * 32)["id"]
        self.open_question(waiting, self.launch(self.prepare(waiting), self.a))
        change = self.decide(self.b)
        matching = self.standalone()["id"]
        self.launch(self.prepare(matching), self.b)
        self.decide(self.c, "decline")
        restarted = upgrade_from_67(self.database)
        self.assertEqual(restarted.initialize()["schema_version"], 69)
        for unaffected in (matching, queued, preparing):
            self.assertEqual(restarted.baseline_notices(unaffected), [])
        for affected in (run["id"], waiting):
            current = restarted.get_run(affected)
            self.assertEqual(current["source_revision"], self.a)
            history = restarted.baseline_notices(affected)
            self.assertEqual(len(history), 1)
            notice = history[0]
            self.assertEqual(notice["decision_sequence"], change["sequence"])
            self.assertEqual(notice["head"], self.b)
            self.assertIsNone(notice["acknowledged_at"])
            self.assertEqual(current["baseline_drift"]["pending_count"], 1)
        self.assertFalse(self.current(plan)["approval_effective"])

    def test_waiting_run_has_a_durable_obligation_and_cannot_resume_on_an_old_pin(self):
        self.decide(self.a)
        run_id = self.standalone(self.a)["id"]
        for version, target in enumerate(
            (RunState.PREPARING, RunState.RUNNING, RunState.WAITING_FOR_INPUT), 1
        ):
            self.database.transition_run(
                run_id, target=target, expected_version=version
            )
        changed = self.decide(self.b)
        pending = self.database.get_run(run_id)["baseline_drift"]
        self.assertEqual(pending["pending_count"], 1)
        self.assertEqual(pending["next"]["decision_sequence"], changed["sequence"])
        with self.assertRaisesRegex(ConflictError, "baseline"):
            self.database.transition_run(
                run_id, target=RunState.QUEUED, expected_version=4
            )

    def test_matching_admission_does_not_restore_an_inactive_planner(self):
        self.decide(self.a)
        plan = self.approved()
        with closing(self.database.connect()) as db, db:
            db.execute("UPDATE agent_profiles SET active=0 WHERE name='Planner'")
        self.decide(self.a)
        stale = Database(self.database_path).get_work_planning_selection(plan["id"])
        self.assertEqual(stale["stale_reasons"], ["planner_profile"])
        self.assertFalse(stale["approval_effective"])
        with self.assertRaisesRegex(ConflictError, "planner profile"):
            self.start()

    def test_matching_admission_cannot_authorize_work_after_thread_completion(self):
        self.decide(self.a)
        _, planned = self.drive_to_planned()
        run = self.standalone()
        attempt = self.launch(self.prepare(run["id"]), self.a)
        self.database.append_work_log(
            run["id"],
            test_work_memory.log_entry("Delivered independently", kind="outcome"),
            idempotency_key="independent-outcome",
        )
        self.finish_attempt(attempt, workspace_name="delivered")
        thread = self.database.get_work_item(self.work_item["id"])["work_thread"]
        self.control.complete_work_item(
            self.work_item["id"],
            completed_by_handle="operator",
            expected_thread_version=thread["version"],
        )
        self.decide(self.a)
        self.assertEqual(self.current(planned)["stale_reasons"], ["work_thread"])
        with self.assertRaisesRegex(ConflictError, "work thread"):
            self.approve(planned)

    def test_first_notice_and_storage_sequence_limits(self):
        # The first admission can disagree with a worker already in flight.
        run_id = self.standalone(self.a)["id"]
        attempt = self.launch(self.prepare(run_id), self.a)
        first = self.decide(self.b)
        self.assertEqual(first["sequence"], 1)
        (notice,) = self.database.baseline_notices(run_id)
        self.assertEqual(notice["decision_sequence"], 1)
        last = (1 << 63) - 1
        self.assertEqual(self.database.baseline_notices(run_id, after=last), [])

        def acknowledge(**changes):
            fields = dict(decision_sequence=1, head=self.b, tree=self.tree)
            return self.database.acknowledge_baseline(run_id, **(fields | changes))

        for value in (False, True, 1.0, "1", 0, -1, last + 1):
            with self.subTest(sequence=value), self.assertRaises(ValidationError):
                acknowledge(decision_sequence=value)
        for field in ("head", "tree"):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                acknowledge(**{field: None})
        with self.assertRaises(ConflictError):
            acknowledge(decision_sequence=last)
        self.assertEqual(self.database.baseline_notices(run_id), [notice])
        self.assertEqual(acknowledge()["attempt_id"], attempt["id"])

    def test_history_pages_keep_the_first_hundred_and_resume_after_the_cursor(self):
        self.decide(self.a)
        run = self.standalone()
        self.launch(self.prepare(run["id"]), self.a)
        first = self.decide(self.b)
        sequences = [first["sequence"]]
        # Exercise the real history query and cursor. Reuse one Git comparison
        # to seed volume here. Admission and delivery are tested separately.
        with closing(self.database.connect()) as db, db:
            for _ in range(100):
                decision = db.execute(
                    "INSERT INTO baseline_decisions "
                    "(project_id, observation_sequence, recorded_by, "
                    "authority_version, decision, preview_json, decided_at) "
                    "SELECT project_id, observation_sequence, recorded_by, "
                    "authority_version, decision, preview_json, decided_at "
                    "FROM baseline_decisions "
                    "WHERE sequence=? RETURNING sequence",
                    (first["sequence"],),
                ).fetchone()[0]
                db.execute(
                    "INSERT INTO baseline_notices "
                    "(run_id, decision_sequence, source_revision) VALUES (?, ?, ?)",
                    (run["id"], decision, self.a),
                )
                sequences.append(decision)

        def page(after):
            return [
                row["decision_sequence"]
                for row in self.database.baseline_notices(run["id"], after=after)
            ]

        initial = page(0)
        self.assertEqual(initial, sequences[:100])
        remaining = page(initial[-1])
        self.assertEqual(remaining, sequences[100:])
        self.assertEqual(page(remaining[-1]), [])

    def test_notice_history_is_private_to_a_run_and_append_only(self):
        _, run_id, _ = self.dispatch()
        moved = self.decide(self.b)
        self.assertEqual(
            self.database.baseline_notices(run_id)[0]["decision_sequence"],
            moved["sequence"],
        )
        with self.assertRaises(NotFoundError):
            self.database.baseline_notices("missing")
        for bad in (-1, True, "1", 2**63):
            with self.subTest(after=bad), self.assertRaises(ValidationError):
                self.database.baseline_notices(run_id, after=bad)
        ack = self.request(
            run_id,
            "baseline.acknowledge",
            decision_sequence=moved["sequence"],
            head=self.b,
            tree=self.tree,
        )
        self.assertTrue(ack["ok"])
        with closing(self.database.connect()) as db:
            for stmt in (
                "DELETE FROM baseline_notices",
                "UPDATE baseline_notices SET run_id=run_id",
                "DELETE FROM baseline_acknowledgements",
                "UPDATE baseline_acknowledgements SET run_id=run_id",
            ):
                with (
                    self.subTest(stmt=stmt),
                    self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"),
                ):
                    db.execute(stmt)
