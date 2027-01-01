"""Exercise baseline decisions across real candidate, review and landing records."""

from __future__ import annotations

import unittest

from magic_glass_box.db import ConflictError, Database
from magic_glass_box.service import ControlPlane
from tests import test_integration_queue as queue
from tests.test_baseline import BaselineFixture


class LandingFixture(unittest.TestCase):
    policy_spec = staticmethod(queue.IntegrationGoldenPathTests.policy_spec)
    _candidate = queue.IntegrationGoldenPathTests._candidate
    _policy = queue.IntegrationGoldenPathTests._policy
    _landing_provider = queue.ProviderLandingLedgerTests._landing_provider

    def setUp(self):
        queue.IntegrationGoldenPathTests.setUp(self)
        self.policy = self._policy(self.candidate_a)
        self.pid = self.policy["id"]
        self.actor = self.user["id"]
        self.item = self.database.enqueue_integration(self.pid, created_by=self.actor)
        self.qid = self.item["id"]
        self.new = self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit-tree",
            "HEAD^{tree}",
            "-p",
            self.base,
            "-m",
            "Same tree, new commit",
        )
        self.git("push", "--quiet", "origin", self.new + ":refs/heads/main")

    def git(self, *args):
        return queue.git(self.git_binary, *args, cwd=self.repository)

    def decision_args(self):
        observed = self.control.observe_project(
            "project", source=self.remote, baseline=self.base
        )
        args = dict(
            source=self.remote, observation=observed["sequence"], recorded_by="operator"
        )
        digest = self.control.preview_baseline("project", **args)["preview_sha256"]
        return args | {"preview_sha256": digest}

    def decide(self, choice="admit"):
        return self.control.decide_baseline(
            "project", **self.decision_args(), decision=choice
        )

    def claim(self, item):
        return self.database.claim_integration_item(
            item["id"],
            owner_id="builder",
            expected_version=item["version"],
            lease_seconds=90,
        )

    def issue(self, claimed, provider=False):
        kw = dict(
            owner_id="builder",
            expected_version=claimed["version"],
            issued_by=self.actor,
        )
        if provider:
            return self.database.issue_provider_landing(
                self.qid,
                resource_id="42",
                parameters={
                    "assurance": "head_enforced",
                    "integration_ref": "refs/heads/main",
                    "merge_method": "squash",
                },
                **kw,
            )
        return self.control.issue_landing_plan(
            self.qid,
            remote="origin",
            owner_id="builder",
            expected_version=claimed["version"],
            issued_by_handle="operator",
            result_store=self.results,
            candidate_store=self.candidates,
        )

    def restart(self):
        self.database = Database(self.database.path)
        self.database.initialize()
        self.control = ControlPlane(self.database)

    def queued(self):
        return self.database.get_integration_queue_item(self.qid)


class LandingTests(LandingFixture):
    def test_same_advance_declined_then_admitted_keeps_evidence_but_blocks_use(self):
        before = self.database.gate_readiness(self.pid)
        self.assertTrue(before["ready"])
        self.decide("decline")
        for current, original in (
            (self.database.gate_readiness(self.pid), before),
            (self.queued(), self.item),
        ):
            self.assertEqual(current["observation"]["remote"]["head"], self.new)
            self.assertEqual(current["admitted_baseline"]["head"], self.base)
            self.assertEqual(
                current, original | {"observation": current["observation"]}
            )
        move = self.decide()
        self.restart()
        after = self.database.gate_readiness(self.pid)
        self.assertFalse(after["ready"])
        self.assertEqual(after["gates"], before["gates"])
        self.assertEqual(after["policy_id"], self.pid)
        for field in ("candidate_id", "integration_ref", "policy_revision"):
            self.assertEqual(after[field], self.policy[field])
        self.assertEqual(after["required_count"], 1)
        (evidence,) = self.database.list_gate_evidence(self.pid)
        self.assertEqual(after["gates"][0]["evidence_id"], evidence["id"])
        self.assertEqual(after["gates"][0]["recorded_at"], evidence["created_at"])
        self.assertEqual(after["admitted_baseline"]["sequence"], move["sequence"])
        self.assertEqual(after["admitted_baseline"]["head"], self.new)
        self.assertIn("project_baseline", after["stale_reasons"])
        self.assertEqual(after["expected_base_revision"], self.base)
        snapshot = self.control.control_room_snapshot()
        policy = next(p for p in snapshot["gate_policies"] if p["id"] == self.pid)
        self.assertFalse(policy["ready"])
        item = next(q for q in snapshot["integration_queue"] if q["id"] == self.qid)
        self.assertFalse(item["gates_ready"])
        for row in (policy, item, self.queued()):
            self.assertEqual(row["admitted_baseline"], after["admitted_baseline"])
            self.assertEqual(row["stale_reasons"], after["stale_reasons"])

    def test_move_after_claim_blocks_new_manual_authority(self):
        claim = self.claim(self.item)
        self.decide()
        with self.assertRaises(ConflictError):
            self.issue(claim)
        self.assertEqual(self.queued()["state"], "refold_required")

    def test_move_after_claim_blocks_new_provider_authority(self):
        self._landing_provider()
        claim = self.claim(self.item)
        self.decide()
        with self.assertRaises(ConflictError):
            self.issue(claim, True)
        self.assertEqual(self.queued()["state"], "refold_required")

    def test_refold_requires_fresh_evidence_on_admitted_head(self):
        self.claim(self.item)
        movement = self.decide()
        stale = self.queued()
        self.assertEqual(stale["state"], "refold_required")
        self.assertEqual(stale["current_revision"], self.new)
        self.assertIsNone(stale["owner_id"])
        self.assertEqual(
            stale["events"][-1]["metadata"],
            {"baseline_decision": movement["sequence"], "new_base_revision": self.new},
        )
        with self.assertRaisesRegex(ConflictError, "refold"):
            self.claim(stale)
        self.decide()
        self.assertEqual(self.queued()["version"], stale["version"])
        fold = self.control.refold_integration_item(
            self.qid,
            expected_version=stale["version"],
            created_by_handle="operator",
            result_store=self.results,
            candidate_store=self.candidates,
        )
        manifest = queue.GatePolicyManifest.bind_revision(
            self.candidate_a,
            fold["manifest"],
            default_branch="main",
            policy=self.policy_spec(),
        )
        policy = self.database.create_gate_policy(manifest, created_by=self.actor)
        self.assertFalse(self.database.gate_readiness(policy["id"])["ready"])
        new = self._policy(self.candidate_a, fold=fold)
        self.assertEqual(policy, new)
        active = self.control.activate_integration_fold(
            self.qid,
            fold_id=fold["id"],
            policy_id=new["id"],
            expected_version=stale["version"],
            actor_handle="operator",
        )
        issued = self.issue(self.claim(active))
        self.assertEqual(issued["plan"]["expected_base_revision"], self.new)
        self.assertFalse(self.database.gate_readiness(self.pid)["ready"])

    def readmit(self, revision):
        queue.git(
            self.git_binary,
            f"--git-dir={self.remote}",
            "update-ref",
            "refs/heads/main",
            revision,
        )
        self.decide()

    def test_return_to_original_base_does_not_revive_prior_evidence(self):
        self.decide()
        self.readmit(self.base)
        self.assertFalse(self.database.gate_readiness(self.pid)["ready"])
        self.assertEqual(self.queued()["state"], "refold_required")

    def test_delayed_enqueue_after_return_to_same_commit_requires_a_refold(self):
        other = self._policy(self.candidate_b)
        self.decide()
        self.readmit(self.base)
        self.restart()
        queued = self.database.enqueue_integration(other["id"], created_by=self.actor)
        self.assertEqual(queued["current_revision"], self.base)
        self.assertEqual(queued["state"], "refold_required")
        self.assertIn("project_baseline", queued["stale_reasons"])

    def test_return_to_same_commit_cannot_activate_an_earlier_fold_policy(self):
        self.decide()
        fold = self.control.refold_integration_item(
            self.qid,
            expected_version=self.queued()["version"],
            created_by_handle="operator",
            result_store=self.results,
            candidate_store=self.candidates,
        )
        policy = self._policy(self.candidate_a, fold=fold)
        self.assertTrue(self.database.gate_readiness(policy["id"])["ready"])
        self.readmit(self.base)
        self.readmit(self.new)
        self.restart()
        stale = self.queued()
        self.assertEqual(stale["current_revision"], fold["manifest"]["base_revision"])
        self.assertFalse(self.database.gate_readiness(policy["id"])["ready"])
        with self.assertRaisesRegex(ConflictError, "fresh gate policy required"):
            self.control.activate_integration_fold(
                self.qid,
                fold_id=fold["id"],
                policy_id=policy["id"],
                expected_version=stale["version"],
                actor_handle="operator",
            )
        self.assertEqual(self.queued(), stale)

    def test_delayed_enqueue_needs_fresh_fold(self):
        other = self._policy(self.candidate_b)
        self.decide()
        queued = self.database.enqueue_integration(other["id"], created_by=self.actor)
        self.assertEqual(queued["state"], "refold_required")
        self.assertEqual(queued["current_revision"], self.new)

    def test_issued_authority_can_still_settle_without_reopening_closed_work(self):
        issued = self.issue(self.claim(self.item))
        plan = queue.LandingPlan.from_mapping(issued["plan"])
        self.decide()
        self.assertEqual(self.queued()["state"], "awaiting_receipt")
        outcome = self.control.record_landing_receipt(
            {
                "schema_version": 1,
                "plan_id": issued["id"],
                "request_sha256": plan.digest,
                "nonce": issued["nonce"],
                "outcome": "landed",
                "observed_revision": plan.head_revision,
            },
            recorded_by_handle="operator",
        )
        self.assertEqual(outcome["queue_item"]["state"], "landed")
        historical = self.queued()
        self.decide()
        refreshed = self.queued()
        for key in ("events", "version", "landed_receipt_id", "state", "landed_at"):
            self.assertEqual(refreshed[key], historical[key])
        self.assertEqual(refreshed["current_revision"], self.new)
        self.assertNotIn("landing_reconciliation", refreshed["stale_reasons"])
        self.assertFalse(self.database.gate_readiness(self.pid)["ready"])

    def test_admission_after_a_landing_preserves_the_completed_queue_and_receipt(self):
        issued = self.issue(self.claim(self.item))
        plan = queue.LandingPlan.from_mapping(issued["plan"])
        request = {
            "schema_version": 1,
            "plan_id": issued["id"],
            "request_sha256": plan.digest,
            "nonce": issued["nonce"],
            "outcome": "landed",
            "observed_revision": plan.head_revision,
        }
        self.control.record_landing_receipt(request, recorded_by_handle="operator")
        history = self.queued()
        self.decide()
        self.assertEqual(self.queued()["state"], "landed")
        self.assertEqual(self.queued()["events"], history["events"])
        self.assertEqual(self.queued()["current_revision"], self.new)
        self.assertEqual(
            self.queued()["landed_receipt_id"], history["landed_receipt_id"]
        )

    def test_receipt_after_tip_check_cannot_be_rewound_by_admission(self):
        from unittest.mock import patch

        from magic_glass_box.storage import baseline_admission

        issued = self.issue(self.claim(self.item))
        plan = queue.LandingPlan.from_mapping(issued["plan"])
        project = self.policy["project_id"]
        args = self.decision_args()
        describe = baseline_admission.describe_baseline

        def land_after_tip_check(*a, **kw):
            delta = describe(*a, **kw)
            # Simulate a competing landing on the fixture's local bare remote.
            repo = self.candidates.repository_path(
                project, self.policy["object_format"]
            )
            queue.git(
                self.git_binary,
                f"--git-dir={self.remote}",
                "fetch",
                str(repo),
                "+" + plan.head_revision + ":refs/heads/main",
            )
            self.control.record_landing_receipt(
                {
                    "schema_version": 1,
                    "plan_id": issued["id"],
                    "request_sha256": plan.digest,
                    "nonce": issued["nonce"],
                    "outcome": "landed",
                    "observed_revision": plan.head_revision,
                },
                recorded_by_handle="operator",
            )
            return delta

        with (
            patch.object(baseline_admission, "describe_baseline", land_after_tip_check),
            self.assertRaisesRegex(ConflictError, "integration target changed"),
        ):
            self.control.decide_baseline("project", **args, decision="admit")

        self.restart()
        landed = self.queued()
        self.assertEqual(landed["state"], "landed")
        self.assertEqual(landed["current_revision"], plan.head_revision)
        self.assertEqual(self.database.baseline_anchor(project)["head"], self.base)
        self.decide()
        self.assertEqual(
            self.database.baseline_anchor(project)["head"], plan.head_revision
        )
        self.assertEqual(
            self.queued()["landed_receipt_id"], landed["landed_receipt_id"]
        )

    def test_upgrade_reconciles_a_claim_and_ignores_a_later_decline(self):
        self.claim(self.item)
        # Start with the exact pre-upgrade database and the decisions recorded by v68.
        from contextlib import closing
        from unittest.mock import patch

        with patch(
            "magic_glass_box.storage.baseline_admission.align_integration", create=True
        ):
            moved = self.decide()
            self.decide("decline")
        self.assertEqual(self.queued()["state"], "claimed")
        with closing(self.database.connect()) as db:
            from tests.schema_helpers import drop_baseline_review

            drop_baseline_review(db)
            db.execute("PRAGMA user_version=68")
        self.restart()
        self.assertEqual(self.queued()["state"], "refold_required")
        self.assertEqual(self.queued()["current_revision"], self.new)
        self.assertEqual(
            self.queued()["events"][-1]["metadata"]["baseline_decision"],
            moved["sequence"],
        )
        self.assertFalse(self.database.gate_readiness(self.pid)["ready"])
        self.assertEqual(self.database.initialize()["schema_version"], 69)

    def test_context_change_prevents_reusing_prior_review(self):
        self.database.add_project_context(
            "project",
            queue.ProjectContext.from_mapping(
                {
                    "purpose": "Moved the goal",
                    "repository_path": str(self.repository),
                    "default_branch": "main",
                }
            ),
            self.actor,
        )
        view = self.database.gate_readiness(self.pid)
        self.assertFalse(view["ready"])
        self.assertIn("project_context", view["stale_reasons"])
        with self.assertRaises(ConflictError):
            self.claim(self.item)

    def test_admission_does_not_reopen_cancelled_work(self):
        self.database.cancel_integration_item(
            self.qid, expected_version=self.item["version"], cancelled_by=self.actor
        )
        self.decide()
        self.assertEqual(self.queued()["state"], "cancelled")
        self.assertFalse(self.database.gate_readiness(self.pid)["ready"])

    def test_already_issued_provider_landing_needs_reconciliation(self):
        self._landing_provider()
        issued = self.issue(self.claim(self.item), True)
        self.decide()
        self.assertEqual(self.queued()["state"], "awaiting_receipt")
        self.assertIn("landing_reconciliation", self.queued()["stale_reasons"])
        self.assertFalse(self.database.gate_readiness(self.pid)["ready"])
        self.assertEqual(self.queued()["current_revision"], self.base)
        self.assertEqual(
            self.database.get_provider_landing(issued["provider_landing"]["id"])[
                "state"
            ],
            "pending",
        )

    def test_open_ruling_holds_landing_even_when_all_technical_checks_pass(self):
        first = self.database.project_baseline("project")["admitted"]
        held = self.assess("owner_ruling_required", first)
        view = self.database.gate_readiness(self.pid)
        self.assertFalse(view["ready"])
        self.assertEqual(view["disposition"], held)
        self.assertEqual(held["recorded_by"], self.actor)
        self.assertEqual(held["policy_id"], self.pid)
        self.assertEqual(held["decision_sequence"], first["sequence"])
        self.assertEqual(held["reason"], "Assess impact")
        self.assertEqual(held["version"], 1)
        with self.assertRaises(ConflictError):
            self.claim(self.item)
        with self.assertRaises(ConflictError):
            self.assess("unaffected", first)
        self.assess("unaffected", first, version=1)
        self.assertTrue(self.database.gate_readiness(self.pid)["ready"])
        move = self.decide()
        with self.assertRaises(ConflictError):
            self.assess("unaffected", first, version=2)
        self.assess("unaffected", move, version=2)
        self.assertFalse(self.database.gate_readiness(self.pid)["ready"])

    def assess(self, outcome, decision, version=0, user="operator"):
        return self.database.record_baseline_disposition(
            self.pid,
            decision_sequence=decision["sequence"],
            expected_version=version,
            disposition=outcome,
            reason="Assess impact",
            recorded_by=user,
        )

    def test_dispositions_require_authority_and_are_scoped_to_the_work_thread(self):
        from magic_glass_box.domain import ValidationError

        first = self.database.project_baseline("project")["admitted"]
        self.database.create_user("other", "Other")
        with self.assertRaises(ConflictError):
            self.assess("stop", first, user="other")
        with self.assertRaises(ValidationError):
            self.assess("looks fine", first)
        other = self._policy(self.candidate_b)
        outcomes = ("stop", "candidate_refresh_required", "context_refresh_required")
        for version, choice in enumerate(outcomes):
            with self.subTest(choice=choice):
                self.assess(choice, first, version=version)
                self.assertFalse(self.database.gate_readiness(self.pid)["ready"])
                self.assertTrue(self.database.gate_readiness(other["id"])["ready"])
        self.restart()
        log = self.database.baseline_dispositions(self.pid)
        self.assertEqual([r["disposition"] for r in log], list(reversed(outcomes)))
        self.assertEqual(self.database.baseline_dispositions(other["id"]), [])

    def test_cli_records_disposition_and_reads_the_same_history(self):
        import io
        import json
        from contextlib import redirect_stdout

        from magic_glass_box import cli

        def command(name, *args):
            out = io.StringIO()
            with redirect_stdout(out):
                code = cli.main(
                    ["--db", str(self.database.path), "gate", name, self.pid, *args]
                )
            self.assertEqual(code, 0)
            return json.loads(out.getvalue())

        seq = self.database.project_baseline("project")["admitted"]["sequence"]
        self.assertEqual(command("disposition-list"), [])
        hold = command(
            "disposition-record",
            "--decision-sequence",
            str(seq),
            "--expected-version",
            "0",
            "--disposition",
            "stop",
            "--reason",
            "Review consequences",
            "--recorded-by",
            "operator",
        )
        self.assertEqual(command("disposition-list"), [hold])
        self.assertEqual(command("readiness")["stale_reasons"], ["stop"])
        self.assertNotIn(
            "Review consequences", json.dumps(self.control.control_room_snapshot())
        )

    def upgrade(self):
        from contextlib import closing

        from tests.schema_helpers import drop_baseline_review

        with closing(self.database.connect()) as db:
            drop_baseline_review(db)
            db.execute("PRAGMA user_version=68")
        self.restart()

    def test_upgrade_preserves_a_receipted_advance_until_a_fresh_decision(self):
        issued = self.issue(self.claim(self.item))
        plan = queue.LandingPlan.from_mapping(issued["plan"])
        self.control.record_landing_receipt(
            {
                "schema_version": 1,
                "plan_id": issued["id"],
                "request_sha256": plan.digest,
                "nonce": issued["nonce"],
                "outcome": "landed",
                "observed_revision": plan.head_revision,
            },
            recorded_by_handle="operator",
        )
        self.upgrade()
        self.assertEqual(self.queued()["current_revision"], plan.head_revision)
        self.assertIn("landing_reconciliation", self.queued()["stale_reasons"])
        self.decide()
        self.assertEqual(self.queued()["current_revision"], self.new)
        self.assertNotIn("landing_reconciliation", self.queued()["stale_reasons"])

    def test_upgrade_keeps_an_unchanged_issued_plan_intact(self):
        self.issue(self.claim(self.item))
        before = self.queued()
        self.upgrade()
        self.assertEqual(self.queued(), before)

    def test_disposition_after_claim_blocks_new_manual_and_provider_plans(self):
        self._landing_provider()
        claimed = self.claim(self.item)
        self.assess("stop", self.database.project_baseline("project")["admitted"])
        for provider in (False, True):
            with self.subTest(provider=provider), self.assertRaises(ConflictError):
                self.issue(claimed, provider)
            self.assertEqual(self.queued()["state"], "claimed")

    def test_disposition_does_not_accept_invalid_versions_or_unknown_policies(self):
        from magic_glass_box.db import NotFoundError
        from magic_glass_box.domain import ValidationError

        current = self.database.project_baseline("project")["admitted"]
        for version in (True, -1, 2**63 - 1):
            with self.subTest(version=version), self.assertRaises(ValidationError):
                self.assess("stop", current, version)
        with self.assertRaises(NotFoundError):
            self.database.baseline_dispositions("missing")
        self.assertEqual(self.database.baseline_dispositions(self.pid), [])

    def test_inactive_operator_cannot_release_a_manual_hold(self):
        from contextlib import closing

        pin = self.database.project_baseline("project")["admitted"]
        held = self.assess("stop", pin)
        with closing(self.database.connect()) as db:
            db.execute("UPDATE users SET active=0 WHERE id=?", (self.actor,))
        with self.assertRaisesRegex(ConflictError, "inactive"):
            self.assess("unaffected", pin, version=1)
        self.assertEqual(self.database.baseline_dispositions(self.pid), [held])
        self.assertFalse(self.database.gate_readiness(self.pid)["ready"])

    def interrupt_admission(self, step):
        from unittest.mock import patch

        from tests.planning_execution_helpers import fail_after_statement

        before = self.queued()
        with (
            patch.object(
                self.database,
                "_connection",
                side_effect=lambda *args: fail_after_statement(self.database, step),
            ),
            self.assertRaisesRegex(RuntimeError, "injected failure"),
        ):
            self.decide()
        self.restart()
        after = self.queued()
        self.assertEqual(after, before | {"observation": after["observation"]})
        self.assertEqual(after["observation"]["remote"]["head"], self.new)
        self.assertEqual(after["admitted_baseline"]["head"], self.base)

    def test_interrupted_admission_preserves_claim_events_and_gate(self):
        self.claim(self.item)
        for step in (
            "UPDATE integration_refs SET",
            "INSERT INTO integration_queue_events",
            "UPDATE integration_queue_items SET",
        ):
            with self.subTest(step=step):
                self.interrupt_admission(step)
                self.assertTrue(self.database.gate_readiness(self.pid)["ready"])
        self.decide()
        self.assertEqual(self.queued()["state"], "refold_required")

    def test_interrupted_admission_never_strands_a_deferred_target(self):
        self.issue(self.claim(self.item))
        self.interrupt_admission("baseline_deferred_targets(ref_id,decision_sequence)")
        self.decide()
        self.assertIn("landing_reconciliation", self.queued()["stale_reasons"])


class FirstAdmissionTests(BaselineFixture):
    upgrade = LandingTests.upgrade
    restart = LandingFixture.restart
    decision_args = LandingFixture.decision_args
    decide = LandingFixture.decide
    claim = LandingFixture.claim
    queued = LandingFixture.queued

    def setUp(self):
        super().setUp()
        self.remote = self.source
        ledger = queue.IntegrationLedgerTests()
        self.addCleanup(ledger.doCleanups)
        ledger.setUp(base=self.base)
        self.database = ledger.database
        self.instance = ledger.instance
        self.control = ControlPlane(self.database)
        self.actor = ledger.user["id"]
        self.database.set_baseline_authority(
            "project",
            user_handle="operator",
            enabled=True,
            changed_by="operator",
            expected_version=0,
        )
        self.pid = ledger._policy(ledger.candidate_a)["id"]

    def queue_claim(self):
        item = self.database.enqueue_integration(self.pid, created_by=self.actor)
        self.qid = item["id"]
        return self.claim(item)

    def test_matching_first_admission_preserves_the_claim(self):
        claimed = self.queue_claim()
        self.decide()
        current = self.queued()
        for field in ("owner_id", "lease_expires_at", "state", "version", "events"):
            self.assertEqual(current[field], claimed[field])
        self.assertTrue(self.database.gate_readiness(self.pid)["ready"])

    def test_mismatched_first_admission_releases_the_old_claim(self):
        self.queue_claim()
        self.point(self.next)
        self.decide()
        item = self.queued()
        self.assertEqual(item["state"], "refold_required")
        self.assertEqual(item["current_revision"], self.next)
        self.assertIsNone(item["owner_id"])
        self.assertFalse(self.database.gate_readiness(self.pid)["ready"])

    def test_target_created_during_first_admission_needs_a_new_decision(self):
        from unittest.mock import patch

        from magic_glass_box.storage import baseline_admission

        self.point(self.next)
        args = self.decision_args()
        describe = baseline_admission.describe_baseline

        def enqueue_during_read(*a, **kw):
            delta = describe(*a, **kw)
            self.queue_claim()
            return delta

        with (
            patch.object(baseline_admission, "describe_baseline", enqueue_during_read),
            self.assertRaisesRegex(ConflictError, "integration target changed"),
        ):
            self.control.decide_baseline("project", **args, decision="admit")
        self.restart()
        self.assertIsNone(self.queued()["admitted_baseline"])
        self.assertEqual(self.queued()["state"], "claimed")
        self.decide()
        self.assertEqual(self.queued()["state"], "refold_required")

    def test_initial_revision_cannot_replace_a_fresh_admission(self):
        self.point(self.next)
        self.decide()
        with self.assertRaises(ConflictError):
            self.database.enqueue_integration(
                self.pid, created_by=self.actor, initial_revision=self.base
            )
        queued = self.database.enqueue_integration(self.pid, created_by=self.actor)
        self.assertEqual(queued["current_revision"], self.next)
        self.assertEqual(queued["state"], "refold_required")

    def new_format(self):
        self.remote = self.source = self.root / "new-format.git"
        self.git(
            "init",
            "--bare",
            "--object-format=sha256",
            "--initial-branch=main",
            str(self.source),
        )
        self.tree = self.git("mktree")
        self.base = self.commit("different format")
        self.point(self.base)

    def test_upgrade_holds_a_mixed_format_ref_without_blocking_other_projects(self):
        from unittest.mock import patch

        claimed = self.queue_claim()
        self.new_format()
        with patch("magic_glass_box.storage.baseline_admission.align_integration"):
            self.decide()
        self.upgrade()
        self.assertEqual(self.database.initialize()["schema_version"], 69)
        current = self.queued()
        self.assertEqual(current["current_revision"], claimed["current_revision"])
        self.assertEqual(current["events"], claimed["events"])
        self.assertIn("landing_reconciliation", current["stale_reasons"])
        self.assertIn("integration_object_format", current["stale_reasons"])
        self.assertFalse(self.database.gate_readiness(self.pid)["ready"])
        self.db = self.database
        self.user = self.actor
        other = self.register("another", "3")
        self.assertEqual(self.database.get_project("another"), other)
        with self.assertRaisesRegex(ConflictError, "object format"):
            self.decide()
        self.assertEqual(
            self.queued()["admitted_baseline"], current["admitted_baseline"]
        )

    def test_new_admission_rejects_mismatched_object_format_without_discarding_claim(
        self,
    ):
        claim = self.queue_claim()
        self.new_format()
        with self.assertRaisesRegex(ConflictError, "object format"):
            self.decide()
        self.assertIsNone(self.queued()["admitted_baseline"])
        self.assertEqual(self.queued()["owner_id"], claim["owner_id"])

    def test_new_queue_rejects_mismatched_object_format_before_recording_a_ref(self):
        self.new_format()
        self.decide()
        with self.assertRaisesRegex(ConflictError, "object format"):
            self.database.enqueue_integration(self.pid, created_by=self.actor)
        self.assertEqual(self.database.list_integration_queue(), [])
