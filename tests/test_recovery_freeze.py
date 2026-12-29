"""Reversible, generation-bound preparation for disaster recovery."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from unittest.mock import patch

from magic_glass_box.db import ConcurrentUpdateError, ConflictError, Database
from magic_glass_box.domain import ProjectContext, ValidationError
from magic_glass_box.service import ControlPlane
from tests.test_project_recovery import RecoveryFixture
from tests.test_recovery_review import dump


class FreezeTests(RecoveryFixture):
    def setUp(self):
        super().setUp()
        self.admit()
        self.advance()
        self.lose_commit()
        self.grant()
        self.args = dict(
            source=self.source,
            observation=self.current["sequence"],
            generation=1,
            recorded_by="operator",
            reason="Mirror rebuilt",
            restoration_attempts="Archive did not contain the old commit",
            work_page="first",
        )

    def review(self):
        return self.preview(work_page="first")["review"]["reconciliation_sha256"]

    def freeze(self, digest, **kwargs):
        return self.service.freeze_project_recovery(
            "sample", reconciliation_sha256=digest, **(self.args | kwargs)
        )

    def status(self, **kwargs):
        return Database(self.db.path).recovery_status(
            "sample", **({"generation": 1, "recorded_by": "operator"} | kwargs)
        )

    def abandon(self, **kwargs):
        args = dict(
            generation=1,
            expected_version=1,
            recorded_by="operator",
            reason="History restored",
        )
        return self.db.abandon_project_recovery("sample", **(args | kwargs))

    def test_freeze_and_explicit_abandon_survive_restart_without_reusing_a_review(self):
        self.assertFalse(self.status()["frozen"])
        self.assertEqual(self.status()["version"], 0)
        digest = self.review()
        result = self.freeze(digest)
        self.assertTrue(result["frozen"])
        self.assertEqual(result["project_id"], self.project["id"])
        self.assertEqual(result["generation"], 1)
        self.assertEqual(result["version"], 1)
        self.assertEqual(result["reconciliation_sha256"], digest)
        self.assertEqual(result["recorded_by"], self.user)
        self.assertEqual(result["authority_version"], 1)
        self.assertEqual(result["preview"]["proposed"], self.current["remote"])
        self.assertEqual(result["preview"]["prior"]["revision"], self.first["remote"])
        self.assertEqual(
            result["preview"]["restoration_attempts"], self.args["restoration_attempts"]
        )
        self.assertTrue(result["recorded_at"])
        self.assertEqual(self.status(), result | {"settlement": {}})
        self.assertEqual(self.db.project_baseline("sample")["admitted"], self.admitted)
        with self.assertRaisesRegex(ConflictError, "already frozen"):
            self.freeze(self.review())
        with self.assertRaises(ConcurrentUpdateError):
            self.abandon(expected_version=2)
        self.assertEqual(self.status(), result | {"settlement": {}})
        released = self.abandon()
        self.assertEqual(released, self.status())
        self.assertFalse(released["frozen"])
        self.assertEqual(released["version"], 2)
        self.assertEqual(released["reason"], "History restored")
        with self.assertRaises(ConcurrentUpdateError):
            self.freeze(digest)
        with self.assertRaises(ConflictError):
            self.abandon(expected_version=2)
        self.assertEqual(self.freeze(self.review())["version"], 3)
        with self.assertRaises(ConcurrentUpdateError):
            self.abandon()
        with closing(self.db.connect()) as db:
            self.assertEqual(
                [
                    tuple(r)
                    for r in db.execute(
                        "SELECT version,frozen FROM project_recovery_events "
                        "ORDER BY version"
                    )
                ],
                [(1, 1), (2, 0), (3, 1)],
            )
            for stmt in (
                "DELETE FROM project_recovery_events",
                "UPDATE project_recovery_events SET reason='changed'",
            ):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
                    db.execute(stmt)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_cannot_substitute_inspection_for_complete_work_or_change_proposal(self):
        view = self.preview()
        digest = self.review()
        before = dump(self.db)
        for value in (None, True, " ", "z" * 64, "c" * 63):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                self.freeze(value)
        for value, overrides in (
            (view["recovery_preview_sha256"], {}),
            ("0" * 64, {}),
            (digest, {"reason": "Other"}),
            (digest, {"restoration_attempts": "Another"}),
        ):
            with (
                self.subTest(overrides=overrides),
                self.assertRaises(ConcurrentUpdateError),
            ):
                self.freeze(value, **overrides)
        self.point(self.fork)
        with self.assertRaisesRegex(ConflictError, "branch changed"):
            self.freeze(digest)
        self.assertEqual(before, dump(self.db))

    def test_complete_last_page_and_final_locked_recheck(self):
        from magic_glass_box import recovery_review
        from magic_glass_box.storage import project_recovery
        from tests.test_recovery_review import ReviewTests

        ReviewTests.item(self, 1)
        with patch.object(recovery_review, "PAGE_RECORDS", 2):
            page = self.preview(work_page="first")["review"]
            self.assertIsNotNone(page["page"]["next"])
            while page["page"]["next"]:
                token = page["page"]["next"]
                page = self.preview(work_page=token)["review"]
            digest = page["reconciliation_sha256"]
            with self.assertRaisesRegex(ConflictError, "finish"):
                self.freeze(digest)
            original = project_recovery.review_page

            def changed(*args, **kwargs):
                rendered = original(*args, **kwargs)
                ReviewTests.item(self, 2)
                return rendered

            with (
                patch.object(project_recovery, "review_page", changed),
                self.assertRaises(ConcurrentUpdateError),
            ):
                self.freeze(digest, work_page=token)
            self.assertFalse(self.status()["frozen"])
            with self.assertRaises(ConcurrentUpdateError):
                self.freeze(digest, work_page=token)
            page = self.preview(work_page="first")["review"]
            while page["page"]["next"]:
                token = page["page"]["next"]
                page = self.preview(work_page=token)["review"]
            self.assertTrue(
                self.freeze(page["reconciliation_sha256"], work_page=token)["frozen"]
            )

    def test_authority_is_current_and_generation_bound_in_both_directions(self):
        digest = self.review()
        self.grant(version=1, enabled=False)
        for call in (self.status, lambda: self.freeze(digest), self.abandon):
            with self.assertRaisesRegex(ConflictError, "recovery authority"):
                call()
        self.grant(version=2)
        with self.assertRaises(ConcurrentUpdateError):
            self.freeze(digest)
        with self.assertRaises(ConcurrentUpdateError):
            self.freeze(digest, generation=2)
        self.freeze(self.review())
        self.grant(version=3, enabled=False)
        with self.assertRaisesRegex(ConflictError, "recovery authority"):
            self.abandon()
        self.grant(version=4)
        for call in (self.status, self.abandon):
            with self.assertRaises(ConcurrentUpdateError):
                call(generation=2)
        for args in (
            {"expected_version": True},
            {"expected_version": 0},
            {"expected_version": 2**63},
            {"reason": " \t"},
            {"reason": "x" * 2049},
        ):
            with self.subTest(args=args), self.assertRaises(ValidationError):
                self.abandon(**args)
        self.assertTrue(self.status()["frozen"])
        self.assertEqual(self.abandon()["authority_version"], 5)

    def test_cli_requires_explicit_action_and_abandon_works_without_git(self):
        identity = ("--generation", "1", "--recorded-by", "operator")
        result = self.command(
            "recovery-freeze",
            *identity,
            "--source",
            str(self.source),
            "--observation",
            str(self.current["sequence"]),
            "--reason",
            self.args["reason"],
            "--restoration-attempts",
            self.args["restoration_attempts"],
            "--work-page",
            "first",
            "--reconciliation-sha256",
            self.review(),
        )
        self.source.rename(self.root / "offline")
        self.assertTrue(result["frozen"])
        self.assertEqual(
            result | {"settlement": {}}, self.command("recovery-status", *identity)
        )
        self.assertFalse(
            self.command(
                "recovery-abandon",
                *identity,
                "--expected-version",
                "1",
                "--reason",
                "Unable to recover",
            )["frozen"]
        )

    def test_migration_of_real_v62_preserves_grant_and_starts_unfrozen(self):
        before = self.db.recovery_authority("sample", "operator")
        with closing(self.db.connect()) as db:
            db.executescript("""
                DROP VIEW IF EXISTS frozen_projects;
                DROP TABLE IF EXISTS project_recovery_events;
                PRAGMA user_version=62;
            """)
        self.assertEqual(self.db.initialize()["schema_version"], 63)
        self.assertEqual(self.db.recovery_authority("sample", "operator"), before)
        self.assertFalse(self.status()["frozen"])
        self.assertEqual(self.freeze(self.review())["authority_version"], 1)

    def test_ordinary_admission_cannot_move_the_baseline_behind_a_freeze(self):
        self.freeze(self.review())
        self.saved.rename(self.original)
        args = dict(
            source=self.source,
            recorded_by="operator",
            observation=self.current["sequence"],
        )
        preview = self.service.preview_baseline("sample", **args)
        with self.assertRaisesRegex(ConflictError, "frozen for recovery"):
            self.service.decide_baseline(
                "sample",
                **args,
                decision="admit",
                preview_sha256=preview["preview_sha256"],
            )
        self.assertEqual(self.db.project_baseline("sample")["admitted"], self.admitted)
        self.abandon()
        self.service.decide_baseline(
            "sample", **args, decision="admit", preview_sha256=preview["preview_sha256"]
        )

    def test_inventory_growth_cannot_hide_the_freeze_or_prevent_abandonment(self):
        from magic_glass_box.storage import recovery_records

        self.freeze(self.review())
        with patch.object(recovery_records, "MAX_RECORDS", 1):
            status = self.status()
            self.assertTrue(status["frozen"])
            self.assertIsNone(status["settlement"])
            self.assertFalse(self.abandon(expected_version=status["version"])["frozen"])

    def test_required_final_page_and_recheck_of_the_proposed_tip(self):
        digest = self.review()
        with self.assertRaises(ValidationError):
            self.freeze(digest, work_page=None)
        from magic_glass_box.storage import project_recovery

        original = project_recovery.review_page

        def move_ref(*args, **kwargs):
            view = original(*args, **kwargs)
            self.point(self.fork)
            return view

        with (
            patch.object(project_recovery, "review_page", move_ref),
            self.assertRaises(ConflictError),
        ):
            self.freeze(digest)
        self.assertFalse(self.status()["frozen"])


class FreezeWorkTests(RecoveryFixture):
    def fixture(self, cls):
        t = cls()
        self.addCleanup(t.doCleanups)
        t.setUp()
        return t

    def pause(self, t, project):
        self.db = t.database
        self.service = ControlPlane(self.db)
        self.grant(project=project)
        self.db.set_baseline_authority(
            project,
            user_handle="operator",
            enabled=True,
            changed_by="operator",
            expected_version=0,
        )
        args = dict(
            source=self.source,
            recorded_by="operator",
            observation=self.observe(project=project)["sequence"],
        )
        view = self.service.preview_baseline(project, **args)
        self.service.decide_baseline(
            project, **args, decision="admit", preview_sha256=view["preview_sha256"]
        )
        new = self.commit("independent")
        self.point(new)
        args.update(
            observation=self.observe(new, project)["sequence"],
            generation=1,
            reason="Mirror rebuilt",
            restoration_attempts="Archive unavailable",
            work_page="first",
        )
        self.lose_commit()
        while True:
            review = self.service.preview_project_recovery(project, **args)["review"]
            if not review["page"]["next"]:
                break
            args["work_page"] = review["page"]["next"]
        self.service.freeze_project_recovery(
            project, **args, reconciliation_sha256=review["reconciliation_sha256"]
        )
        self.db = Database(self.db.path)
        self.key = project

    def settlement(self):
        return self.db.recovery_status(self.key, generation=1, recorded_by="operator")[
            "settlement"
        ]

    def release(self):
        self.db.abandon_project_recovery(
            self.key,
            generation=1,
            recorded_by="operator",
            expected_version=1,
            reason="Stay on existing project",
        )

    def blocked(self):
        return self.assertRaisesRegex(ConflictError, "frozen for recovery")

    def test_live_worker_keeps_pin_and_can_finish_but_prepared_launch_cannot_start(
        self,
    ):
        from magic_glass_box.domain import RunState
        from tests.test_supervision import SupervisionDatabaseTests

        t = self.fixture(SupervisionDatabaseTests)
        db = t.database
        queued, preparing, running, manual, extra = [t.create_run() for _ in range(5)]

        def prepare(run):
            return db.begin_run_attempt(
                run["id"],
                owner_id="runner",
                runtime_adapter="command",
                expected_run_version=run["version"],
            )

        def launch(prepared):
            return db.start_run_attempt(
                prepared["id"],
                owner_id="runner",
                expected_attempt_version=prepared["version"],
                expected_run_version=prepared["run_version"],
                source_revision=self.base,
                container_id="c" * 64,
                container_name="pinned",
                image_id="sha256:" + "e" * 64,
            )

        active = launch(prepare(running))
        pending = prepare(preparing)
        orphan = db.transition_run(
            manual["id"], target=RunState.PREPARING, expected_version=manual["version"]
        )
        self.pause(t, "box-project")
        before = dump(db)
        for name, action in (
            ("new", t.create_run),
            ("prepare", lambda: prepare(queued)),
            ("launch", lambda: launch(pending)),
            (
                "manual prepare",
                lambda: db.transition_run(
                    extra["id"],
                    target=RunState.PREPARING,
                    expected_version=extra["version"],
                ),
            ),
            (
                "manual start",
                lambda: db.transition_run(
                    manual["id"],
                    target=RunState.RUNNING,
                    expected_version=orphan["version"],
                    source_revision=self.base,
                ),
            ),
        ):
            with self.subTest(name=name), self.blocked():
                action()
        self.assertEqual(dump(db), before)
        self.assertEqual(self.settlement()["active_attempts"], 2)
        db.renew_run_attempt_lease(active["id"], owner_id="runner")
        from magic_glass_box.results import ResultManifest

        db.record_attempt_result(
            active["id"], ResultManifest(1, active["id"], self.base, ())
        )
        db.complete_run_attempt(
            active["id"],
            owner_id="runner",
            expected_attempt_version=active["version"],
            exit_code=0,
            image_id="sha256:" + "e" * 64,
        )
        self.assertEqual(self.settlement()["active_attempts"], 1)
        self.assertEqual(db.get_run(running["id"])["state"], "succeeded")
        self.assertEqual(db.get_run_attempt(active["id"])["source_revision"], self.base)
        self.assertEqual(db.get_run(running["id"])["source_revision"], self.base)
        cancelled = db.request_run_cancellation(
            queued["id"],
            requested_by=t.user["id"],
            expected_run_version=queued["version"],
            reason="Retire old work",
        )
        with self.blocked():
            db.retry_run(
                queued["id"],
                requested_by=t.user["id"],
                expected_run_version=cancelled["version"],
            )
        self.release()
        self.assertEqual(launch(pending)["state"], "running")

    def test_supervisor_holds_starts_without_spending_retries_but_reconciles(
        self,
    ):
        from magic_glass_box.domain import RunState
        from tests.test_supervision import SupervisionDatabaseTests

        t = self.fixture(SupervisionDatabaseTests)
        db = t.database
        t.create_run(t.automatic_policy())
        (scheduled,) = db.enqueue_supervisor_actions()
        t.create_run(t.automatic_policy())
        orphan = t.create_run()
        db.transition_run(
            orphan["id"], target=RunState.PREPARING, expected_version=orphan["version"]
        )
        self.pause(t, "box-project")
        self.assertEqual(
            [a["kind"] for a in self.db.enqueue_supervisor_actions()], ["run.reconcile"]
        )
        action = self.db.claim_supervisor_action(owner_id="runner")
        self.assertEqual(action["kind"], "run.reconcile")
        self.assertEqual(self.settlement()["claimed_actions"], 1)
        self.assertIsNone(self.db.claim_supervisor_action(owner_id="runner"))
        self.assertEqual(self.db.get_supervisor_action(scheduled["id"]), scheduled)
        self.release()
        self.assertEqual(
            self.db.claim_supervisor_action(owner_id="runner")["id"], scheduled["id"]
        )

    def test_new_project_dispatch_and_retries_stop_but_uncertain_calls_can_reconcile(
        self,
    ):
        from tests import test_project_capability_bindings as bindings

        t = self.fixture(bindings.ProjectCapabilityBindingTests)
        db = t.database
        binding = t.bind()

        def create():
            return db.create_service_operation(
                spec=bindings.operation_spec(connector_name="primary-sidecar"),
                created_by=t.user["id"],
                project_capability_binding_id=binding["id"],
            )

        def start(op, phase="invoke"):
            return db.begin_service_operation_attempt(
                op["id"],
                phase=phase,
                owner_id="runner",
                expected_version=op["version"],
                lease_seconds=30,
            )

        op = create()
        dispatch = start(op)
        self.pause(t, "demo-project")
        db.fail_service_operation_attempt(
            dispatch["attempt"]["id"],
            owner_id="runner",
            expected_operation_version=dispatch["operation"]["version"],
            outcome="ambiguous",
            error_code="response_lost",
        )
        current = db.get_service_operation(op["id"])
        self.assertEqual(current["state"], "uncertain")
        self.assertEqual(self.settlement(), {"unsettled_effects": 1})
        with self.assertRaises(ConflictError):
            start(current)
        self.assertEqual(start(current, "reconcile")["attempt"]["phase"], "reconcile")
        self.assertEqual(self.settlement(), {"unsettled_effects": 1})

    def test_bound_operation_cannot_be_issued_or_invoked_by_id_during_freeze(self):
        from tests import test_project_capability_bindings as bindings

        t = self.fixture(bindings.ProjectCapabilityBindingTests)
        db = t.database
        binding = t.bind()

        def create(key="first-action"):
            return db.create_service_operation(
                spec=bindings.operation_spec(
                    connector_name="primary-sidecar", idempotency_key=key
                ),
                created_by=t.user["id"],
                project_capability_binding_id=binding["id"],
            )

        op = create()
        self.pause(t, "demo-project")
        before = dump(db)
        with self.subTest(operation="dispatch"), self.blocked():
            db.begin_service_operation_attempt(
                op["id"],
                phase="invoke",
                owner_id="runner",
                expected_version=op["version"],
                lease_seconds=30,
            )
        with self.subTest(operation="issue"), self.blocked():
            create("next-action")
        self.assertEqual(dump(db), before)
        self.release()
        self.assertEqual(
            db.begin_service_operation_attempt(
                op["id"],
                phase="invoke",
                owner_id="runner",
                expected_version=op["version"],
                lease_seconds=30,
            )["attempt"]["phase"],
            "invoke",
        )

    def test_freeze_between_claim_and_manual_or_provider_publication(self):
        from tests.test_integration_queue import ProviderLandingLedgerTests

        t = self.fixture(ProviderLandingLedgerTests)
        db = t.database
        t._landing_provider()
        queue = db.enqueue_integration(
            t._policy(t.candidate_a)["id"], created_by=t.user["id"]
        )
        claimed = db.claim_integration_item(
            queue["id"],
            owner_id="runner",
            expected_version=queue["version"],
            lease_seconds=60,
        )
        self.pause(t, "project")
        before = dump(db)
        args = dict(
            owner_id="runner",
            expected_version=claimed["version"],
            issued_by=t.user["id"],
        )
        with self.subTest(authority="manual"), self.blocked():
            db.issue_landing_plan(
                queue["id"],
                candidate_repository=t.root / "repository.git",
                remote="origin",
                **args,
            )
        with self.subTest(authority="provider"), self.blocked():
            db.issue_provider_landing(
                queue["id"],
                resource_id="42",
                parameters={
                    "assurance": "head_enforced",
                    "integration_ref": "refs/heads/main",
                    "merge_method": "squash",
                },
                **args,
            )
        self.assertEqual(before, dump(db))

    def test_existing_nonce_can_settle_but_cannot_be_reissued(self):
        from tests.test_integration_queue import (
            IntegrationLedgerTests,
            LandingPlan,
            LandingReceiptRequest,
        )

        t = self.fixture(IntegrationLedgerTests)
        db = t.database
        queue = db.enqueue_integration(
            t._policy(t.candidate_a)["id"], created_by=t.user["id"]
        )
        claimed = db.claim_integration_item(
            queue["id"],
            owner_id="runner",
            expected_version=queue["version"],
            lease_seconds=60,
        )
        issued = db.issue_landing_plan(
            queue["id"],
            candidate_repository=t.root / "repository.git",
            remote="origin",
            owner_id="runner",
            expected_version=claimed["version"],
            issued_by=t.user["id"],
        )
        plan = LandingPlan.from_mapping(issued["plan"])
        self.pause(t, "project")
        with self.blocked():
            db.reissue_landing_plan_nonce(
                issued["id"], expected_generation=1, reissued_by=t.user["id"]
            )
        request = LandingReceiptRequest.from_mapping(
            {
                "schema_version": 1,
                "plan_id": issued["id"],
                "request_sha256": plan.digest,
                "nonce": issued["nonce"],
                "outcome": "landed",
                "observed_revision": plan.head_revision,
            }
        )
        self.assertEqual(self.settlement()["unsettled_effects"], 1)
        receipt = db.record_landing_receipt(request, recorded_by=t.user["id"])
        self.assertNotIn("unsettled_effects", self.settlement())
        self.assertEqual(receipt["receipt"]["observed_revision"], plan.head_revision)
        self.assertEqual(db.get_integration_queue_item(queue["id"])["state"], "landed")

    def test_freeze_before_claim(self):
        from tests.test_integration_queue import IntegrationLedgerTests

        t = self.fixture(IntegrationLedgerTests)
        queue = t.database.enqueue_integration(
            t._policy(t.candidate_a)["id"], created_by=t.user["id"]
        )
        self.pause(t, "project")
        with self.blocked():
            self.db.claim_integration_item(
                queue["id"],
                owner_id="runner",
                expected_version=queue["version"],
                lease_seconds=60,
            )

    def test_planning_selection(self):
        from tests.test_workflow_plan_admission import WorkflowPlanAdmissionTests

        t = self.fixture(WorkflowPlanAdmissionTests)
        self.pause(t, "planning-execution")
        with self.blocked():
            t.select()

    def test_approved_plan(self):
        from tests.test_workflow_plan_admission import WorkflowPlanAdmissionTests

        t = self.fixture(WorkflowPlanAdmissionTests)
        t.approved()
        self.pause(t, "planning-execution")
        with self.blocked():
            t.start()

    def test_discovery(self):
        from tests.test_discovery_execution import DiscoveryExecutionStorageTests

        t = self.fixture(DiscoveryExecutionStorageTests)
        self.pause(t, "discovery-project")
        with self.blocked():
            t.start()

    def test_advisory(self):
        from tests.test_advisory_execution import AdvisoryExecutionStorageTests

        t = self.fixture(AdvisoryExecutionStorageTests)
        self.pause(t, "advisory-execution")
        with self.blocked():
            t.start()

    def test_frozen_project_does_not_starve_another_project(self):
        from magic_glass_box.domain import WorkItemEnvelope
        from tests.test_supervision import SupervisionDatabaseTests

        t = self.fixture(SupervisionDatabaseTests)
        db = t.database
        t.create_run(t.automatic_policy())
        self.pause(t, "box-project")
        project = db.get_project("box-project")
        db.create_project(
            instance_id=project["krab_instance_id"],
            krab_project_id="prj_" + "9" * 32,
            krab_project_key="other",
            display_name="Other",
            context=ProjectContext(purpose="Other"),
            created_by=t.user["id"],
        )
        item = db.import_work_item(
            project_key="other",
            imported_by=t.user["id"],
            envelope=WorkItemEnvelope.from_mapping(
                {
                    "schema_version": 1,
                    "source": "manual",
                    "external_id": "other-1",
                    "title": "Other task",
                    "brief": "Keep running",
                    "source_updated_at": "2026-10-12T12:00:00Z",
                }
            ),
        )
        other = db.create_run(
            project_key="other",
            profile_name="Worker",
            work_item_id=item["id"],
            requested_by=t.user["id"],
            supervision_policy=t.automatic_policy(),
        )
        (action,) = db.enqueue_supervisor_actions(max_candidates=8)
        self.assertEqual(action["run_id"], other["id"])
        self.assertEqual(
            db.claim_supervisor_action(owner_id="runner")["id"], action["id"]
        )
        self.assertEqual(
            db.begin_run_attempt(
                other["id"],
                owner_id="runner",
                runtime_adapter="command",
                expected_run_version=other["version"],
            )["state"],
            "preparing",
        )

    def test_paused_quota_recovery_stays_paused_after_eligibility(self):
        from magic_glass_box.provider import ProviderRateLimitError
        from tests.test_inference_dispatch_service import InferenceDispatchServiceTests

        t = self.fixture(InferenceDispatchServiceTests)
        run = t.create_run()
        t.client.outcome = "failed"
        t.client.error_code = "rate_limit_exceeded"
        t.client.provider_status = 429
        t.client.retry_after_seconds = 30
        with self.assertRaises(ProviderRateLimitError):
            t.control.invoke_provider(
                run["id"], grant_name="example-main", request={"input": "one"}
            )
        db = t.database
        attempt = run["attempts"][-1]
        db.fail_run_attempt(
            attempt["id"],
            owner_id="orchestrator-inference-test",
            expected_attempt_version=attempt["version"],
            reason="provider recovery pause requested",
            interrupted=True,
        )
        self.pause(t, "box-project")
        (recovery,) = db.list_provider_recoveries(run["id"])
        with patch.object(db, "now", return_value=recovery["eligible_at"]):
            db.enqueue_supervisor_actions()
            self.assertEqual(db.get_run(run["id"])["state"], "paused")
            self.assertEqual(db.list_provider_recoveries(run["id"]), [recovery])
            self.release()
            db.enqueue_supervisor_actions()
            self.assertEqual(db.get_run(run["id"])["state"], "queued")

    def test_preclaimed_planner_is_deferred_without_failing_its_selection(self):
        from magic_glass_box.planning_director import PlanningDirector
        from magic_glass_box.supervision import Supervisor
        from tests.test_supervision import FakeCoordinator, FakeEscalationTransport
        from tests.test_workflow_plan_admission import WorkflowPlanAdmissionTests

        t = self.fixture(WorkflowPlanAdmissionTests)
        selection = t.select()
        db = t.database
        db.enqueue_supervisor_actions()
        action = db.claim_supervisor_action(owner_id="runner")
        self.assertEqual(action["kind"], "planning.advance")
        self.pause(t, "planning-execution")
        supervisor = Supervisor(
            db,
            FakeCoordinator(),
            FakeEscalationTransport(),
            supervisor_id="runner",
            max_workers=1,
            planning_director=PlanningDirector(ControlPlane(db)),
        )
        self.addCleanup(supervisor.close)
        supervisor._run_action(action)
        self.assertEqual(db.get_work_planning_selection(selection["id"]), selection)
        deferred = db.get_supervisor_action(action["id"])
        self.assertEqual((deferred["state"], deferred["attempt_count"]), ("pending", 0))
        with patch.object(db, "now", return_value=deferred["available_at"]):
            self.assertIsNone(db.claim_supervisor_action(owner_id="runner"))
            self.release()
            self.assertEqual(
                db.claim_supervisor_action(owner_id="runner")["id"], action["id"]
            )

    def test_assignment_claims_are_starts_but_results_can_still_arrive(self):
        from tests.test_work_memory import WorkMemoryDatabaseTests, log_entry

        t = self.fixture(WorkMemoryDatabaseTests)
        db = t.database
        coordinator, _ = t.running_run("Coordinator", adapter="claude")
        worker, _ = t.running_run("Claude Worker", adapter="claude")

        def create(key):
            return t.create_assignment(
                coordinator["id"], "Claude Worker", key=key, title="Check database"
            )

        def claim(task):
            return db.claim_work_assignment(
                worker["id"],
                task["id"],
                expected_assignment_version=1,
                lease_seconds=600,
            )

        current = create("assign:current")
        queued = create("assign:queued")
        active = claim(current)
        self.pause(t, "box-project")
        with self.subTest(operation="create"), self.blocked():
            create("assign:later")
        with self.subTest(operation="claim"), self.blocked():
            claim(queued)
        self.assertEqual(claim(current), active)
        self.assertEqual(self.settlement()["claimed_assignments"], 1)
        db.complete_work_assignment(
            worker["id"],
            current["id"],
            expected_assignment_version=active["version"],
            result=log_entry("Verified", kind="assignment_result"),
            idempotency_key="result:current",
        )
        self.assertNotIn("claimed_assignments", self.settlement())

    def test_cannot_enqueue_new_landing_work(self):
        from tests.test_integration_queue import IntegrationLedgerTests

        t = self.fixture(IntegrationLedgerTests)
        db = t.database
        policy = t._policy(t.candidate_a)
        self.pause(t, "project")
        before = dump(db)
        with self.blocked():
            db.enqueue_integration(policy["id"], created_by=t.user["id"])
        self.assertEqual(dump(db), before)

    def test_late_reminder_retry_waits_for_release(self):
        from datetime import timedelta

        from tests.test_supervision import SupervisionDatabaseTests

        t = self.fixture(SupervisionDatabaseTests)
        db = t.database
        reminder, due = t.create_claimed_escalation()
        self.pause(t, "box-project")
        with patch.object(
            db,
            "now",
            return_value=(due + timedelta(seconds=11)).isoformat(
                timespec="microseconds"
            ),
        ):
            self.assertIsNone(db.claim_supervisor_escalation(owner_id="runner"))
            self.assertEqual(self.settlement()["outstanding_reminders"], 1)
            self.release()
            self.assertEqual(
                db.claim_supervisor_escalation(owner_id="runner")["id"], reminder["id"]
            )

    def test_workflow_retry_cannot_consume_the_ruling_while_frozen(self):
        from tests.test_workflow_director import WorkflowDirectorTests

        t = self.fixture(WorkflowDirectorTests)
        db = t.database
        execution = t.execution
        t.director().advance(execution["id"], expected_version=execution["version"])
        producer = db.find_workflow_run(execution["id"], 0, "producer")
        t.finish_run(
            producer,
            source_revision=producer["source_revision"],
            before="base\n",
            after="partial\n",
            exit_code=17,
        )
        t.director().advance(execution["id"], expected_version=execution["version"])
        (ruling,) = db.get_workflow_execution(execution["id"])["rulings"]

        def retry():
            return t.control.resolve_workflow_ruling(
                ruling["id"],
                expected_version=ruling["version"],
                decision="continue",
                resolved_by_handle="operator",
            )

        self.pause(t, "workflow-project")
        before = dump(db)
        with self.blocked():
            retry()
        self.assertEqual(dump(db), before)
        self.release()
        self.assertEqual(retry()["state"], "resolved")
        replacement = db.find_workflow_run(execution["id"], 0, "producer")
        self.assertEqual(replacement["predecessor_run_id"], producer["id"])
