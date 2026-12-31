from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from scripts.check_live_krab_transport import main


class ReviewerActivityEvidenceTests(unittest.TestCase):
    def test_schema_11_session_uses_two_reviewers_and_older_sessions_use_a_member(self):
        from scripts.check_live_krab_transport import _configure_participants

        for schema in (7, 8, 9, 10, 11):
            with self.subTest(schema=schema):
                database = mock.Mock(spec=["create_user", "add_project_member"])
                database.create_user.return_value = ({}, "peer-token")
                role, participants, token = _configure_participants(database, schema)
                expected_role = "reviewer" if schema == 11 else "member"
                members = {"agent_one": "coordinator", "reviewer": expected_role}
                if schema == 11:
                    members["peer"] = "reviewer"
                    database.create_user.assert_called_once_with("peer")
                    self.assertEqual(token, "peer-token")
                else:
                    database.create_user.assert_not_called()
                    self.assertIsNone(token)
                self.assertEqual(role, expected_role)
                self.assertCountEqual(participants, members)
                self.assertCountEqual(
                    database.add_project_member.call_args_list,
                    [
                        mock.call("box-project", handle, assigned)
                        for handle, assigned in members.items()
                    ],
                )

    def test_mixed_roles_must_be_observed_on_the_correct_projects(self):
        from scripts.check_live_krab_transport import _coordinator_roles

        agent = mock.Mock()
        box = SimpleNamespace(project_key="box-project", role="coordinator")
        other = SimpleNamespace(project_key="other-project", role="reviewer")
        agent.projects.return_value = (other, box)
        self.assertEqual(
            _coordinator_roles(agent, 11),
            {"box-project": "coordinator", "other-project": "reviewer"},
        )
        unchanged = SimpleNamespace(project_key="other-project", role="coordinator")
        for projects in ((box,), (box, unchanged), (other,), (box, unchanged, other)):
            with (
                self.subTest(projects=projects),
                self.assertRaisesRegex(RuntimeError, "project roles"),
            ):
                agent.projects.return_value = projects
                _coordinator_roles(agent, 11)

    def test_both_filtered_pages_must_match_the_coordinators_events(self):
        from scripts.check_live_krab_transport import _verify_reviewer_activity

        first = SimpleNamespace(item_id="one", event_seq=1)
        middle = SimpleNamespace(item_id="two", event_seq=2)
        last = SimpleNamespace(item_id="three", event_seq=3)
        project = SimpleNamespace(events=(first, middle, last))
        visible = SimpleNamespace(events=(first, last))
        other = SimpleNamespace(events=(middle,), next_cursor=2)
        tail = SimpleNamespace(events=(), next_cursor=2)
        claim_page = SimpleNamespace(claims=("shared",))
        missing = SimpleNamespace(claims=())

        def check(
            all_events=project,
            mine=visible,
            theirs=other,
            empty=tail,
            mine_claims=claim_page,
            claims=claim_page,
        ):
            reviewer, peer = mock.Mock(), mock.Mock()
            reviewer.activity.return_value = mine
            peer.activity.side_effect = [theirs, empty]
            reviewer.work_claims.return_value = mine_claims
            peer.work_claims.return_value = claims
            _verify_reviewer_activity(all_events, reviewer, peer, "two")
            peer.activity.assert_called_with("box-project", after=theirs.next_cursor)

        check()
        duplicate = SimpleNamespace(item_id="two", event_seq=4)
        for mismatch in (
            {
                "all_events": SimpleNamespace(events=(first, middle, last, duplicate)),
                "theirs": SimpleNamespace(events=(middle, duplicate), next_cursor=4),
                "empty": SimpleNamespace(events=(), next_cursor=4),
            },
            {
                "all_events": other,
                "mine": SimpleNamespace(events=()),
            },
            {"all_events": visible},
            {"mine": project},
            {
                "all_events": SimpleNamespace(events=(first, middle)),
                "mine": SimpleNamespace(events=(first,)),
            },
            {"theirs": SimpleNamespace(events=(first, middle), next_cursor=2)},
            {"empty": SimpleNamespace(events=(), next_cursor=3)},
            {"empty": other},
            {"claims": missing},
            {"mine_claims": missing, "claims": missing},
        ):
            with self.subTest(mismatch=mismatch), self.assertRaises(RuntimeError):
                check(**mismatch)


class LiveKrabTransportProofTests(unittest.TestCase):
    LEGACY_COMMIT = "9557e79335dba961d88295c36121ac0a3308df2b"
    CANDIDATE_COMMIT = "6a8212e05ece17c5abfaf6f2f9c8f5ad918ee755"
    STABLE_083_COMMIT = "19eae8ba451e42a898d9ececbe1c1826390989a8"
    STABLE_085_COMMIT = "24824ff7dd604873b3decb7d2f4a9ed911dc5426"

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        sister = Path(__file__).resolve().parents[2] / "imitation-krab"
        if not (sister / ".git").exists():
            raise unittest.SkipTest(
                "the optional imitation-krab sister checkout is unavailable"
            )
        git_raw = shutil.which("git")
        if git_raw is None:
            raise unittest.SkipTest("Git is required to pin the sister checkout")
        cls.git = str(Path(git_raw).resolve())
        cls.fixture_root = tempfile.TemporaryDirectory(prefix="mgb-krab-fixtures-")
        root = Path(cls.fixture_root.name)
        repository = root / "repository"
        clone = subprocess.run(  # noqa: S603 - fixed local Git fixture argv
            [
                cls.git,
                "clone",
                "--quiet",
                "--shared",
                "--no-checkout",
                str(sister),
                str(repository),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if clone.returncode != 0:
            cls.fixture_root.cleanup()
            raise RuntimeError("could not clone the Krab compatibility fixture")
        for name, commit in (
            ("legacy", cls.LEGACY_COMMIT),
            ("candidate", cls.CANDIDATE_COMMIT),
            ("stable-083", cls.STABLE_083_COMMIT),
            ("stable-085", cls.STABLE_085_COMMIT),
        ):
            checkout = subprocess.run(  # noqa: S603 - fixed local Git fixture argv
                [
                    cls.git,
                    "-C",
                    str(repository),
                    "worktree",
                    "add",
                    "--quiet",
                    "--detach",
                    str(root / name),
                    commit,
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if checkout.returncode != 0:
                cls.fixture_root.cleanup()
                raise RuntimeError(f"could not materialize the Krab {name} fixture")
        cls.legacy_source = root / "legacy" / "src"
        cls.candidate_source = root / "candidate" / "src"
        cls.stable_083_source = root / "stable-083" / "src"
        cls.stable_085_source = root / "stable-085" / "src"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.fixture_root.cleanup()
        super().tearDownClass()

    def test_missing_sister_source_fails_before_starting_a_server(self) -> None:
        missing = Path(__file__).parent / "missing-imitation-krab-source"
        with (
            mock.patch(
                "sys.argv",
                ["check_live_krab_transport.py", "--krab-source", str(missing)],
            ),
            self.assertRaisesRegex(RuntimeError, "imitation-krab source not found"),
        ):
            main()

    def test_live_http_transport_proves_idempotency_and_privacy(self) -> None:
        stdout = io.StringIO()
        with (
            mock.patch(
                "sys.argv",
                [
                    "check_live_krab_transport.py",
                    "--krab-source",
                    str(self.legacy_source),
                    "--krab-schema",
                    "7",
                    "--expected-source-commit",
                    self.LEGACY_COMMIT,
                ],
            ),
            redirect_stdout(stdout),
        ):
            status = main()

        self.assertEqual(status, 0)
        evidence = json.loads(stdout.getvalue())
        self.assertEqual(evidence["idempotency_replay"], "same_item")
        self.assertEqual(evidence["reminder_idempotency_replay"], "same_event")
        self.assertEqual(evidence["krab_schema_contract"], 7)
        self.assertEqual(evidence["krab_source_commit"], self.LEGACY_COMMIT)
        self.assertEqual(evidence["published_reply_schema"], "legacy_absent")
        self.assertEqual(evidence["request_reply_binding"], "legacy_absent")
        self.assertEqual(evidence["reply_binding"], "legacy_absent")
        self.assertEqual(evidence["private_inbox_reply_binding"], "legacy_absent")
        self.assertEqual(evidence["project_activity_reply_binding"], "absent")
        self.assertEqual(evidence["external_id_filter"], "not_sent")
        self.assertFalse(evidence["private_content_persisted_by_mgb"])
        self.assertEqual(evidence["control_room_role"], "coordinator")
        self.assertEqual(evidence["answer_surface"], "cli")
        self.assertEqual(evidence["interaction_state"], "answered")
        self.assertEqual(evidence["run_state"], "queued")

    def test_schema_8_candidate_fixture_proves_compatibility(self) -> None:
        repository = Path(__file__).resolve().parents[1]
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(repository / "src")
        completed = subprocess.run(  # noqa: S603 - fixed local proof argv
            [
                sys.executable,
                str(repository / "scripts" / "check_live_krab_transport.py"),
                "--krab-source",
                str(self.candidate_source),
                "--krab-schema",
                "8",
                "--expected-source-commit",
                self.CANDIDATE_COMMIT,
            ],
            cwd=repository,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        evidence = json.loads(completed.stdout)
        self.assertEqual(evidence["krab_schema_contract"], 8)
        self.assertEqual(evidence["krab_source_commit"], self.CANDIDATE_COMMIT)
        self.assertEqual(
            evidence["published_reply_schema"], "required_nullable_private_only"
        )
        self.assertEqual(evidence["request_reply_binding"], "required_null")
        self.assertEqual(evidence["reply_binding"], "exact_request_item")
        self.assertEqual(evidence["private_inbox_reply_binding"], "exact_request_item")
        self.assertEqual(evidence["project_activity_reply_binding"], "absent")
        self.assertEqual(evidence["rejected_response_bindings"], ["missing", "wrong"])
        self.assertEqual(
            evidence["external_id_filter"], "exact_match_empty_miss_scoped"
        )
        self.assertFalse(evidence["private_content_persisted_by_mgb"])

    def test_schema_10_stable_fixture_proves_atomic_review_loop(self) -> None:
        evidence = self.check_atomic_review(
            self.stable_083_source, 10, self.STABLE_083_COMMIT
        )
        self.assertEqual(evidence["participant_role"], "member")
        self.assertEqual(evidence["krab_schema_contract"], 10)
        self.assertEqual(evidence["coordinator_roles"]["other-project"], "coordinator")
        self.assertEqual(evidence["reviewer_activity"], "not_available")

    def test_085_reviewers_share_claims_but_see_only_their_own_activity(self) -> None:
        evidence = self.check_atomic_review(
            self.stable_085_source, 11, self.STABLE_085_COMMIT
        )
        self.assertEqual(evidence["control_room_role"], "coordinator")
        self.assertEqual(evidence["participant_role"], "reviewer")
        self.assertEqual(
            evidence["coordinator_roles"],
            {"box-project": "coordinator", "other-project": "reviewer"},
        )
        self.assertNotIn("krab_schema_contract", evidence)
        self.assertEqual(evidence["reviewer_activity"], "separate_threads_with_gaps")
        self.assertFalse(evidence["private_content_persisted_by_mgb"])

    def check_atomic_review(self, source: Path, schema: int, commit: str) -> dict:
        repository = Path(__file__).resolve().parents[1]
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(repository / "src")
        completed = subprocess.run(  # noqa: S603 - fixed local proof argv
            [
                sys.executable,
                str(repository / "scripts" / "check_live_krab_transport.py"),
                "--krab-source",
                str(source),
                "--krab-schema",
                str(schema),
                "--expected-source-commit",
                commit,
            ],
            cwd=repository,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        evidence = json.loads(completed.stdout)
        self.assertEqual(evidence["krab_database_schema"], schema)
        self.assertEqual(evidence["mgb_schema_contract"], 9)
        self.assertEqual(evidence["krab_source_commit"], commit)
        self.assertEqual(evidence["atomic_claim_review"], "changes_then_approved")
        self.assertEqual(evidence["atomic_submit_replay"], "same_result")
        self.assertEqual(evidence["atomic_review_rounds"], [1, 2])
        self.assertEqual(evidence["atomic_final_status"], "done")
        self.assertEqual(
            evidence["published_atomic_schemas"],
            "submission_and_review_exact",
        )
        return evidence

    def test_database_schema_mismatch_fails_without_fallback(self) -> None:
        with (
            mock.patch(
                "sys.argv",
                [
                    "check_live_krab_transport.py",
                    "--krab-source",
                    str(self.legacy_source),
                    "--krab-schema",
                    "8",
                ],
            ),
            self.assertRaisesRegex(RuntimeError, "database schema mismatch"),
        ):
            main()

    def test_source_commit_mismatch_fails_before_starting_a_server(self) -> None:
        with (
            mock.patch(
                "sys.argv",
                [
                    "check_live_krab_transport.py",
                    "--krab-source",
                    str(self.legacy_source),
                    "--krab-schema",
                    "7",
                    "--expected-source-commit",
                    "0" * 40,
                ],
            ),
            self.assertRaisesRegex(RuntimeError, "source commit does not match"),
        ):
            main()


if __name__ == "__main__":
    unittest.main()
