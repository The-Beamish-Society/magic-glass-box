"""The human decision to carry work forward precedes any activation."""

from __future__ import annotations

import json
import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from unittest.mock import patch

from magic_glass_box.db import ConcurrentUpdateError, ConflictError, Database
from magic_glass_box.domain import (
    ProjectContext,
    ValidationError,
    WorkItemEnvelope,
    canonical_json,
    content_sha256,
)
from magic_glass_box.service import ControlPlane
from tests import test_recovery_freeze as freeze
from tests import test_recovery_review as review
from tests.schema_helpers import drop_krab_recovery
from tests.test_project_recovery import RecoveryFixture


class ConfirmationTests(RecoveryFixture):
    def setUp(self):
        super().setUp()
        self.admit()
        self.advance()
        self.lose_commit()
        self.grant()
        self.inputs = dict(
            source=self.source,
            observation=self.current["sequence"],
            generation=1,
            recorded_by="operator",
            expected_version=1,
            work_page="first",
        )

    def freeze(self):
        return freeze.FreezeTests.freeze(self, freeze.FreezeTests.review(self))

    @property
    def args(self):
        return {k: v for k, v in self.inputs.items() if k != "expected_version"} | dict(
            reason="Mirror rebuilt",
            restoration_attempts="Archive did not contain the old commit",
        )

    def plan(self, **changes):
        return self.service.plan_project_recovery("sample", **(self.inputs | changes))

    def confirm(self, digest, **changes):
        return ControlPlane(Database(self.db.path)).confirm_project_recovery(
            "sample",
            **(
                self.inputs
                | {"plan_sha256": digest, "justification": "Reviewed the replacement"}
                | changes
            ),
        )

    def status(self):
        return freeze.FreezeTests.status(self)

    def test_exact_plan_records_justification_without_activating(self):
        item = review.ReviewTests.item(self, 1)
        event = self.freeze()
        before = review.dump(self.db)
        unselected = self.plan()
        records = unselected["review"]["records"]
        (thread,) = review.select(records, "thread")
        (version,) = review.select(records, "item_version")
        self.assertEqual(thread["treatment"], "archive")
        self.inputs["propose_threads"] = [thread["id"]]
        chosen = self.plan()
        self.assertEqual(before, review.dump(self.db))
        self.assertNotEqual(unselected["plan_sha256"], chosen["plan_sha256"])
        plan = chosen["succession"]
        self.assertEqual(
            plan["predecessor"], dict(project_id=self.project["id"], generation=1)
        )
        self.assertEqual(
            plan["successor"], dict(project_id=self.project["id"], generation=2)
        )
        self.assertEqual(plan["freeze_version"], 1)
        self.assertEqual(plan["previous_confirmation"], 0)
        self.assertEqual(
            plan["proposals"],
            [
                dict(
                    thread_id=thread["id"],
                    work_item_id=item["id"],
                    work_item_version_id=version["id"],
                )
            ],
        )
        self.assertEqual(plan["knowledge"], [])
        self.assertIs(plan["transfer_permissions"], False)
        self.assertIs(plan["preserve_spend"], True)
        self.assertEqual(chosen["reason"], self.args["reason"])
        self.assertEqual(
            chosen["frozen_reconciliation_sha256"], event["reconciliation_sha256"]
        )
        self.assertEqual(chosen["evidence_gap"], "admitted_commit_unavailable")
        self.assertEqual(chosen["prior"], event["preview"]["prior"])
        self.assertEqual(chosen["proposed"], self.current["remote"])
        self.assertEqual(
            chosen["restoration_attempts"], self.args["restoration_attempts"]
        )
        self.assertEqual(
            review.select(chosen["review"]["records"], "thread")[0]["treatment"],
            "proposal",
        )
        with self.assertRaises(ConcurrentUpdateError):
            self.confirm(unselected["plan_sha256"])
        result = self.confirm(chosen["plan_sha256"])
        self.assertEqual(result["sequence"], 1)
        self.assertEqual(result["recorded_by"], self.user)
        self.assertEqual(result["authority_version"], 1)
        self.assertEqual(result["plan_sha256"], chosen["plan_sha256"])
        self.assertEqual(result["justification"], "Reviewed the replacement")
        self.assertEqual(result["freeze_version"], 1)
        self.assertTrue(result["recorded_at"])
        self.assertIs(self.status()["frozen"], True)
        self.assertEqual(self.status()["last_confirmation"], result)
        self.assertEqual(self.db.project_baseline("sample")["admitted"], self.admitted)
        with self.db._read_snapshot() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM project_generations").fetchone()[0], 1
            )
            row = db.execute("SELECT * FROM project_recovery_confirmations").fetchone()
            preview = json.loads(row["preview_json"])
            self.assertEqual(preview["succession"], plan)
            preflight = preview.pop("recovery_preview_sha256")
            self.assertEqual(preflight, content_sha256(canonical_json(preview)))
            evidence = json.loads(row["evidence_json"])
            self.assertEqual(evidence["pages"], [chosen["review"]["records"]])
            self.assertEqual(
                evidence["reconciliation_v1"]["preflight_sha256"], preflight
            )
            self.assertEqual(
                content_sha256(row["evidence_json"]), result["plan_sha256"]
            )
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        with self.assertRaises(ConcurrentUpdateError):
            self.confirm(chosen["plan_sha256"])
        later = self.plan()
        self.assertEqual(later["succession"]["previous_confirmation"], 1)
        limit = "é" * 1024
        revised = self.confirm(later["plan_sha256"], justification=limit)
        self.assertEqual(revised["sequence"], 2)
        self.assertEqual(revised["justification"], limit)
        with closing(self.db.connect()) as db:
            for sql in (
                "DELETE FROM project_recovery_confirmations",
                "UPDATE project_recovery_confirmations SET justification='new'",
            ):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
                    db.execute(sql)
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM project_recovery_confirmations"
                ).fetchone()[0],
                2,
            )

    def test_latest_receipt_drives_revision_after_grant_changes(self):
        self.freeze()
        expected = []
        for sequence, version in enumerate((1, 3, 5), 1):
            if sequence > 1:
                self.grant(enabled=False, version=version - 2)
                self.grant(version=version - 1)
            plan = self.plan()
            self.assertEqual(plan["succession"]["previous_confirmation"], sequence - 1)
            receipt = self.confirm(
                plan["plan_sha256"], justification=f"Revision {sequence}"
            )
            self.assertEqual(receipt["sequence"], sequence)
            self.assertEqual(receipt["authority_version"], version)
            self.assertEqual(receipt["freeze_version"], 1)
            self.assertEqual(self.status()["last_confirmation"], receipt)
            expected.append((sequence, version, plan["plan_sha256"]))
        with self.db._read_snapshot() as db:
            rows = db.execute(
                "SELECT sequence,authority_version,plan_sha256 "
                "FROM project_recovery_confirmations ORDER BY sequence"
            )
            self.assertEqual([tuple(row) for row in rows], expected)

    def test_requires_current_freeze_authority_and_explicit_justification(self):
        with self.assertRaises(ConflictError):
            self.plan()
        self.freeze()
        digest = self.plan()["plan_sha256"]
        before = review.dump(self.db)
        for invalid in [None, True, 1, "a" * 63, "b" * 65, "c" * 64 + "\n", "X" * 64]:
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                self.confirm(invalid)
        for invalid in ("", " \t ", True, "é" * 1024 + "x"):
            with self.subTest(reason=invalid), self.assertRaises(ValidationError):
                self.confirm(digest, justification=invalid)
        for key in ("generation", "observation", "expected_version"):
            for invalid in [None, True, 0, 2**63]:
                with self.subTest(key=key), self.assertRaises(ValidationError):
                    self.confirm(digest, **{key: invalid})
        for key in ("propose_threads", "carry"):
            for bad in [
                "string",
                [None],
                ["x", "x"],
                ["x" * 129],
                ["a" + str(i) for i in range(65)],
            ]:
                with self.subTest(key=key, bad=bad), self.assertRaises(ValidationError):
                    self.plan(**{key: bad})
            with self.assertRaises(ConflictError):
                self.plan(**{key: ["unknown"]})
        with self.assertRaises(ValidationError):
            self.confirm(digest, work_page=None)
        for stale in (2, 2**63 - 1):
            with self.subTest(stale=stale), self.assertRaises(ConcurrentUpdateError):
                self.confirm(digest, expected_version=stale)
        self.assertEqual(review.dump(self.db), before)
        self.grant(enabled=False, version=1)
        for call in (self.plan, lambda: self.confirm(digest)):
            with self.assertRaises(ConflictError):
                call()
        self.grant(version=2)
        with self.assertRaises(ConcurrentUpdateError):
            self.confirm(digest)
        self.assertNotIn("last_confirmation", self.status())

    def test_cannot_retarget_or_reuse_a_released_freeze(self):
        self.freeze()
        digest = self.plan()["plan_sha256"]
        self.confirm(digest)
        released = freeze.FreezeTests.abandon(self)
        self.assertNotIn("last_confirmation", self.status())
        with self.assertRaises(ConflictError):
            self.confirm(digest)
        for call in (self.plan, lambda **args: self.confirm(digest, **args)):
            with self.assertRaisesRegex(ConflictError, "must be frozen"):
                call(expected_version=released["version"])
        self.freeze()
        with self.assertRaises(ConcurrentUpdateError):
            self.plan()
        self.assertNotIn("last_confirmation", self.status())
        with self.assertRaises(ConcurrentUpdateError):
            self.confirm(digest, expected_version=3)
        new = self.commit("other replacement")
        self.point(new)
        observed = self.observe(new)
        with self.assertRaisesRegex(ConflictError, "frozen"):
            self.plan(expected_version=3, observation=observed["sequence"])

    def test_all_pages_required_and_late_inventory_changes_refuse_confirmation(self):
        from magic_glass_box import recovery_review
        from magic_glass_box.storage import project_recovery

        review.ReviewTests.item(self, 1)
        self.freeze()
        with patch.object(recovery_review, "PAGE_RECORDS", 2):
            page = self.plan()
            self.assertNotIn("plan_sha256", page)
            pages = [page["review"]["records"]]
            while token := page["review"]["page"]["next"]:
                last = token
                page = self.plan(work_page=token)
                pages.append(page["review"]["records"])
            digest = page["plan_sha256"]
            with self.assertRaisesRegex(ConflictError, "finish"):
                self.confirm(digest)
            original = project_recovery.review_page

            def race(*args, **kwargs):
                result = original(*args, **kwargs)
                review.ReviewTests.item(self, 2)
                return result

            with (
                patch.object(project_recovery, "review_page", side_effect=race),
                self.assertRaisesRegex(ConcurrentUpdateError, "inputs changed"),
            ):
                self.confirm(digest, work_page=last)
            with self.assertRaises(ConcurrentUpdateError):
                self.confirm(digest, work_page=last)
            self.assertNotIn("last_confirmation", self.status())

    def test_plan_is_bound_to_the_authorized_reviewer_and_observation(self):
        self.freeze()
        digest = self.plan()["plan_sha256"]
        other = self.db.create_user("other", "Other")
        with self.assertRaises(ConflictError):
            self.plan(recorded_by="other")
        with self.assertRaises(ConcurrentUpdateError):
            self.confirm(digest, generation=2)
        self.grant(user="other")
        with self.assertRaises(ConcurrentUpdateError):
            self.confirm(digest, recorded_by="other")
        self.inputs["recorded_by"] = "other"
        fresh = self.plan()
        self.inputs["observation"] = self.observe(self.new)["sequence"]
        with self.assertRaises(ConcurrentUpdateError):
            self.confirm(fresh["plan_sha256"])
        new = self.plan()
        self.assertEqual(fresh["proposed"], new["proposed"])
        result = self.confirm(new["plan_sha256"])
        self.assertEqual(result["recorded_by"], other["id"])
        self.assertEqual(result["sequence"], 1)

    def test_same_tip_on_another_mirror_or_branch_cannot_retarget_the_freeze(self):
        self.freeze()
        original = self.plan()["observation"]
        mirror = shutil.copytree(self.source, self.root / "mirror.git")
        other = self.service.observe_project("sample", source=mirror, baseline=self.new)
        self.assertEqual(other["remote"], original["remote"])
        self.assertNotEqual(other["source_id"], original["source_id"])
        with self.assertRaisesRegex(ConflictError, "target differs"):
            self.plan(source=mirror, observation=other["sequence"])

        self.git("update-ref", "refs/heads/rebuilt", self.new)
        self.db.add_project_context(
            "sample",
            ProjectContext(purpose="Read only", default_branch="rebuilt"),
            self.user,
        )
        branch = self.observe(self.new)
        self.assertEqual(branch["remote"], original["remote"])
        self.assertEqual(branch["source_id"], original["source_id"])
        self.assertNotEqual(branch["ref"], original["ref"])
        with self.assertRaisesRegex(ConflictError, "target differs"):
            self.plan(observation=branch["sequence"])
        self.assertNotIn("last_confirmation", self.status())

    def test_confirmation_owns_writer_during_the_last_inventory_read(self):
        from magic_glass_box.storage import project_recovery

        self.freeze()
        original = project_recovery.work_records
        busy = []

        def probe(*args):
            with closing(sqlite3.connect(self.db.path, timeout=0)) as rival:
                try:
                    rival.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as error:
                    self.assertEqual(error.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                    busy.append(True)
                else:
                    rival.rollback()
                    busy.append(False)
            return original(*args)

        with patch.object(project_recovery, "work_records", probe):
            digest = self.plan()["plan_sha256"]
            self.assertEqual(busy, [False, False])
            busy.clear()
            self.confirm(digest)
            self.assertEqual(busy, [False, True])

    def test_same_decision_cannot_be_recorded_twice_in_parallel(self):
        from magic_glass_box.storage import project_recovery

        self.freeze()
        digest = self.plan()["plan_sha256"]
        original = project_recovery.review_page
        ready = Barrier(2, timeout=30)

        def synchronize(*args, **kwargs):
            result = original(*args, **kwargs)
            ready.wait()
            return result

        with (
            patch.object(project_recovery, "review_page", synchronize),
            ThreadPoolExecutor(2) as pool,
        ):
            decisions = [pool.submit(self.confirm, digest) for _ in range(2)]
        errors = [f.exception() for f in decisions if f.exception()]
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ConcurrentUpdateError)
        self.assertEqual(self.status()["last_confirmation"]["sequence"], 1)

    def test_branch_moves_after_review_before_recording(self):
        from magic_glass_box.storage import project_recovery

        self.freeze()
        digest = self.plan()["plan_sha256"]
        original = project_recovery.review_page

        def move(*args, **kwargs):
            result = original(*args, **kwargs)
            self.point(self.fork)
            return result

        with (
            patch.object(project_recovery, "review_page", move),
            self.assertRaises(ConflictError),
        ):
            self.confirm(digest)
        self.assertNotIn("last_confirmation", self.status())

    def test_every_page_preserved_and_latest_item_version_proposed(self):
        from magic_glass_box import recovery_review

        review.ReviewTests.item(self, 1)
        self.db.import_work_item(
            project_key="sample",
            envelope=WorkItemEnvelope.from_mapping(
                dict(
                    schema_version=1,
                    source="manual",
                    external_id="recovery-1",
                    title="Now a new task",
                    brief="Updated",
                    source_updated_at="2026-10-16T00:00:00Z",
                )
            ),
            imported_by=self.user,
        )
        self.freeze()
        rows = self.plan()["review"]["records"]
        (thread,) = review.select(rows, "thread")
        first, latest = review.select(rows, "item_version")
        self.assertGreater(latest["version"], first["version"])
        self.inputs["propose_threads"] = [thread["id"]]
        pages = []
        cursor = "first"
        with patch.object(recovery_review, "PAGE_RECORDS", 2):
            while cursor:
                page = self.plan(work_page=cursor)
                pages.append(page["review"]["records"])
                last = cursor
                cursor = page["review"]["page"]["next"]
            self.assertGreater(len(pages), 1)
            self.assertEqual(
                page["succession"]["proposals"][0]["work_item_version_id"], latest["id"]
            )
            self.confirm(page["plan_sha256"], work_page=last)
        with self.db._read_snapshot() as db:
            row = db.execute(
                "SELECT evidence_json FROM project_recovery_confirmations"
            ).fetchone()
            self.assertEqual(json.loads(row[0])["pages"], pages)
            self.assertEqual(content_sha256(row[0]), page["plan_sha256"])

    def test_cli_decision_and_offline_receipt(self):
        review.ReviewTests.item(self, 1)
        self.freeze()
        (thread,) = review.select(self.plan()["review"]["records"], "thread")
        self.inputs["propose_threads"] = [thread["id"]]
        args = (
            "--source",
            str(self.source),
            "--generation",
            "1",
            "--recorded-by",
            "operator",
            "--expected-version",
            "1",
            "--observation",
            str(self.current["sequence"]),
            "--work-page",
            "first",
            "--propose-thread",
            thread["id"],
        )
        plan = self.command("recovery-plan", *args)
        self.assertEqual(self.plan(), plan)
        receipt = self.command(
            "recovery-confirm",
            *args,
            "--plan-sha256",
            plan["plan_sha256"],
            "--justification",
            "Check complete",
        )
        self.source.rename(self.root / "offline")
        status = self.command(
            "recovery-status", "--generation", "1", "--recorded-by", "operator"
        )
        self.assertEqual(status["last_confirmation"], receipt)
        self.assertEqual(receipt["justification"], "Check complete")
        self.assertIs(status["frozen"], True)

    def test_upgrade_frozen_v63_without_creating_a_decision(self):
        original = self.freeze()
        with closing(self.db.connect()) as db:
            drop_krab_recovery(db)
            db.executescript(
                "DROP TABLE IF EXISTS project_recovery_confirmations; "
                "PRAGMA user_version=63;"
            )
        self.assertEqual(self.db.initialize()["schema_version"], 67)
        self.assertEqual(self.status(), original | {"settlement": {}})
        self.confirm(self.plan()["plan_sha256"])


class CarryForwardTests(RecoveryFixture):
    def fixture(self, cls):
        t = cls()
        self.addCleanup(t.doCleanups)
        t.setUp()
        return t

    def test_closed_work_and_rulings_stay_historical_even_when_files_disagree(self):
        t = self.fixture(review.LandingReviewTests)
        t.complete_a()
        t.replace(b"missing!\n")
        args = dict(
            source=t.repo.source,
            observation=t.obs["sequence"],
            generation=1,
            recorded_by="operator",
            work_page="first",
        )
        service = t.case.control
        service.freeze_project_recovery(
            "project",
            **args,
            reason="rebuild",
            restoration_attempts="archive unavailable",
            reconciliation_sha256=t.review()["reconciliation_sha256"],
        )
        args["expected_version"] = 1
        plan = service.plan_project_recovery("project", **args)
        rows = plan["review"]["records"]
        (closed,) = [
            row for row in review.select(rows, "thread") if row["state"] == "completed"
        ]
        with self.assertRaises(ConflictError):
            service.plan_project_recovery(
                "project", **args, propose_threads=[closed["id"]]
            )
        self.assertEqual(closed["treatment"], "archive")
        self.assertEqual(plan["review"]["path_counts"]["contradicted"], 1)
        self.assertEqual(review.select(rows, "landed_path")[0]["treatment"], "archive")
        held = [
            row for row in review.select(rows, "queue") if row["work_item_id"] == t.b
        ]
        self.assertEqual(held[0]["treatment"], "hold")
        self.assertTrue(plan["succession"]["counts"]["hold"])
        self.assertEqual(plan["succession"]["proposals"], [])
        self.assertTrue(review.select(rows, "log"))
        entry = review.select(rows, "log")[0]
        plan = service.plan_project_recovery("project", **args, carry=[entry["id"]])
        self.assertEqual(
            plan["succession"]["knowledge"],
            [dict(kind="log", id=entry["id"], content_sha256=entry["content_sha256"])],
        )
        self.assertEqual(
            review.select(plan["review"]["records"], "log")[0]["treatment"], "reference"
        )
        self.assertEqual(plan["succession"]["proposals"], [])
        with self.assertRaises(ConflictError):
            service.plan_project_recovery("project", **args, carry=[closed["id"]])

    def test_ambiguous_model_charge_stays_visible_without_replay(self):
        from tests import test_inference_dispatch_service as inference

        case = self.fixture(freeze.FreezeWorkTests)
        t = case.fixture(inference.InferenceDispatchServiceTests)
        db = t.database
        run = t.create_budgeted_run()
        t.client.error = inference.InferenceConnectorAmbiguousError("lost reply")
        with self.assertRaises(inference.ProviderError):
            t.control.invoke_provider(
                run["id"],
                grant_name="budget-main",
                request={"input": "private request"},
            )
        attempt = db.get_run(run["id"])["attempts"][-1]
        db.fail_run_attempt(
            attempt["id"],
            owner_id="orchestrator-budget-test",
            expected_attempt_version=attempt["version"],
            reason="reply missing",
            failure_class="provider_ambiguous",
        )
        key = "box-project"
        request = case.freeze_request(t, key)
        case.service.freeze_project_recovery(key, **request)
        args = dict(
            recorded_by="operator",
            source=case.source,
            generation=1,
            expected_version=1,
            observation=request["observation"],
            work_page="first",
        )
        plan = case.service.plan_project_recovery(key, **args)
        self.assertEqual(plan["succession"]["counts"].get("settle", 0), 0)
        case.service.confirm_project_recovery(
            key,
            **args,
            plan_sha256=plan["plan_sha256"],
            justification="Retain charged usage",
        )
        with db._read_snapshot() as conn:
            saved = conn.execute(
                "SELECT evidence_json FROM project_recovery_confirmations"
            ).fetchone()[0]
        self.assertNotIn("private request", saved)
        (call,) = [
            row
            for page in json.loads(saved)["pages"]
            for row in page
            if row["kind"] == "invocation"
        ]
        self.assertEqual(
            (call["outcome"], call["treatment"], call["attention"]),
            ("ambiguous", "accounting", "unsettled_resources"),
        )
        self.assertEqual(call["accounted_microusd"], 10000)
        self.assertEqual(len(t.client.calls), 1)
        budget = inference.ControlRoom(Database(db.path)).snapshot()[
            "provider_budgets"
        ][0]
        self.assertEqual(budget["policy_consumed_microusd"], 10000)
        self.assertEqual(budget["reserved_microusd"], 0)
        self.assertFalse(budget["reconciled"])

    def test_unknown_external_effect_requires_reconciliation_without_resending(self):
        from tests import test_project_capability_bindings as bindings

        case = self.fixture(freeze.FreezeWorkTests)
        t = case.fixture(bindings.ProjectCapabilityBindingTests)
        db = t.database
        binding = t.bind()
        op = db.create_service_operation(
            spec=bindings.operation_spec(connector_name="primary-sidecar"),
            created_by=t.user["id"],
            project_capability_binding_id=binding["id"],
        )
        dispatch = db.begin_service_operation_attempt(
            op["id"],
            phase="invoke",
            owner_id="runner",
            expected_version=op["version"],
            lease_seconds=30,
        )
        key = "demo-project"
        request = case.freeze_request(t, key)
        case.service.freeze_project_recovery(key, **request)
        db.fail_service_operation_attempt(
            dispatch["attempt"]["id"],
            owner_id="runner",
            expected_operation_version=dispatch["operation"]["version"],
            outcome="ambiguous",
            error_code="response_lost",
        )
        args = dict(
            source=case.source,
            observation=request["observation"],
            generation=1,
            expected_version=1,
            recorded_by="operator",
            work_page="first",
        )
        before = review.dump(db)
        plan = case.service.plan_project_recovery(key, **args)
        (row,) = review.select(plan["review"]["records"], "service_operation")
        self.assertEqual(row["state"], "uncertain")
        self.assertEqual(row["treatment"], "settle")
        # A digest alone cannot make an uncertain effect eligible knowledge.
        self.assertTrue(row["content_sha256"])
        with self.assertRaisesRegex(ConflictError, "select only"):
            case.service.plan_project_recovery(key, **args, carry=[row["id"]])
        with self.assertRaisesRegex(ConflictError, "settle"):
            case.service.confirm_project_recovery(
                key, **args, plan_sha256=plan["plan_sha256"], justification="No receipt"
            )
        self.assertEqual(review.dump(db), before)

    def test_in_flight_work_can_be_inspected_but_not_confirmed(self):
        from tests.test_supervision import SupervisionDatabaseTests

        case = self.fixture(freeze.FreezeWorkTests)
        t = case.fixture(SupervisionDatabaseTests)
        db = t.database
        run = t.create_run()
        db.begin_run_attempt(
            run["id"],
            runtime_adapter="command",
            owner_id="worker",
            expected_run_version=run["version"],
        )
        request = case.freeze_request(t, "box-project")
        case.service.freeze_project_recovery("box-project", **request)
        args = dict(
            source=case.source,
            observation=request["observation"],
            generation=1,
            expected_version=1,
            recorded_by="operator",
            work_page="first",
        )
        before = review.dump(db)
        plan = case.service.plan_project_recovery("box-project", **args)
        self.assertEqual(plan["succession"]["counts"]["settle"], 2)
        self.assertEqual(
            review.select(plan["review"]["records"], "attempt")[0]["treatment"],
            "settle",
        )
        with self.assertRaisesRegex(ConflictError, "settle"):
            case.service.confirm_project_recovery(
                "box-project",
                **args,
                plan_sha256=plan["plan_sha256"],
                justification="Must wait",
            )
        self.assertEqual(review.dump(db), before)

    def test_cli_carries_only_explicit_references_in_inventory_order(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout

        from magic_glass_box import cli
        from tests import test_work_memory as memory

        case = self.fixture(freeze.FreezeWorkTests)
        t = case.fixture(memory.WorkMemoryDatabaseTests)
        db = t.database
        run, attempt = t.running_run("Coordinator", session_id="ses_" + "3" * 32)
        rid = run["id"]
        db.append_work_log(
            rid, memory.log_entry("decision"), idempotency_key="first-log"
        )
        db.create_work_memory_checkpoint(
            rid,
            memory.checkpoint(),
            through_sequence=1,
            expected_thread_version=db.get_work_memory_for_run(rid)["version"],
            idempotency_key="checkpoint",
        )
        db.append_work_log(
            rid, memory.log_entry("omit this"), idempotency_key="second-log"
        )
        db.complete_run_attempt(
            attempt["id"],
            owner_id="orchestrator-work-memory-test",
            expected_attempt_version=attempt["version"],
            exit_code=0,
            image_id=attempt["image_id"],
        )
        request = case.freeze_request(t, "box-project")
        case.service.freeze_project_recovery("box-project", **request)

        def command(action, *args):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(
                    [
                        "--db",
                        str(db.path),
                        "project",
                        action,
                        "box-project",
                        "--source",
                        str(case.source),
                        "--generation",
                        "1",
                        "--recorded-by",
                        "operator",
                        "--expected-version",
                        "1",
                        "--observation",
                        str(request["observation"]),
                        "--work-page",
                        "first",
                        *args,
                    ]
                )
            self.assertEqual(code, 0, err.getvalue())
            return json.loads(out.getvalue())

        initial = command("recovery-plan")
        rows = initial["review"]["records"]
        (checkpoint,) = review.select(rows, "checkpoint")
        log, other = review.select(rows, "log")
        plan = command(
            "recovery-plan", "--carry", log["id"], "--carry", checkpoint["id"]
        )
        self.assertNotEqual(initial["plan_sha256"], plan["plan_sha256"])
        self.assertEqual(
            plan["succession"]["knowledge"],
            [
                {k: r[k] for k in ("kind", "id", "content_sha256")}
                for r in (checkpoint, log)
            ],
        )
        later = review.select(plan["review"]["records"], "log")[1]
        self.assertEqual(later["id"], other["id"])
        self.assertEqual(later["treatment"], "archive")
        receipt = command(
            "recovery-confirm",
            "--carry",
            checkpoint["id"],
            "--carry",
            log["id"],
            "--plan-sha256",
            plan["plan_sha256"],
            "--justification",
            "Preserve context",
        )
        self.assertEqual(receipt["plan_sha256"], plan["plan_sha256"])

    def test_generation_must_have_room_for_a_successor(self):
        from magic_glass_box.storage.recovery_confirmation import Choices, prepare

        choices = Choices.parse(1, ["é" * 64], [str(i) for i in range(64)])
        with self.assertRaisesRegex(ConflictError, "successor"):
            prepare({"authority": {"generation": 2**63 - 1}}, [], choices)

    def test_dispositions_for_late_effects_permissions_and_costs(self):
        from magic_glass_box.storage.recovery_confirmation import treatment

        for expected, examples in {
            "settle": {
                "run": ["preparing", "running"],
                "attempt": ["running", "preparing"],
                "assignment": ["claimed"],
                "supervisor_action": ["claimed"],
                "escalation": ["claimed"],
                "queue": ["claimed", "awaiting_receipt"],
                "landing_plan": ["pending"],
                "provider_landing": ["pending"],
                "provider_effect": ["pending", "uncertain"],
                "service_operation": ["uncertain", "dispatching"],
                "provider_reservation": [None],
                "worker_storage": ["reserved", "active"],
            },
            "hold": {
                "run": ["waiting_for_input", "paused", "queued"],
                "queue": ["queued", "refold_required"],
                "target_hold": ["open"],
                "dependency": ["active"],
                "assignment": ["open"],
                "interaction": ["open"],
                "planning_ruling": ["open"],
                "workflow_ruling": ["open"],
                "supervisor_action": ["pending", "exhausted"],
                "closeout": ["open"],
                "escalation": ["pending", "exhausted"],
                "provider_recovery": ["active"],
                "workflow": ["active"],
                "discovery": ["active"],
                "advisory": ["active"],
                "service_operation": ["pending", "throttled", "retryable"],
                "selection": [
                    "selected",
                    "planned",
                    "ready",
                    "needs_refinement",
                    "changes_requested",
                    "ruling_required",
                    "replan_required",
                ],
                "manual_wake": ["requested", "delivered", "escalated"],
            },
            "archive": {
                "attempt": ["succeeded"],
                "thread": ["completed", "active"],
                "service_operation": ["succeeded", "denied"],
                "supervisor_action": ["succeeded"],
                "landing_plan": ["landed", "not_landed"],
                "selection": ["approved"],
                "assignment": ["cancelled", "completed"],
                "escalation": ["delivered", "dismissed"],
                "plan_disposition": [None],
                "maintainer_review": [None],
                "gate_evidence": [None],
                "landed_path": [None],
                "queue": ["landed", "cancelled"],
            },
            "context": {"charter": [None]},
        }.items():
            for kind, states in examples.items():
                for state in states:
                    with self.subTest(kind=kind, state=state):
                        self.assertEqual(
                            treatment(dict(kind=kind, state=state)), expected
                        )
        for state, accounting, expected in [
            ("dispatching", None, "settle"),
            ("ambiguous", "conservative", "accounting"),
            ("failed", "reserved", "settle"),
            ("failed", "conservative", "accounting"),
            ("succeeded", "reported", "accounting"),
        ]:
            self.assertEqual(
                treatment(
                    dict(kind="invocation", outcome=state, accounting_status=accounting)
                ),
                expected,
            )
