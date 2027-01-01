"""Fork one approved state, observe the same Git change with and without admission."""

from __future__ import annotations

from contextlib import closing

from magic_glass_box.db import ConflictError, Database
from magic_glass_box.domain import ProjectContext
from magic_glass_box.service import ControlPlane
from magic_glass_box.workspace import GitSnapshotter
from tests import test_baseline_delta as delta
from tests import test_baseline_dispatch as dispatch
from tests import test_integration_queue as queue
from tests.test_baseline_dispatch import PROJECT, DispatchFixture


class BaselineExitTests(DispatchFixture):
    request = dispatch.RunDriftTests.request
    dispatch = dispatch.RunDriftTests.dispatch
    policy_spec = staticmethod(queue.IntegrationGoldenPathTests.policy_spec)
    _candidate = queue.IntegrationGoldenPathTests._candidate
    _policy = queue.IntegrationGoldenPathTests._policy

    def prepare_replay(self):
        def files(major):
            return {
                "pyproject.toml": (
                    f'[project]\ndependencies=["demo>={major}"]\n'
                ).encode(),
                "uv.lock": b'[[package]]\nname="demo"\nversion="1.4"\n',
            }

        revision = delta.DeltaTests.revision
        a = revision(self.remote, files(1))
        b = revision(self.remote, files(2), a.head)
        self.remote.a = self.a = self.base = self.SOURCE_REVISION = a.head
        self.remote.point(self.a)
        self.repository = self.root / "local"
        self.git_binary = GitSnapshotter().binary
        queue.git(
            self.git_binary,
            "clone",
            "--quiet",
            str(self.remote.source),
            str(self.repository),
        )
        self.user = self.operator
        self.project = self.database.add_project_context(
            PROJECT,
            ProjectContext.from_mapping(
                self.project["context"] | {"repository_path": str(self.repository)}
            ),
            self.operator["id"],
        )
        self.candidates = queue.GitCandidateStore(
            self.root / "candidates", binary=self.git_binary
        )
        self.plan, self.run_id, self.attempt = self.dispatch()
        _, candidate = self._candidate(
            "result", "output\n", "7", project_key=PROJECT, profile="Producer"
        )
        self.pid = self._policy(candidate)["id"]
        self.qid = self.database.enqueue_integration(
            self.pid, created_by=self.user["id"]
        )["id"]
        self.remote.point(b.head)
        return a, b

    def test_identical_advance_agrees_across_plan_worker_review_and_queue(self):
        a, b = self.prepare_replay()
        for admit in (False, True):
            with self.subTest(admit=admit):
                # Both decisions start with identical object IDs.
                self.database_path = self.root / f"replay-{admit}.db"
                db = Database(self.database_path)
                db.initialize()
                with (
                    closing(self.database.connect()) as old,
                    closing(db.connect()) as new,
                ):
                    old.backup(new)
                control = ControlPlane(db)
                observed = control.observe_project(
                    PROJECT, source=self.remote.source, baseline=a.head
                )
                args = dict(
                    source=self.remote.source,
                    observation=observed["sequence"],
                    recorded_by="operator",
                )
                preview = control.preview_baseline(PROJECT, **args)
                comparison = preview["delta"]
                self.assertEqual(
                    comparison["before"]["pyproject.toml"]["dependencies"], ["demo>=1"]
                )
                self.assertEqual(
                    comparison["after"]["pyproject.toml"]["dependencies"], ["demo>=2"]
                )
                self.assertEqual(
                    comparison["after"]["uv.lock"]["packages"],
                    [{"name": "demo", "version": "1.4"}],
                )
                self.assertEqual(comparison["runtime"], "unmeasured")
                if admit:
                    decision = control.decide_baseline(
                        PROJECT,
                        **args,
                        decision="admit",
                        preview_sha256=preview["preview_sha256"],
                    )
                    receipt = self.request(
                        self.run_id,
                        "baseline.acknowledge",
                        decision_sequence=decision["sequence"],
                        head=b.head,
                        tree=b.tree,
                    )
                    self.assertTrue(receipt["ok"], receipt)
                    self.assertEqual(
                        receipt["result"]["attempt_id"], self.attempt["id"]
                    )
                self.check_views(db, a, b, admit, observed)
                # Reopen with the same upstream path but no target ref to read.
                self.remote.git("update-ref", "-d", "refs/heads/main")
                db = Database(self.database_path)
                db.initialize()
                control = ControlPlane(db)
                gap = control.observe_project(
                    PROJECT, source=self.remote.source, baseline=a.head
                )
                self.assertEqual(gap["classification"], "unknown")
                self.assertIsNone(gap["remote"])
                self.assertEqual(gap["previous_remote"], observed["remote"])
                with self.assertRaises(ConflictError):
                    control.preview_baseline(
                        PROJECT, **(args | {"observation": gap["sequence"]})
                    )
                self.check_views(db, a, b, admit, gap)
                self.remote.point(b.head)

    def check_views(self, db, a, b, admit, observation):
        control = ControlPlane(db)
        state = db.get_work_planning_selection(self.plan["id"])
        snapshot = control.control_room_snapshot()
        run = next(row for row in snapshot["runs"] if row["id"] == self.run_id)
        self.assertEqual(run["source_revision"], a.head)
        self.assertEqual(run["state"], "running")
        self.assertEqual(state["current_disposition"], self.plan["current_disposition"])
        self.assertEqual(state["selected_baseline"]["head"], a.head)
        expected = b if admit else a
        gate = db.gate_readiness(self.pid)
        item = db.get_integration_queue_item(self.qid)
        report = control.candidate_comparison(self.pid, candidate_store=self.candidates)
        self.assertTrue(report["complete"], report)
        self.assertEqual(report["base_revision"], a.head)
        self.assertIn("+output", report["untrusted_patch"])
        self.assertNotIn("demo>=2", report["untrusted_patch"])
        for obj in (snapshot["projects"][0], gate, item, report["target"]):
            self.assertEqual(obj["observation"], observation)
        for obj in (
            snapshot["projects"][0],
            snapshot["gate_policies"][0],
            snapshot["planning_selections"][0],
            snapshot["integration_queue"][0],
            gate,
            item,
            state,
            report["target"],
        ):
            self.assertEqual(obj["admitted_baseline"]["head"], expected.head)
            self.assertEqual(obj["admitted_baseline"]["tree"], expected.tree)
            if "stale_reasons" in obj:
                self.assertEqual(
                    obj["stale_reasons"], ["project_baseline"] if admit else []
                )
        self.assertEqual(state["approval_effective"], not admit)
        self.assertEqual(gate["ready"], not admit)
        self.assertEqual(item["state"], "refold_required" if admit else "queued")
        self.assertEqual(item["current_revision"], expected.head)
