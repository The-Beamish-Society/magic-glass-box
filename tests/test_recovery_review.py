"""Read-only reconciliation of lost-history replacements."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from magic_glass_box.db import ConcurrentUpdateError, ConflictError, Database
from magic_glass_box.domain import (
    InteractionKind,
    ProjectContext,
    ValidationError,
    WorkItemEnvelope,
    canonical_json,
    content_sha256,
)
from magic_glass_box.service import ControlPlane
from magic_glass_box.workspace import GitSnapshotter, WorkspaceError
from tests import test_integration_queue as integration
from tests import test_project_capability_bindings as bindings
from tests import test_work_memory as memory
from tests.test_project_recovery import RecoveryFixture


def select(rows, kind):
    return [r for r in rows if r["kind"] == kind]


def isolated_inventory(test, database, key):
    from magic_glass_box.storage.recovery_records import work_records

    # Exercise every populated query in both directions. A second project's
    # newer charter must neither replace this one nor inherit any of its work.
    project = database.get_project(key)
    user = database.create_user("neighbour", "Neighbour")
    other = database.create_project(
        instance_id=project["krab_instance_id"],
        krab_project_id="prj_" + "f" * 32,
        krab_project_key="neighbour",
        display_name="Unrelated project",
        context=ProjectContext(purpose="Other charter"),
        created_by=user["id"],
    )
    for n in range(project["context_version"]):
        other = database.add_project_context(
            "neighbour", ProjectContext(purpose=f"Other charter {n}"), user["id"]
        )
    before = dump(database)
    with database._read_snapshot() as connection:
        rows = work_records(connection, project["id"])
        separate = work_records(connection, other["id"])
    test.assertEqual([row["kind"] for row in separate], ["charter"])
    test.assertEqual(separate[0]["id"], other["context_version_id"])
    test.assertEqual(select(rows, "charter")[0]["id"], project["context_version_id"])
    # Review fields annotate the source. They must never replace stored facts.
    for record in rows:
        test.assertFalse(
            {"disposition", "attention", "actual"}.intersection(record),
            f"review metadata would overwrite {record['kind']} evidence",
        )
    test.assertEqual(before, dump(database))
    return rows


def dump(database):
    with closing(sqlite3.connect(database.path)) as connection:
        return list(connection.iterdump())


class ReviewTests(RecoveryFixture):
    def setUp(self):
        super().setUp()
        self.admit()
        self.advance()
        self.lose_commit()

    def item(self, n, project="sample"):
        return self.db.import_work_item(
            project_key=project,
            envelope=WorkItemEnvelope.from_mapping(
                {
                    "schema_version": 1,
                    "source": "manual",
                    "external_id": f"recovery-{n}",
                    "title": f"Restore item {n}",
                    "brief": "Do not echo this brief",
                    "source_updated_at": "2026-10-15T00:00:00Z",
                }
            ),
            imported_by=self.user,
        )

    def test_optional_cli_page_binds_preflight_and_separates_history_from_authority(
        self,
    ):
        self.grant()
        item = self.item(1)
        before = dump(self.db)
        preflight = self.preview()
        self.assertNotIn("review", preflight)
        view = self.preview(work_page="first")
        section = view.pop("review")
        self.assertEqual(preflight, view)
        self.assertTrue(view["effects"]["review_only"])
        self.assertEqual(section["page"], {"number": 1, "count": 1, "next": None})
        self.assertEqual(
            section["path_counts"], {"confirmed": 0, "contradicted": 0, "unknown": 0}
        )
        self.assertEqual(section["attention"]["open_work"], 1)
        rows = section["records"]
        self.assertEqual(section["record_count"], len(rows))
        (charter,) = select(rows, "charter")
        self.assertEqual(charter["purpose"], "Read only")
        context = self.db.get_project("sample")
        for field in ("default_branch", "instructions"):
            self.assertEqual(charter[field], context["context"][field])
        self.assertEqual(charter["content_sha256"], context["content_sha256"])
        self.assertEqual(charter["version"], context["context_version"])
        self.assertEqual(charter["id"], self.current["context_version_id"])
        self.assertEqual(select(rows, "baseline_decision")[0]["decision"], "admit")
        self.assertEqual(
            select(rows, "item_version")[0]["untrusted_title"], "Restore item 1"
        )
        (thread,) = select(rows, "thread")
        self.assertEqual(thread["work_item_id"], item["id"])
        self.assertEqual(thread["disposition"], "unknown")
        self.assertNotIn("Do not echo", json.dumps(section))
        self.assertNotIn(str(self.root), json.dumps(section))
        self.assertNotEqual(
            section["reconciliation_sha256"], preflight["recovery_preview_sha256"]
        )
        self.assertEqual(len(section["reconciliation_sha256"]), 64)
        cli = self.command(
            "recovery-preview",
            "--source",
            str(self.source),
            "--observation",
            str(self.current["sequence"]),
            "--generation",
            "1",
            "--recorded-by",
            "operator",
            "--reason",
            view["reason"],
            "--restoration-attempts",
            view["restoration_attempts"],
            "--work-page",
            "first",
        )
        self.assertEqual(cli, preflight | {"review": section})
        self.assertEqual(before, dump(self.db))
        scoped = isolated_inventory(self, self.db, "sample")
        self.assertEqual(select(scoped, "baseline_decision")[0]["decision"], "admit")

    def test_recheck_permission_and_reject_bad_cursor_before_git(self):
        with patch.object(GitSnapshotter, "_run") as git:
            with self.assertRaisesRegex(ConflictError, "recovery authority"):
                self.preview(work_page="first")
            self.grant()
            for page in ("", "0", "A" * 64, "first\n", True):
                with self.subTest(page=page), self.assertRaises(ValidationError):
                    self.preview(work_page=page)
            git.assert_not_called()
        with self.assertRaises(ConcurrentUpdateError):
            self.preview(work_page="a" * 64)

    def test_paging_replays_after_restart_and_rejects_stale_full_inventory(self):
        self.grant()
        self.register("other", "2")
        ids = [self.item(i)["id"] for i in range(22)]
        first = self.preview(work_page="first")["review"]
        cursor = first["page"]["next"]
        self.assertIsNotNone(cursor)
        self.assertNotIn("reconciliation_sha256", first)
        self.item(999, "other")
        self.service = ControlPlane(Database(self.db.path))
        self.assertEqual(self.preview(work_page="first")["review"], first)
        rows = list(first["records"])
        page = first
        for n in range(2, first["page"]["count"] + 1):
            page = self.preview(work_page=page["page"]["next"])["review"]
            self.assertEqual(page["page"]["number"], n)
            rows.extend(page["records"])
        self.assertIsNone(page["page"]["next"])
        self.assertEqual(page["record_count"], len(rows))
        self.assertCountEqual([r["work_item_id"] for r in select(rows, "thread")], ids)
        self.assertNotIn("item 999", json.dumps(rows))
        self.assertEqual(len(page["reconciliation_sha256"]), 64)
        for args in (
            {"reason": "Updated"},
            {"restoration_attempts": "New restore attempt"},
        ):
            with self.assertRaises(ConcurrentUpdateError):
                self.preview(work_page=cursor, **args)
        self.item(23)
        with self.assertRaises(ConcurrentUpdateError):
            self.preview(work_page=cursor)
        self.assertNotEqual(
            self.preview(work_page="first")["review"]["page"]["next"], cursor
        )

    def test_change_during_git_requires_fresh_review(self):
        self.grant()
        original = GitSnapshotter._run

        def read(git, args, **kwargs):
            if "show-ref" in args:
                self.item(2)
            return original(git, args, **kwargs)

        with (
            patch.object(GitSnapshotter, "_run", read),
            self.assertRaises(ConcurrentUpdateError),
        ):
            self.preview(work_page="first")
        self.assertEqual(
            self.preview(work_page="first")["review"]["attention"]["open_work"], 1
        )

    def test_inventory_limits_fail_before_git_without_affecting_preflight(self):
        from magic_glass_box.storage import recovery_records

        self.grant()
        self.item(1)
        with patch.object(GitSnapshotter, "_run") as git:
            for limit in ("MAX_BYTES", "MAX_RECORDS"):
                with (
                    self.subTest(limit=limit),
                    patch.object(recovery_records, limit, 1),
                    self.assertRaisesRegex(ConflictError, "inventory"),
                ):
                    self.preview(work_page="first")
            git.assert_not_called()
        with self.db._read_snapshot() as db:
            project = self.db.get_project("sample")
            sample = recovery_records.work_records(db, project["id"])
            limit = sum(len(canonical_json(row).encode()) for row in sample)
            with patch.object(recovery_records, "MAX_BYTES", limit):
                self.assertEqual(
                    recovery_records.work_records(db, project["id"]), sample
                )
            with (
                patch.object(recovery_records, "MAX_BYTES", limit - 1),
                self.assertRaises(ConflictError),
            ):
                recovery_records.work_records(db, project["id"])
        with patch.object(recovery_records, "MAX_RECORDS", 5):
            self.assertEqual(
                self.preview(work_page="first")["review"]["record_count"], 5
            )
        with (
            patch.object(recovery_records, "MAX_RECORDS", 4),
            self.assertRaises(ConflictError),
        ):
            self.preview(work_page="first")
        with patch.object(recovery_records, "MAX_RECORDS", 1):
            self.assertNotIn("review", self.preview())


class LandingReviewTests(unittest.TestCase):
    def setUp(self):
        self.case = integration.IntegrationGoldenPathTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        t = self.case
        self.db = t.database
        self.a, self.b = t.item_a["id"], t.item_b["id"]
        t.control.add_landing_dependency(self.b, self.a, created_by_handle="operator")
        qa, qb = [
            t.control.enqueue_integration(
                t._policy(c)["id"], created_by_handle="operator"
            )
            for c in (t.candidate_a, t.candidate_b)
        ]
        self.plan, self.receipt = t._execute_and_receipt(qa, owner="supervisor-a")
        self.assertEqual(
            t.control.get_integration_queue_item(qb["id"])["state"], "refold_required"
        )
        self.db.set_recovery_authority(
            "project",
            generation=1,
            user_handle="operator",
            enabled=True,
            expected_version=0,
            changed_by="operator",
        )
        self.repo = RecoveryFixture()
        self.addCleanup(self.repo.doCleanups)
        self.repo.setUp()

    def complete_a(self):
        t = self.case
        # Landing alone cannot advance the project's admitted checkout.
        # Admit the observed result before starting a new verification run.
        observed = t.control.observe_project(
            "project", source=t.remote, baseline=t.base
        )
        args = dict(
            source=t.remote, observation=observed["sequence"], recorded_by="operator"
        )
        comparison = t.control.preview_baseline("project", **args)
        self.assertEqual(comparison["proposed"]["head"], self.plan.head_revision)
        t.control.decide_baseline(
            "project",
            **args,
            decision="admit",
            preview_sha256=comparison["preview_sha256"],
        )
        run = self.db.create_run(
            project_key="project",
            profile_name="Worker",
            work_item_id=self.a,
            requested_by=t.user["id"],
            source_revision=self.plan.head_revision,
        )
        prep = self.db.begin_run_attempt(
            run["id"],
            runtime_adapter="command",
            owner_id="verify",
            expected_run_version=run["version"],
        )
        image = "sha256:" + "8" * 64
        attempt = self.db.start_run_attempt(
            prep["id"],
            owner_id="verify",
            expected_attempt_version=prep["version"],
            expected_run_version=prep["run_version"],
            source_revision=self.plan.head_revision,
            container_id="8" * 64,
            container_name="verification",
            image_id=image,
        )
        self.db.append_work_log(
            run["id"],
            memory.log_entry("A delivered", kind="outcome"),
            idempotency_key="outcome-a",
        )
        workspace = t.root / "verify"
        workspace.mkdir()
        GitSnapshotter(binary=t.git_binary).snapshot(
            t.remote, self.plan.head_revision, workspace
        )
        t.results.stage(attempt["id"], workspace, self.plan.head_revision)
        captured = t.results.capture(attempt["id"], workspace)
        self.db.record_attempt_result(attempt["id"], captured.manifest)
        self.db.complete_run_attempt(
            attempt["id"],
            owner_id="verify",
            expected_attempt_version=attempt["version"],
            exit_code=0,
            image_id=image,
        )
        thread = self.db.get_work_item(self.a)["work_thread"]
        t.control.complete_work_item(
            self.a,
            completed_by_handle="operator",
            expected_thread_version=thread["version"],
        )

    def replace(self, data, mode="100644"):
        repo = self.repo
        record = b""
        if data is not None:
            blob = repo.git("hash-object", "-w", "--stdin", data=data)
            record = f"{mode} blob {blob}\ta.txt\n".encode()
        repo.tree = repo.git("mktree", data=record)
        tip = repo.commit("replacement")
        repo.point(tip)
        self.obs = self.case.control.observe_project(
            "project", source=repo.source, baseline=tip
        )

    def preview(self, page):
        return self.case.control.preview_project_recovery(
            "project",
            source=self.repo.source,
            observation=self.obs["sequence"],
            recorded_by="operator",
            generation=1,
            reason="rebuild",
            restoration_attempts="archive unavailable",
            work_page=page,
        )

    def review(self):
        return self.preview("first")["review"]

    def test_completed_landing_mismatch_and_unsettled_dependent_survive_reopen(self):
        self.complete_a()
        self.replace(b"missing!\n")
        before = dump(self.db)
        preflight = self.preview(None)
        with_work = self.preview("first")
        review = with_work.pop("review")
        self.assertEqual(preflight, with_work)
        self.assertEqual(
            review["preflight_sha256"], preflight["recovery_preview_sha256"]
        )
        rows = review["records"]
        self.assertIsNone(review["page"]["next"])
        self.assertEqual(
            review["path_counts"], {"confirmed": 0, "contradicted": 1, "unknown": 0}
        )
        (path,) = select(rows, "landed_path")
        self.assertEqual(path["work_item_id"], self.a)
        self.assertEqual(path["path"], "a.txt")
        self.assertEqual(path["disposition"], "contradicted")
        self.assertEqual(
            path["expected"]["sha256"], hashlib.sha256(b"landed-a\n").hexdigest()
        )
        self.assertEqual(
            path["actual"]["sha256"], hashlib.sha256(b"missing!\n").hexdigest()
        )
        self.assertEqual(path["observed_revision"], self.plan.head_revision)
        self.assertEqual(
            path["receipt_id"], self.receipt["queue_item"]["landed_receipt_id"]
        )
        self.assertEqual(path["assurance"], "operator_attested")
        self.assertEqual(path["integration_ref"], "refs/heads/main")
        self.assertEqual(path["attention"], "inspect_paths")
        self.assertEqual(review["attention"]["inspect_paths"], 1)
        self.assertEqual(review["attention"]["unfinished_landings"], 1)
        self.assertIn("historical", review["scope"])
        self.assertTrue(select(rows, "gate_evidence"))
        self.assertEqual(
            path["untrusted_title"],
            next(
                r["untrusted_title"]
                for r in select(rows, "item_version")
                if r["id"] == path["work_item_version_id"]
            ),
        )
        self.assertNotIn("missing!", json.dumps(rows))
        self.assertNotIn(str(self.case.root), json.dumps(rows))
        self.assertEqual(
            {r["work_item_id"]: r["state"] for r in select(rows, "thread")},
            {self.a: "completed", self.b: "active"},
        )
        self.assertEqual(select(rows, "log")[0]["untrusted_summary"], "A delivered")
        (dependency,) = select(rows, "dependency")
        self.assertEqual(dependency["prerequisite_work_item_id"], self.a)
        self.assertEqual(dependency["dependent_work_item_id"], self.b)
        self.assertEqual(
            {r["work_item_id"]: r["state"] for r in select(rows, "queue")},
            {self.a: "landed", self.b: "refold_required"},
        )
        self.assertEqual(review["attention"]["open_work"], 1)
        self.assertEqual(before, dump(self.db))
        thread = self.db.get_work_item(self.a)["work_thread"]
        self.db.reopen_work_item(
            self.a,
            reopened_by=self.case.user["id"],
            expected_thread_version=thread["version"],
        )
        again = self.review()
        self.assertNotEqual(
            again["reconciliation_sha256"], review["reconciliation_sha256"]
        )
        self.assertEqual(
            sorted(
                (r["generation"], r["state"])
                for r in select(again["records"], "thread")
                if r["work_item_id"] == self.a
            ),
            [(1, "completed"), (2, "active")],
        )
        self.assertEqual(select(again["records"], "landed_path"), [path])
        scoped = isolated_inventory(self, self.db, "project")
        (plan,) = select(scoped, "landing_plan")
        self.assertEqual(plan["receipt_id"], path["receipt_id"])
        (link,) = select(scoped, "dependency")
        self.assertEqual(link["id"], dependency["id"])

    def test_exact_file_claims_are_narrow_and_bad_git_reads_are_not_deletions(self):
        for data, mode, expected in (
            (b"landed-a\n", "100644", "confirmed"),
            (b"landed-a\n", "100755", "contradicted"),
            (None, "100644", "contradicted"),
        ):
            with self.subTest(mode=mode, expected=expected):
                self.replace(data, mode)
                (row,) = select(self.review()["records"], "landed_path")
                self.assertEqual(row["disposition"], expected)
        self.replace(b"landed-a\n")
        real = GitSnapshotter._run

        def read(git, args, **kwargs):
            if "blob" in args:
                raise WorkspaceError("private details")
            return real(git, args, **kwargs)

        with (
            patch.object(GitSnapshotter, "_run", read),
            self.assertRaisesRegex(ConflictError, "work") as exc,
        ):
            self.review()
        self.assertNotIn("private", str(exc.exception))
        with self.subTest(failure="unclassified"):
            self.assertIn("check the source and tree limits", str(exc.exception))
            self.assertIn("Retry only transient failures", str(exc.exception))

        with (
            patch("magic_glass_box.recovery_review.MAX_TREE_BYTES", 10),
            self.assertRaisesRegex(
                ConflictError, "work paths.*Git output limit"
            ) as limited,
        ):
            self.review()
        self.assertNotIn("retry", str(limited.exception).lower())
        self.assertIn(
            "check the mirror and escalate to the project owner", str(limited.exception)
        )

        def missing_tip(git, args, **kwargs):
            if "show-ref" in args:
                raise WorkspaceError("private details")
            return real(git, args, **kwargs)

        with (
            patch.object(GitSnapshotter, "_run", missing_tip),
            self.assertRaisesRegex(ConflictError, "branch unavailable"),
        ):
            self.review()


class InventoryTests(unittest.TestCase):
    def fixture(self, cls):
        t = cls()
        self.addCleanup(t.doCleanups)
        t.setUp()
        return t

    def test_pending_supervisor_work_stays_attached_to_original_run(self):
        from tests.test_supervision import SupervisionDatabaseTests

        t = self.fixture(SupervisionDatabaseTests)
        run = t.create_run(t.automatic_policy())
        db = t.database
        (action,) = db.enqueue_supervisor_actions()
        rows = isolated_inventory(self, db, "box-project")
        # A scheduled run need not have any reminder. No placeholder may
        # consume its own record or change the review digest.
        self.assertEqual(select(rows, "escalation"), [])
        (pending,) = select(rows, "supervisor_action")
        self.assertEqual(pending["id"], action["id"])
        self.assertEqual(pending["run_id"], run["id"])
        self.assertEqual(pending["state"], "pending")

    def test_claimed_reminder_cannot_disappear_from_outstanding_work(self):
        from magic_glass_box.recovery_review import review_page
        from tests.test_supervision import SupervisionDatabaseTests

        t = self.fixture(SupervisionDatabaseTests)
        claimed, _ = t.create_claimed_escalation()
        t.create_run()  # A second run has no escalations.
        rows = isolated_inventory(self, t.database, "box-project")
        self.assertCountEqual(
            [r["id"] for r in select(rows, "escalation")],
            [r["id"] for r in t.database.list_supervisor_escalations()],
        )
        view = review_page("a" * 64, rows, {}, "first")
        notice = next(
            r for r in select(view["records"], "escalation") if r["id"] == claimed["id"]
        )
        self.assertEqual(notice["run_id"], claimed["run_id"])
        self.assertEqual(notice["state"], "claimed")
        self.assertEqual(notice["channel"], "krab_reminder")
        self.assertEqual(notice["attention"], "outstanding_reminders")
        self.assertNotIn("idempotency_key", notice)
        self.assertNotIn("owner_id", notice)

    def test_storage_is_counted_only_while_held(self):
        from magic_glass_box.recovery_review import review_page
        from magic_glass_box.storage.recovery_records import work_records
        from tests.test_attempts import OWNER_ID, RunAttemptTests

        t = self.fixture(RunAttemptTests)
        db = t.database
        pool = db.create_worker_storage_pool(
            "Review pool",
            backend="docker_tmpfs_v1",
            capacity_bytes=128 * 1024 * 1024,
            capacity_inodes=8192,
            created_by=t.user["id"],
        )
        run = t.create_run()
        attempt = db.begin_run_attempt(
            run["id"],
            runtime_adapter="docker",
            owner_id=OWNER_ID,
            expected_run_version=1,
        )
        reservation = db.reserve_worker_storage(
            pool_name=pool["name"],
            attempt_id=attempt["id"],
            max_bytes=96 * 1024 * 1024,
            max_inodes=6144,
        )
        rows = isolated_inventory(self, db, "box-project")
        view = review_page("a" * 64, rows, {}, "first")
        (held,) = select(view["records"], "worker_storage")
        self.assertEqual(held["attention"], "unsettled_resources")
        self.assertEqual(held["id"], reservation["id"])
        db.release_worker_storage(
            reservation["id"],
            expected_version=1,
            measured_bytes=0,
            measured_inodes=0,
            reason="failed",
        )
        project = db.get_project("box-project")
        with db._read_snapshot() as connection:
            rows = work_records(connection, project["id"])
        self.assertEqual(select(rows, "worker_storage"), [])

    def test_checkpoint_does_not_hide_later_work_or_open_questions(self):
        t = self.fixture(memory.WorkMemoryDatabaseTests)
        db = t.database
        run, _ = t.running_run("Coordinator", session_id="ses_" + "3" * 32)
        rid = run["id"]
        db.append_work_log(
            rid, memory.log_entry("first", kind="decision"), idempotency_key="first-log"
        )
        db.create_work_memory_checkpoint(
            rid,
            memory.checkpoint(),
            through_sequence=1,
            expected_thread_version=db.get_work_memory_for_run(rid)["version"],
            idempotency_key="first-checkpoint",
        )
        db.append_work_log(
            rid, memory.log_entry("after checkpoint"), idempotency_key="later-log"
        )
        assignment = t.create_assignment(
            rid, "Claude Worker", key="inspect-issue", title="Check a missing feature"
        )
        interaction = db.open_interaction(
            rid,
            kind=InteractionKind.QUESTION,
            recipient_krab_identity_id=t.identity["id"],
            request_item_id="itm_" + "4" * 32,
            expected_run_version=db.get_run(rid)["version"],
        )
        rows = isolated_inventory(self, db, "box-project")
        self.assertEqual(
            [x["untrusted_summary"] for x in select(rows, "log")],
            ["first", "after checkpoint"],
        )
        self.assertEqual(select(rows, "checkpoint")[0]["through_sequence"], 1)
        (task,) = select(rows, "assignment")
        self.assertEqual(task["id"], assignment["id"])
        self.assertEqual(task["state"], "open")
        self.assertEqual(select(rows, "interaction")[0]["id"], interaction["id"])
        self.assertEqual(select(rows, "interaction")[0]["state"], "open")
        self.assertEqual(select(rows, "run")[0]["state"], "waiting_for_input")
        self.assertNotIn("agent.token", json.dumps(rows))
        self.assertNotIn("itm_" + "4" * 32, json.dumps(rows))

    def test_discovery_and_advisory_stages_remain_scoped_to_their_threads(self):
        from tests.test_advisory_execution import AdvisoryExecutionStorageTests
        from tests.test_discovery_execution import DiscoveryExecutionStorageTests

        for cls, key, kind in (
            (DiscoveryExecutionStorageTests, "discovery-project", "discovery"),
            (AdvisoryExecutionStorageTests, "advisory-execution", "advisory"),
        ):
            with self.subTest(kind=kind):
                t = self.fixture(cls)
                execution = t.start()
                rows = isolated_inventory(self, t.database, key)
                (entry,) = select(rows, kind)
                self.assertEqual(entry["id"], execution["id"])
                self.assertEqual(entry["stage"], execution["stage"])
                self.assertEqual(entry["state"], "active")
                self.assertIn(
                    entry["work_thread_id"],
                    {thread["id"] for thread in select(rows, "thread")},
                )

    def test_discovery_outcome_is_confined_to_the_original_execution(self):
        from tests.test_discovery_execution import DiscoveryExecutionStorageTests

        for decision in ("GO", "NO_GO"):
            with self.subTest(decision=decision):
                t = self.fixture(DiscoveryExecutionStorageTests)
                overrides = (
                    {}
                    if decision == "GO"
                    else {
                        "disposition": "NO_GO",
                        "summary": "Stop this change.",
                        "work_ready_brief": None,
                    }
                )
                done = t.complete_discovery(**overrides)
                self.check_discovery_ruling(t, done["id"], decision, None)

    def test_ask_human_retains_the_open_question_in_the_rendered_review(self):
        from tests.test_discovery_execution import (
            DiscoveryExecutionStorageTests,
            DiscoveryRuling,
            ruling_value,
        )

        t = self.fixture(DiscoveryExecutionStorageTests)
        execution, _ = t.prepare_coordinate()
        coordinator = t.create_role_run(execution, "coordinator")
        attempt = t.run_attempt(coordinator, complete=False)
        opened = t.database.open_interaction(
            coordinator["id"],
            kind=InteractionKind.QUESTION,
            recipient_krab_identity_id=t.decision_owner["id"],
            request_item_id="itm_" + "6" * 32,
            expected_run_version=attempt["run_version"],
        )
        t.database.submit_discovery_ruling(
            coordinator["id"],
            ruling=DiscoveryRuling.from_mapping(
                ruling_value(
                    disposition="ASK_HUMAN",
                    interaction_id=opened["id"],
                    work_ready_brief=None,
                )
            ),
            idempotency_key="ask-key-1",
        )
        self.check_discovery_ruling(t, execution["id"], "ASK_HUMAN", opened["id"])

    def check_discovery_ruling(self, t, execution_id, ruling, interaction_id):
        from magic_glass_box.recovery_review import review_page

        rows = isolated_inventory(self, t.database, "discovery-project")
        review = review_page("a" * 64, rows, {}, "first")
        (outcome,) = select(review["records"], "discovery_ruling")
        self.assertEqual(outcome["execution_id"], execution_id)
        self.assertEqual(outcome["interaction_id"], interaction_id)
        self.assertEqual(outcome["disposition"], "unknown")
        self.assertEqual(outcome.get("ruling_disposition"), ruling)
        if interaction_id:
            self.assertIn(
                interaction_id,
                [
                    row["id"]
                    for row in select(review["records"], "interaction")
                    if row["state"] == "open"
                ],
            )

    def test_manual_wake_retains_its_project_role_and_execution(self):
        from tests.test_workflow_policy import WorkflowPolicyStorageTests

        t = self.fixture(WorkflowPolicyStorageTests)
        t.activate()
        item = t.create_work_item("manual-wake")
        execution = t.start_activated(
            item, expected_activation_version=1, idempotency_key="manual-wake"
        )
        run = t.create_producer_run(execution, item)
        rows = isolated_inventory(self, t.database, "policy-project")
        (wake,) = select(rows, "manual_wake")
        self.assertEqual(wake["execution_id"], execution["id"])
        self.assertEqual(wake["run_id"], run["id"])
        self.assertEqual(wake["state"], "requested")

    def test_quota_retry_and_dispatch_slots_never_cross_projects(self):
        from magic_glass_box.provider import ProviderRateLimitError
        from tests.test_inference_dispatch_service import InferenceDispatchServiceTests
        from tests.test_provider_service import ProviderServiceTests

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
        rows = isolated_inventory(self, t.database, "box-project")
        (recovery,) = select(rows, "provider_recovery")
        self.assertEqual(recovery["run_id"], run["id"])
        self.assertEqual(recovery["state"], "active")
        self.assertEqual(recovery["invocation_id"], select(rows, "invocation")[0]["id"])

        p = self.fixture(ProviderServiceTests)
        booked = p.create_run()
        slot = p.database.reserve_provider_dispatch(
            booked["id"],
            "example-main",
            expected_grant_id=p.grant["id"],
            lease_seconds=30,
        )
        reserved = isolated_inventory(self, p.database, "box-project")
        (held,) = select(reserved, "provider_reservation")
        self.assertEqual(held["id"], slot["id"])
        self.assertEqual(held["run_id"], booked["id"])

    def test_failed_producer_ruling_requires_its_own_project(self):
        from tests.test_workflow_director import WorkflowDirectorTests

        t = self.fixture(WorkflowDirectorTests)
        execution = t.execution
        t.director().advance(execution["id"], expected_version=execution["version"])
        producer = t.database.find_workflow_run(execution["id"], 0, "producer")
        t.finish_run(
            producer,
            source_revision=producer["source_revision"],
            before="base\n",
            after="partial\n",
            exit_code=17,
        )
        self.assertTrue(
            t.director().advance(execution["id"], expected_version=execution["version"])
        )
        rows = isolated_inventory(self, t.database, "workflow-project")
        (ruling,) = select(rows, "workflow_ruling")
        self.assertEqual(ruling["execution_id"], execution["id"])
        self.assertEqual(ruling["state"], "open")
        self.assertEqual(ruling["ruling_kind"], "producer_failed")

    def test_target_hold_survives_a_pending_provider_landing(self):
        from tests.test_workflow_director import WorkflowDirectorTests

        t = self.fixture(WorkflowDirectorTests)
        waiting, _, _ = t.issue_activated_provider_landing(external_id="review-hold")
        hold = t.control.place_integration_target_hold(
            waiting["id"],
            expected_execution_version=waiting["version"],
            reason_summary="Regression before dispatch.",
            placed_by_handle="operator",
            idempotency_key="review-hold",
        )
        rows = isolated_inventory(self, t.database, "workflow-project")
        (entry,) = select(rows, "target_hold")
        self.assertEqual(entry["id"], hold["id"])
        self.assertEqual(entry["state"], "open")
        self.assertEqual(entry["workflow_execution_id"], waiting["id"])

    def test_uncertain_bound_effect_survives_unbinding_without_payloads(self):
        t = self.fixture(bindings.ProjectCapabilityBindingTests)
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
            owner_id="supervisor-one",
            expected_version=op["version"],
            lease_seconds=30,
        )
        db.fail_service_operation_attempt(
            dispatch["attempt"]["id"],
            owner_id="supervisor-one",
            expected_operation_version=dispatch["operation"]["version"],
            outcome="ambiguous",
            error_code="response_lost",
        )
        db.unbind_project_capability(
            binding["id"], expected_version=binding["version"], unbound_by=t.user["id"]
        )
        rows = isolated_inventory(self, db, "demo-project")
        (effect,) = select(rows, "service_operation")
        self.assertEqual(effect["state"], "uncertain")
        self.assertEqual(effect["id"], op["id"])
        (attempt,) = select(rows, "service_attempt")
        self.assertEqual(attempt["outcome"], "ambiguous")
        self.assertEqual(attempt["operation_id"], effect["id"])
        self.assertNotIn("receipt_json", attempt)
        self.assertNotIn("spec_json", json.dumps(rows))
        self.assertNotIn("idempotency_key", json.dumps(rows))

    def test_pending_planner_ruling_and_dispositions_have_evidence_links(self):
        from tests.test_work_planning_rulings import RulingOpeningTests

        t = self.fixture(RulingOpeningTests)
        _, selection = t.at_ceiling()
        self.assertTrue(t.open_ruling(selection))
        db = t.database
        rows = isolated_inventory(self, db, "planning-execution")
        (ruling,) = select(rows, "planning_ruling")
        self.assertEqual(ruling["state"], "open")
        self.assertEqual(ruling["selection_id"], selection["id"])
        self.assertEqual(len(select(rows, "plan_disposition")), 2)
        self.assertEqual(
            [p["id"] for p in select(rows, "plan")],
            [d["plan_id"] for d in select(rows, "plan_disposition")],
        )
        self.assertTrue(select(rows, "readiness"))
        self.assertNotIn("plan_json", json.dumps(rows))

    def test_unsettled_spend_stays_attached_to_the_original_run(self):
        from tests.test_inference_dispatch_service import InferenceDispatchServiceTests

        t = self.fixture(InferenceDispatchServiceTests)
        run = t.create_budgeted_run()
        db = t.database
        with patch.object(db, "finalize_provider_invocation"):
            t.control.invoke_provider(
                run["id"],
                grant_name="budget-main",
                request={"input": "sensitive prompt"},
            )
        rows = isolated_inventory(self, db, "box-project")
        (invocation,) = select(rows, "invocation")
        self.assertEqual(invocation["run_id"], run["id"])
        self.assertEqual(invocation["outcome"], "dispatching")
        self.assertEqual(invocation["reserved_microusd"], 10000)
        from magic_glass_box.recovery_review import review_page

        view = review_page("a" * 64, rows, {}, "first")
        self.assertEqual(
            select(view["records"], "invocation")[0]["attention"], "unsettled_resources"
        )
        self.assertNotIn("sensitive prompt", json.dumps(rows))
        self.assertNotIn("credential", json.dumps(rows))

    def test_provider_delivery_and_deferred_obligation_are_project_scoped(self):
        from tests.test_workflow_director import WorkflowDirectorTests

        t = self.fixture(WorkflowDirectorTests)
        completion = t.complete_activated_to_closeout(external_id="review-delivery")
        self.assertFalse(
            t.director().advance(
                completion["id"], expected_version=completion["version"]
            )
        )
        waiting = t.database.get_workflow_execution(completion["id"])
        t.control.declare_workflow_closeout(
            waiting["id"],
            expected_version=waiting["version"],
            declaration=t.deferred_declaration(),
            declared_by_handle="operator",
        )
        ready = t.database.get_workflow_execution(waiting["id"])
        self.assertTrue(
            t.director().advance(ready["id"], expected_version=ready["version"])
        )
        waiting = t.database.get_workflow_execution(waiting["id"])
        rows = isolated_inventory(self, t.database, "workflow-project")
        (completed,) = select(rows, "completion")
        self.assertEqual(completed["execution_id"], waiting["id"])
        (review,) = select(rows, "maintainer_review")
        self.assertEqual(review["decision"], "approved")
        self.assertEqual(review["policy_id"], completed["policy_id"])
        workflow = next(r for r in select(rows, "workflow") if r["id"] == waiting["id"])
        self.assertEqual(workflow["state"], waiting["state"])
        self.assertEqual(workflow["stage"], waiting["stage"])
        self.assertTrue(select(rows, "attempt"))
        (intent,) = select(rows, "provider_intent")
        self.assertEqual(intent["workflow_execution_id"], waiting["id"])
        effects = select(rows, "provider_effect")
        self.assertEqual({r["intent_id"] for r in effects}, {intent["id"]})
        (delivery,) = select(rows, "provider_landing")
        self.assertEqual(delivery["state"], "landed")
        (path,) = select(rows, "landed_path")
        self.assertEqual(path["receipt_id"], delivery["receipt_id"])
        (hold,) = select(rows, "closeout")
        self.assertEqual(hold["state"], "open")
        self.assertEqual(hold["workflow_execution_id"], waiting["id"])


class ReviewBoundsTests(unittest.TestCase):
    def test_published_record_limits_on_the_complete_inventory(self):
        from magic_glass_box.recovery_review import review_page
        from magic_glass_box.storage import recovery_records
        from magic_glass_box.storage.schema import SCHEMA

        rows = [{"kind": "log", "sequence": i + 1} for i in range(4096)]
        with (
            closing(sqlite3.connect(":memory:")) as db,
            patch.object(recovery_records, "_records", return_value=rows),
        ):
            db.executescript(SCHEMA)
            self.assertEqual(recovery_records.work_records(db, "project"), rows)
            view = review_page("a" * 64, rows, {}, "first")
            self.assertEqual(len(view["records"]), 64)
            self.assertEqual(view["page"]["count"], 64)
            rows.append({"kind": "log", "sequence": 4097})
            with self.assertRaisesRegex(ConflictError, "inventory.*4096 records"):
                recovery_records.work_records(db, "project")

    def test_published_byte_limits_include_array_delimiters(self):
        from magic_glass_box.recovery_review import review_page

        row = {"kind": "log", "untrusted_summary": ""}
        overhead = len(canonical_json([row | {"disposition": "unknown"}]).encode())
        row["untrusted_summary"] = "x" * (128 * 1024 - overhead)
        full = [row] * 32
        view = review_page("a" * 64, full, {}, "first")
        self.assertEqual(view["page"]["count"], 32)
        self.assertEqual(len(canonical_json(view["records"]).encode()), 128 * 1024)
        with self.assertRaisesRegex(ConflictError, "inventory.*4194304 bytes"):
            review_page("a" * 64, [*full, {"kind": "log"}], {}, "first")
        row["untrusted_summary"] += "x"
        with self.assertRaisesRegex(ConflictError, "one work record"):
            review_page("a" * 64, [row], {}, "first")

    def test_aggregate_limit_counts_every_array_including_multibyte_content(self):
        from magic_glass_box import recovery_review as review

        rows = [{"kind": "log", "untrusted_summary": "é"}] * 4
        one = len(canonical_json([rows[0] | {"disposition": "unknown"}]).encode())
        with (
            patch.object(review, "PAGE_BYTES", one - 1),
            self.assertRaises(ConflictError),
        ):
            review.review_page("a" * 64, rows[:1], {}, "first")
        pair = 2 * one - 1
        with (
            patch.object(review, "PAGE_BYTES", pair),
            patch.object(review, "MAX_BYTES", 2 * pair - 1),
            self.assertRaises(ConflictError),
        ):
            review.review_page("a" * 64, rows, {}, "first")
        for limit, pages in ((pair, 2), (pair - 1, 4)):
            with patch.object(review, "PAGE_BYTES", limit):
                view = review.review_page("a" * 64, rows, {}, "first")
                self.assertEqual(view["page"]["count"], pages)
        with patch.object(review, "PAGE_BYTES", one):
            with patch.object(review, "MAX_BYTES", 4 * one):
                first = review.review_page("a" * 64, rows, {}, "first")
                self.assertEqual(first["page"]["count"], 4)
                self.assertEqual(len(first["records"]), 1)
            with (
                patch.object(review, "MAX_BYTES", 4 * one - 1),
                self.assertRaises(ConflictError),
            ):
                review.review_page("a" * 64, rows, {}, "first")

    def test_attention_distinguishes_outstanding_work_from_settled_records(self):
        from magic_glass_box.recovery_review import review_page

        for kind, pending, settled, category in (
            ("escalation", "pending", "delivered", "outstanding_reminders"),
            ("escalation", "exhausted", "dismissed", "outstanding_reminders"),
            ("manual_wake", "requested", "expired", "pending_decisions"),
            ("manual_wake", "delivered", "acknowledged", "pending_decisions"),
            ("manual_wake", "escalated", "acknowledged", "pending_decisions"),
            ("planning_ruling", "open", "resolved", "pending_decisions"),
            ("supervisor_action", "pending", "succeeded", "scheduled_work"),
            ("queue", "refold_required", "cancelled", "unfinished_landings"),
            ("selection", "planned", "approved", "pending_decisions"),
            ("workflow_ruling", "open", "resolved", "pending_decisions"),
            ("supervisor_action", "claimed", "succeeded", "scheduled_work"),
            ("provider_recovery", "active", "cancelled", "scheduled_work"),
            ("run", "paused", "succeeded", "unfinished_runs"),
            ("queue", "awaiting_receipt", "landed", "unfinished_landings"),
            ("closeout", "open", "resolved", "open_obligations"),
            ("target_hold", "open", "lifted", "open_obligations"),
            ("provider_effect", "uncertain", "confirmed", "unsettled_effects"),
            ("service_operation", "throttled", "succeeded", "unsettled_effects"),
            ("provider_landing", "pending", "not_landed", "unsettled_effects"),
            ("landing_plan", "pending", "landed", "unsettled_effects"),
        ):
            with self.subTest(kind=kind):
                rows = [{"kind": kind, "state": s} for s in (pending, settled)]
                view = review_page("a" * 64, rows, {}, "first")
                self.assertEqual(view["attention"], {category: 1})
                self.assertEqual(view["records"][0]["attention"], category)
                self.assertNotIn("attention", view["records"][1])

    def test_reserved_and_ambiguous_resources_require_follow_up(self):
        from magic_glass_box.recovery_review import review_page

        rows = [
            {"kind": "provider_reservation", "run_id": "r1"},
            {"kind": "invocation", "outcome": "ambiguous"},
            {"kind": "invocation", "outcome": "succeeded"},
        ]
        view = review_page("a" * 64, rows, {}, "first")
        self.assertEqual(view["attention"], {"unsettled_resources": 2})
        self.assertNotIn("attention", view["records"][-1])

    def test_review_binds_in_place_state_on_every_page_and_refuses_partial_reads(self):
        from magic_glass_box import recovery_review as review

        rows = [
            {"kind": "interaction", "id": str(i), "state": "open", "version": 1}
            for i in range(5)
        ]
        digest = "a" * 64
        with patch.object(review, "PAGE_RECORDS", 2):
            first = review.review_page(digest, rows, {}, "first")
            self.assertEqual(first["attention"]["pending_decisions"], 5)
            self.assertEqual(first["page"]["count"], 3)
            self.assertNotIn("reconciliation_sha256", first)
            token = first["page"]["next"]
            second = review.review_page(digest, rows, {}, token)
            token = second["page"]["next"]
            third = review.review_page(digest, rows, {}, token)
            self.assertEqual(len(third["records"]), 1)
            self.assertIsNone(third["page"]["next"])
            self.assertEqual(len(third["reconciliation_sha256"]), 64)
            self.assertEqual(first["preflight_sha256"], digest)
            pages = [v["records"] for v in (first, second, third)]
            summary = {k: v for k, v in first.items() if k not in ("page", "records")}
            expected = content_sha256(
                canonical_json({"reconciliation_v1": summary, "pages": pages})
            )
            self.assertEqual(third["reconciliation_sha256"], expected)
            for num in (0, 1, 4):
                invalid = content_sha256(f"recovery-page-v1:{expected}:{num}")
                with self.subTest(num=num), self.assertRaises(ConcurrentUpdateError):
                    review.review_page(digest, rows, {}, invalid)
            for num in (0, 3, 4):
                with self.subTest(num=num), self.assertRaises(ConcurrentUpdateError):
                    changed = [
                        r | {"version": 2} if i == num else r
                        for i, r in enumerate(rows)
                    ]
                    review.review_page(digest, changed, {}, token)
            rows[0]["state"] = "answered"
            with self.assertRaises(ConcurrentUpdateError):
                review.review_page(digest, rows, {}, token)
            with (
                patch.object(review, "PAGE_BYTES", 10),
                self.assertRaises(ConflictError),
            ):
                review.review_page(digest, rows, {}, "first")
            with (
                patch.object(review, "MAX_BYTES", 150),
                self.assertRaises(ConflictError),
            ):
                review.review_page(digest, rows, {}, "first")

    def test_visible_metadata_can_disprove_an_over_budget_claim(self):
        from magic_glass_box.recovery_review import review_page

        expected = {"mode": "100755", "size": 10, "sha256": "a" * 64}
        large = {"mode": "100755", "size": 10, "unavailable": "over_budget"}
        claims = {
            "removed": None,
            "changed": expected,
            "size": expected,
            "unread": expected,
            "sub/x": None,
        }
        evidence = {
            "removed": large,
            "changed": large | {"mode": "100644"},
            "size": large | {"size": 11},
            "unread": large,
            "sub/x": {"unavailable": "inside_submodule"},
        }
        rows = [
            {"kind": "landed_path", "path": path, "expected": want}
            for path, want in claims.items()
        ]
        view = review_page("a" * 64, rows, evidence, "first")
        self.assertEqual(
            view["path_counts"], {"confirmed": 0, "contradicted": 3, "unknown": 2}
        )
        self.assertEqual(
            [r["disposition"] for r in view["records"]],
            ["contradicted"] * 3 + ["unknown"] * 2,
        )
        self.assertEqual(view["attention"]["inspect_paths"], 5)

    def test_deletion_symlink_and_unknown_blob_are_distinct(self):
        from magic_glass_box.recovery_review import review_page

        link = hashlib.sha256(b"target").hexdigest()
        expected = {"mode": "120000", "size": 6, "sha256": link}
        actual = expected | {"oid": "a" * 40}
        for want, seen, status in (
            (None, None, "confirmed"),
            (None, actual, "contradicted"),
            (expected, None, "contradicted"),
            (expected, actual, "confirmed"),
            (expected, actual | {"mode": "100644"}, "contradicted"),
            (expected, {"unavailable": "over_budget"}, "unknown"),
        ):
            row = {"kind": "landed_path", "path": "link", "expected": want}
            with self.subTest(want=want, seen=seen):
                view = review_page("a" * 64, [row], {"link": seen}, "first")
                self.assertEqual(view["records"][0]["disposition"], status)
                self.assertEqual(view["path_counts"][status], 1)
                self.assertEqual(
                    view["attention"].get("inspect_paths", 0),
                    int(status != "confirmed"),
                )
                self.assertNotIn("disposition", row)


class PathEvidenceTests(unittest.TestCase):
    def test_published_blob_limits_accept_exactly_the_last_read(self):
        self.check_budget([bytes([n]) for n in range(129)])
        self.check_budget([b"x" * (8 * 1024 * 1024), b"y"])

    def check_budget(self, data):
        from magic_glass_box.recovery_review import replacement_paths

        blobs = {
            hashlib.sha256(f"blob {len(value)}\0".encode() + value).hexdigest(): value
            for value in data
        }
        paths = [f"file-{i:03d}" for i in range(len(data))]
        listing = b"".join(
            f"100644 blob {oid} {len(blobs[oid])}\t{path}\0".encode()
            for oid, path in zip(blobs, paths, strict=True)
        )
        reads = []

        def read(*args, limit):
            if args[0] == "ls-tree":
                return listing
            reads.append(args[2])
            return blobs[args[2]]

        # Reaching a read limit does not erase later observations.
        seen = replacement_paths(read, "1" * 64, {*paths, "z-missing"})
        self.assertIsNone(seen["z-missing"])
        self.assertEqual(reads, list(blobs)[:-1])
        self.assertIn("sha256", seen[paths[-2]])
        self.assertEqual(seen[paths[-1]]["unavailable"], "over_budget")

    def test_bytes_are_shared_across_distinct_blobs(self):
        from magic_glass_box import recovery_review as review

        data = [b"abc", b"def"]
        oids = [hashlib.sha256(b"blob 3\0" + b).hexdigest() for b in data]
        calls = []

        def read(*args, limit):
            if args[0] == "ls-tree":
                return b"".join(
                    f"100644 blob {oid} 3\t{n}\0".encode() for n, oid in enumerate(oids)
                )
            calls.append(args[2])
            return data[oids.index(args[2])]

        with patch.object(review, "MAX_BLOB_BYTES", 5):
            seen = review.replacement_paths(read, "1" * 64, {"0", "1"})
        self.assertEqual(calls, [oids[0]])
        self.assertEqual(seen["1"]["unavailable"], "over_budget")

    def test_blob_identity_size_reuse_and_opaque_descendants(self):
        for algorithm in ("sha1", "sha256"):
            with self.subTest(algorithm=algorithm):
                self.check_reader(algorithm)

    def check_reader(self, algorithm):
        from magic_glass_box import recovery_review as review

        blob = hashlib.new(algorithm, b"blob 3\0abc").hexdigest()
        empty = hashlib.new(algorithm, b"blob 0\0").hexdigest()
        tree = "3" * len(blob)
        listing = (
            f"040000 tree {tree} -\tdir\0"
            f"100755 blob {blob} 3\tdir/x\0"
            f"100644 blob {empty} 0\tempty\0"
            f"120000 blob {blob} 3\tlink\0"
            f"160000 commit {tree} -\tmod\0"
        ).encode()
        paths = {
            "dir",
            "dir/x",
            "empty",
            "link",
            "missing",
            "mod",
            "mod/x",
            "mod/deep/file",
        }
        calls = []

        def read(*args, limit):
            calls.append((args, limit))
            if args[0] == "ls-tree":
                return listing
            return {blob: b"abc", empty: b""}[args[2]]

        self.assertEqual(review.replacement_paths(read, tree, set()), {})
        self.assertEqual(calls, [])
        with (
            self.subTest(algorithm=algorithm),
            patch.object(review, "MAX_BLOB_BYTES", 3),
            patch.object(review, "MAX_BLOBS", 2),
        ):
            seen = review.replacement_paths(read, tree, paths)
            self.assertEqual(
                calls,
                [
                    (
                        ("ls-tree", "-r", "-t", "-z", "-l", "--full-tree", tree),
                        review.MAX_TREE_BYTES,
                    ),
                    (("cat-file", "blob", blob), 3),
                    (("cat-file", "blob", empty), 0),
                ],
            )
            self.assertEqual(seen["dir"], {"mode": "040000", "oid": tree})
            self.assertEqual(seen["mod"], {"mode": "160000", "oid": tree})
            self.assertIsNone(seen["missing"])
            self.assertEqual(seen["mod/x"], {"unavailable": "inside_submodule"})
            self.assertEqual(seen["mod/deep/file"], seen["mod/x"])
            self.assertEqual(
                seen["dir/x"],
                {
                    "mode": "100755",
                    "size": 3,
                    "oid": blob,
                    "sha256": hashlib.sha256(b"abc").hexdigest(),
                },
            )
            self.assertEqual(seen["link"], seen["dir/x"] | {"mode": "120000"})
            self.assertEqual(seen["empty"]["sha256"], hashlib.sha256(b"").hexdigest())
        for cap, n, unknown in (
            ("MAX_BLOBS", 1, "empty"),
            ("MAX_BLOB_BYTES", 2, "dir/x"),
        ):
            with self.subTest(cap=cap), patch.object(review, cap, n):
                seen = review.replacement_paths(read, tree, paths)
                self.assertEqual(seen[unknown]["unavailable"], "over_budget")
                self.assertNotIn("sha256", seen[unknown])

    def test_incomplete_or_substituted_bytes_abort_the_review(self):
        from magic_glass_box.recovery_review import replacement_paths

        for size, data in ((3, b"xyz"), (3, b"ab"), (4, b"abc")):

            def read(*args, limit, size=size, data=data):
                if args[0] == "ls-tree":
                    oid = hashlib.sha1(
                        f"blob {size}\0abc".encode(), usedforsecurity=False
                    ).hexdigest()
                    return f"100644 blob {oid} {size}\tx\0".encode()
                return data

            with (
                self.subTest(size=size, data=data),
                self.assertRaisesRegex(WorkspaceError, "incomplete"),
            ):
                replacement_paths(read, "1" * 40, {"x"})

    def test_manifest_deletion_link_and_executable(self):
        from magic_glass_box.storage.recovery_records import _expected

        self.assertIsNone(_expected(None))
        text = "réel"
        facts = {"sha256": hashlib.sha256(text.encode()).hexdigest(), "size": 5}
        self.assertEqual(
            _expected({"kind": "symlink", "target": text}), facts | {"mode": "120000"}
        )
        for mode, git_mode in ((0o755, "100755"), (0o644, "100644")):
            self.assertEqual(
                _expected(facts | {"kind": "file", "mode": mode}),
                facts | {"mode": git_mode},
            )
