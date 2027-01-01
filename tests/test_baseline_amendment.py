"""Authored context changes require a decision separate from admitting a baseline."""

from __future__ import annotations

import json

from magic_glass_box.db import ConflictError, Database
from magic_glass_box.domain import ProjectContext, ValidationError
from tests import test_baseline_admission
from tests.test_baseline import BaselineFixture


class AmendmentTests(BaselineFixture):
    grant = test_baseline_admission.AdmissionTests.grant
    preview = test_baseline_admission.AdmissionTests.preview
    decide = test_baseline_admission.AdmissionTests.decide

    def setUp(self):
        super().setUp()
        self.grant()
        self.admitted = self.decide(self.preview(self.observe()))
        self.sequence = self.admitted["sequence"]
        self.proposal = {
            "purpose": "Preserve reproducible results",
            "instructions": ["Use library v2."],
        }

    def propose(self, **kw):
        fields = dict(
            decision_sequence=self.sequence,
            context_version_id=self.project["context_version_id"],
            amendment=self.proposal,
            reason="Upstream changed a dependency",
            recorded_by="operator",
        )
        return self.db.propose_baseline_amendment("sample", **(fields | kw))

    def resolve(self, proposal, outcome="accept", **kw):
        fields = dict(
            proposal_sha256=proposal["proposal_sha256"],
            decision=outcome,
            recorded_by="operator",
            reason="Reviewed the lockfile",
        )
        return self.db.resolve_baseline_amendment("sample", **(fields | kw))

    def test_decline_preserves_context_and_a_second_proposal_is_accepted_once(self):
        before = self.db.get_project("sample")
        proposal = self.propose()
        self.assertEqual(self.propose(), proposal)
        from magic_glass_box.domain import canonical_json, content_sha256

        fields = {
            "decision_sequence": self.sequence,
            "observation_sequence": self.admitted["observation_sequence"],
            "admitted": {"head": self.base, "tree": self.tree},
            "project_id": before["scope_id"],
            "source_context_id": before["context_version_id"],
            "recorded_by": self.user,
            "authority_version": 1,
            "reason": "Upstream changed a dependency",
            "context": before["context"] | self.proposal,
        }
        self.assertEqual(
            proposal,
            fields
            | {
                "created_at": proposal["created_at"],
                "resolution": None,
                "proposal_sha256": content_sha256(canonical_json(fields)),
            },
        )
        self.assertEqual(self.db.get_project("sample"), before)
        rooms = self.service.control_room_snapshot()
        self.assertEqual(rooms["projects"][0]["pending_amendments"], 1)
        self.assertNotIn("Upstream changed a dependency", json.dumps(rooms))
        rejected = self.resolve(proposal, "decline")
        self.assertIsNone(rejected["resolution"]["context_version_id"])
        self.assertEqual(self.db.get_project("sample"), before)
        with self.assertRaises(ConflictError):
            self.resolve(proposal)
        second = self.propose(reason="Revised proposal after verifying dependencies")
        accepted = self.resolve(second)
        self.db = Database(self.db.path)
        self.db.initialize()
        self.assertEqual(self.resolve(second), accepted)
        current = self.db.get_project("sample")
        resolution = accepted["resolution"]
        self.assertEqual(resolution["decision"], "accept")
        self.assertRegex(resolution["context_version_id"], r"^ctx_[0-9a-f]{32}$")
        self.assertEqual(resolution["reason"], "Reviewed the lockfile")
        self.assertEqual(resolution["recorded_by"], self.user)
        self.assertEqual(resolution["authority_version"], 1)
        self.assertEqual(
            resolution["context_version_id"], current["context_version_id"]
        )
        self.assertEqual(current["context_version"], before["context_version"] + 1)
        self.assertEqual(current["context"]["instructions"], ["Use library v2."])
        self.assertEqual(self.db.project_baseline("sample")["admitted"], self.admitted)
        self.assertEqual(self.db.baseline_amendments("sample"), [accepted, rejected])

    def test_stale_proposal_cannot_overwrite_an_intervening_context_edit(self):
        item = self.propose()
        self.db.add_project_context(
            "sample", ProjectContext(purpose="A human edit"), self.user
        )
        with self.assertRaises(ConflictError):
            self.resolve(item)
        with self.assertRaises(ConflictError):
            self.propose()
        self.assertEqual(
            self.db.get_project("sample")["context"]["purpose"], "A human edit"
        )

    def test_revocation_wrong_project_and_superseded_admission_fail_closed(self):
        proposal = self.propose()
        self.db.create_user("other", "No baseline grant")
        with self.assertRaises(ConflictError):
            self.propose(recorded_by="other")
        self.register("another", "2")
        self.db.set_baseline_authority(
            "another",
            user_handle="operator",
            enabled=True,
            changed_by="operator",
            expected_version=0,
        )
        with self.assertRaises(ConflictError):
            self.resolve(proposal, proposal_sha256="0" * 64)
        with self.assertRaises(ConflictError):
            self.db.resolve_baseline_amendment(
                "another",
                proposal_sha256=proposal["proposal_sha256"],
                decision="accept",
                recorded_by="operator",
                reason="Reviewed",
            )
        self.grant(enabled=False, version=1)
        with self.assertRaises(ConflictError):
            self.resolve(proposal)
        self.grant(version=2)
        self.point(self.next)
        self.decide(self.preview(self.observe()))
        with self.assertRaises(ConflictError):
            self.resolve(proposal)
        with self.assertRaises(ConflictError):
            self.propose()
        self.assertEqual(self.db.get_project("sample")["context_version"], 1)

    def test_amendment_cannot_reconfigure_a_project_or_act_on_invalid_input(self):
        for payload in (
            ["instructions"],
            {},
            {"purpose": "Read only"},
            {"build_commands": [["echo", "new"]]},
            {"default_branch": "different"},
            {"repository_path": "/elsewhere"},
            {"instructions": [False]},
            {"allowed_tools": ["extra"]},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                self.propose(amendment=payload)
        for sequence in (False, 0, -1, 2**63, "1"):
            with self.subTest(sequence=sequence), self.assertRaises(ValidationError):
                self.propose(decision_sequence=sequence)
        # A sequence may already be large in a multi-project ledger.
        # A well-formed but noncurrent ID is a conflict.
        with self.assertRaises(ConflictError):
            self.propose(decision_sequence=2**63 - 1)
        self.assertEqual(self.db.baseline_amendments("sample"), [])

    def test_cli_lists_pending_amendment_then_resolves_exact_digest(self):
        file = self.root / "proposal.json"
        file.write_text(json.dumps(self.proposal))
        proposal = self.command(
            "baseline-propose",
            "--amendment",
            str(file),
            "--decision-sequence",
            str(self.sequence),
            "--context-version-id",
            self.project["context_version_id"],
            "--recorded-by",
            "operator",
            "--reason",
            "Dependency change",
        )
        self.assertEqual(self.command("baseline-amendments"), [proposal])
        self.assertEqual(
            self.command(
                "baseline-amendments", "--proposal-sha256", proposal["proposal_sha256"]
            ),
            [proposal],
        )
        accepted = self.command(
            "baseline-resolve",
            "--proposal-sha256",
            proposal["proposal_sha256"],
            "--decision",
            "accept",
            "--recorded-by",
            "operator",
            "--reason",
            "I checked",
        )
        self.assertEqual(accepted["resolution"]["decision"], "accept")
        self.assertEqual(self.command("baseline-amendments"), [accepted])

    def test_invalid_request_cannot_change_an_existing_proposal(self):
        proposal = self.propose()
        for reason in (" ", "x" * 2049):
            with self.subTest(reason=reason[:12]), self.assertRaises(ValidationError):
                self.resolve(proposal, reason=reason)
            with self.assertRaises(ValidationError):
                self.propose(reason=reason)
        with self.assertRaises(ValidationError):
            self.resolve(proposal, "maybe")
        self.assertEqual(self.db.baseline_amendments("sample"), [proposal])
        resolved = self.resolve(proposal)
        with self.assertRaises(ConflictError):
            self.resolve(proposal, reason="Rewritten justification")
        self.assertEqual(self.db.baseline_amendments("sample"), [resolved])

    def test_inactive_operator_cannot_propose_or_resolve_despite_enabled_grant(self):
        from contextlib import closing

        pending = self.propose()
        before = self.db.get_project("sample")
        with closing(self.db.connect()) as db:
            db.execute("UPDATE users SET active=0 WHERE id=?", (self.user,))
        with self.assertRaisesRegex(ConflictError, "inactive"):
            self.propose(reason="New proposal")
        with self.assertRaisesRegex(ConflictError, "inactive"):
            self.resolve(pending)
        self.assertEqual(self.db.get_project("sample"), before)
        self.assertEqual(self.db.baseline_amendments("sample"), [pending])

    def test_digest_lookup_never_returns_a_different_projects_text(self):
        pending = self.propose()
        self.register("another", "2")
        with self.assertRaises(ConflictError):
            self.db.baseline_amendments(
                "another", proposal_sha256=pending["proposal_sha256"]
            )
        self.assertEqual(self.db.baseline_amendments("another"), [])

    def test_interrupted_acceptance_preserves_context_and_pending_amendment(self):
        from unittest.mock import patch

        from tests.planning_execution_helpers import fail_after_statement

        before = self.db.get_project("sample")
        pending = self.propose()
        for step in (
            "INSERT INTO project_context_versions",
            "INSERT INTO baseline_amendment_decisions",
        ):
            with self.subTest(step=step):
                with (
                    patch.object(
                        self.db,
                        "_connection",
                        side_effect=lambda *args, step=step: fail_after_statement(
                            self.db, step
                        ),
                    ),
                    self.assertRaisesRegex(RuntimeError, "injected failure"),
                ):
                    self.resolve(pending)
                self.db = Database(self.db.path)
                self.assertEqual(self.db.get_project("sample"), before)
                self.assertEqual(self.db.baseline_amendments("sample"), [pending])
        self.assertEqual(self.resolve(pending)["resolution"]["decision"], "accept")
