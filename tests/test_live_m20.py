from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from magic_glass_box.work_planning import WorkPlan, WorkReadinessAssessment
from scripts import check_live_m20 as proof
from scripts import m20_proof_worker as worker


class PlannerTests(unittest.TestCase):
    def test_prepare_selects_the_python_313_image_or_an_explicit_override(self):
        for extra, image in (
            ([], "magic-glass-box/m20-proof:py313"),
            (["--image", "worker:other"], "worker:other"),
        ):
            with (
                self.subTest(image=image),
                patch("sys.argv", ["proof", "prepare", "--state", "state", *extra]),
                patch.object(proof, "prepare", return_value={}) as prepare,
                patch("builtins.print"),
            ):
                proof.main()
                prepare.assert_called_once_with(Path("state").absolute(), image)

    def test_refinement_names_the_missing_decision_and_cannot_produce_a_plan(self):
        incomplete = worker.assess({"acceptance_criteria": []})
        parsed = WorkReadinessAssessment.from_mapping(incomplete)
        self.assertEqual(parsed.verdict, "needs_refinement")
        self.assertIn("blank", parsed.missing_information[0])
        incomplete_run = {
            "planning_assignment": {"feedback": None, "plan_sequence": 1},
            "work_item": {"acceptance_criteria": []},
        }
        calls = []

        def exchange(operation, payload):
            calls.append((operation, payload))
            return {"agent_action": "exit"}

        worker.plan(incomplete_run, exchange)
        self.assertEqual([x[0] for x in calls], ["planning.readiness.submit"])
        self.assertEqual(calls[0][1]["assessment"], incomplete)

    def test_correction_keeps_the_prior_scope_and_addresses_feedback(self):
        ready = worker.assess({"acceptance_criteria": proof.CRITERIA})
        self.assertEqual(
            WorkReadinessAssessment.from_mapping(ready).verdict, "work_ready"
        )
        first = worker.proposal(None)
        note = "Test whitespace-only input including a tab."
        feedback = {
            "plan": first,
            "disposition": {"decision": "changes_requested", "details": [note]},
        }
        revised = worker.proposal(feedback)
        self.assertEqual(revised["scope"], first["scope"])
        self.assertNotIn(note, first["sad_path_checks"])
        self.assertIn(note, revised["sad_path_checks"])
        self.assertNotEqual(
            WorkPlan.from_mapping(revised).digest, WorkPlan.from_mapping(first).digest
        )
        with self.assertRaises(ValueError):
            worker.proposal(
                {"plan": first, "disposition": {"decision": "approved", "details": []}}
            )

    def test_producer_runs_red_then_green_and_reviewer_refuses_incomplete_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "labels.py").write_text(proof.BASELINE)
            with self.assertRaises(RuntimeError):
                worker.check_candidate(repo)
            worker.produce(repo)
            worker.check_candidate(repo)
            (repo / "labels.py").write_text(proof.BASELINE)
            with self.assertRaises(RuntimeError):
                worker.check_candidate(repo)
            with self.assertRaises(RuntimeError):
                worker.produce(repo)

    def test_proof_never_reinitializes_a_preexisting_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "control-plane.db"
            marker.write_bytes(b"an unrelated database")
            with self.assertRaises(FileExistsError):
                proof.prepare(root, "unused")
            self.assertEqual(marker.read_bytes(), b"an unrelated database")

    def test_start_replays_original_pins_after_review_appends_to_thread(self):
        selection = {
            "configuration_name": "default",
            "configuration_version": 1,
            "project_key": proof.PROJECT,
            "work_item_id": "wki_label",
            "work_item_version_id": "wiv_second",
            "context_version_id": "ctx_initial",
            "thread_generation": 1,
            "thread_version": 1,
            "source_revision": "b" * 40,
        }
        with (
            patch.object(proof, "cli") as invoke,
            patch.object(proof, "Database") as db,
        ):
            db.return_value.get_project.return_value = {
                "context_version_id": "ctx_initial"
            }
            invoke.return_value = {
                "id": "wki_label",
                "work_item_version_id": "wiv_second",
                "work_thread": {"generation": 1, "version": 2},
            }
            proof.start(Path("fixture"), selection, refuse=False)
        invoke.assert_called_once_with(
            Path("fixture"),
            "workflow",
            "start",
            "default",
            "--project",
            proof.PROJECT,
            "--work-item",
            "wki_label",
            "--source-revision",
            "b" * 40,
            "--expected-configuration-version",
            "1",
            "--expected-context-version",
            "ctx_initial",
            "--expected-work-item-version",
            "wiv_second",
            "--expected-thread-generation",
            "1",
            "--expected-thread-version",
            "1",
            "--requested-by",
            "owner",
            "--idempotency-key",
            "label-implementation",
            refusal=None,
        )

    def test_exact_decision_required_to_resume(self):
        row = {
            "state": "planned",
            "version": 3,
            "current_plan": {"sequence": 1, "id": "p1"},
            "current_disposition": None,
            "stale_reasons": [],
            "approval_effective": False,
        }
        with self.assertRaises(RuntimeError):
            proof.require_decision(row, "changes_requested", 1)
        for sequence, decision, other in (
            (1, "changes_requested", "approved"),
            (2, "approved", "changes_requested"),
        ):
            plan = {"sequence": sequence, "id": f"p{sequence}"}
            recorded = {
                "decision": decision,
                "plan_id": plan["id"],
                "recorded_by": "owner",
            }
            valid = row | {
                "state": decision,
                "current_plan": plan,
                "current_disposition": recorded,
                "approval_effective": decision == "approved",
            }
            proof.require_decision(valid, decision, sequence)
            for change in (
                {"state": other},
                {"stale_reasons": ["project_context"]},
                {"approval_effective": not valid["approval_effective"]},
                {"current_plan": None},
                {"current_plan": plan | {"sequence": sequence + 1}},
                {"current_disposition": None},
                {"current_disposition": recorded | {"recorded_by": "planner"}},
                {"current_disposition": recorded | {"plan_id": "another-plan"}},
                {"current_disposition": recorded | {"decision": other}},
            ):
                with (
                    self.subTest(decision=decision, change=change),
                    self.assertRaisesRegex(
                        RuntimeError,
                        f"owner's {decision} decision on current plan {sequence}",
                    ),
                ):
                    proof.require_decision(valid | change, decision, sequence)

    def test_evidence_requires_exact_binding_head_and_separate_maintainer_gate(self):
        binding = {"plan_id": "plan", "plan_sha256": "a" * 64}
        candidate = {
            "id": "candidate",
            "head_revision": "b" * 40,
            "plan_binding": binding,
        }
        readiness = {
            "ready": False,
            "gates": [
                {"kind": "independent_review", "state": "passed"},
                {"kind": "local_validation", "state": "passed"},
                {"kind": "maintainer_review", "state": "pending"},
            ],
        }
        evidence = [
            dict(
                kind=kind,
                outcome="passed",
                candidate_id="candidate",
                head_revision="b" * 40,
                plan_binding=binding,
            )
            for kind in ("local_validation", "independent_review")
        ]
        proof.verify_evidence(binding, candidate, readiness, evidence)
        for foreign in (
            None,
            binding | {"plan_id": "other"},
            binding | {"plan_sha256": "c" * 64},
        ):
            with (
                self.subTest(binding=foreign),
                self.assertRaisesRegex(RuntimeError, "candidate lost plan approval"),
            ):
                proof.verify_evidence(
                    binding, candidate | {"plan_binding": foreign}, readiness, evidence
                )
        for change in (
            {"outcome": "failed"},
            {"candidate_id": "other"},
            {"head_revision": "c" * 40},
            {"plan_binding": None},
        ):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                proof.verify_evidence(
                    binding, candidate, readiness, [evidence[0] | change, evidence[1]]
                )
        with self.assertRaises(RuntimeError):
            proof.verify_evidence(binding, candidate, readiness, evidence[:1])
        with self.assertRaisesRegex(RuntimeError, "one independent review"):
            proof.verify_evidence(binding, candidate, readiness, [evidence[0]] * 2)
        for gate in readiness["gates"]:
            gates = [
                g | {"state": "failed"} if g is gate else g for g in readiness["gates"]
            ]
            with (
                self.subTest(gate=gate),
                self.assertRaisesRegex(
                    RuntimeError, "maintainer review must remain pending"
                ),
            ):
                proof.verify_evidence(
                    binding, candidate, readiness | {"gates": gates}, evidence
                )
        with self.assertRaises(RuntimeError):
            proof.verify_evidence(
                binding, candidate, readiness | {"ready": True}, evidence
            )
        with self.assertRaises(RuntimeError):
            proof.verify_evidence(
                binding,
                candidate,
                readiness | {"gates": readiness["gates"][:2]},
                evidence,
            )
