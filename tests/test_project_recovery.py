"""Authority and evidence for project recovery, without any cutover."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import sqlite3
import subprocess
from contextlib import closing, redirect_stderr, redirect_stdout
from unittest.mock import patch

from magic_glass_box import cli
from magic_glass_box.db import ConcurrentUpdateError, ConflictError, Database
from magic_glass_box.domain import ProjectContext, ValidationError, canonical_json
from magic_glass_box.service import ControlPlane
from tests.schema_helpers import drop_krab_recovery
from tests.test_baseline import BaselineFixture


class RecoveryFixture(BaselineFixture):
    def grant(
        self,
        *,
        enabled=True,
        version=0,
        generation=1,
        user="operator",
        project="sample",
        operator="operator",
    ):
        return self.db.set_recovery_authority(
            project,
            user_handle=user,
            generation=generation,
            enabled=enabled,
            expected_version=version,
            changed_by=operator,
        )

    def admit(self):
        self.db.set_baseline_authority(
            "sample",
            user_handle="operator",
            enabled=True,
            changed_by="operator",
            expected_version=0,
        )
        self.first = self.observe()
        args = dict(
            source=self.source,
            observation=self.first["sequence"],
            recorded_by="operator",
        )
        view = self.service.preview_baseline("sample", **args)
        self.admitted = self.service.decide_baseline(
            "sample", **args, decision="admit", preview_sha256=view["preview_sha256"]
        )

    def advance(self):
        self.new = self.commit("independent")
        self.point(self.new)
        self.current = self.observe(self.new)

    def lose_commit(self):
        self.original = self.source / "objects" / self.base[:2] / self.base[2:]
        self.saved = self.original.rename(self.root / "archived")

    def preview(self, **kwargs):
        args = dict(
            source=self.source,
            observation=self.current["sequence"],
            generation=1,
            recorded_by="operator",
            reason="Mirror rebuilt",
            restoration_attempts="Archive did not contain the old commit",
        )
        return self.service.preview_project_recovery("sample", **(args | kwargs))


class RecoveryAuthorityTests(RecoveryFixture):
    def test_upgrade_preserves_admission_and_routes_without_inheriting_grants(self):
        self.admit()
        with patch.object(self.db, "now", return_value="2026-01-01T00:00:00+00:00"):
            other = self.register("other", "2")
        with patch.object(self.db, "now", return_value="2026-01-02T00:00:00+00:00"):
            self.db.add_project_context(
                "other", ProjectContext(purpose="Revised"), self.user
            )
        prior = self.db.baseline_authority("sample", "operator")
        with closing(self.db.connect()) as db:
            drop_krab_recovery(db)
            db.executescript("""
                DROP TRIGGER IF EXISTS project_first_generation;
                DROP VIEW IF EXISTS frozen_projects;
                DROP TABLE IF EXISTS project_recovery_confirmations;
                DROP TABLE IF EXISTS project_recovery_events;
                DROP TABLE IF EXISTS recovery_authority_versions;
                DROP TABLE IF EXISTS project_generations;
                PRAGMA user_version = 61;
            """)
        self.assertEqual(self.db.initialize()["schema_version"], 66)
        added = self.register("new", "3")
        self.db.initialize()
        for key in ("sample", "new", "other"):
            self.assertEqual(
                self.db.recovery_authority(key, "operator"),
                {
                    "project_id": self.db.get_project(key)["id"],
                    "generation": 1,
                    "version": 0,
                    "user_id": self.user,
                    "enabled": False,
                },
            )
        self.assertEqual(self.db.get_project("sample"), self.project)
        self.assertEqual(self.db.get_project("new"), added)
        self.assertEqual(self.db.project_baseline("sample")["admitted"], self.admitted)
        self.assertEqual(self.db.baseline_authority("sample", "operator"), prior)
        self.assertEqual(self.db.list_project_observations("sample"), [self.first])
        with closing(self.db.connect()) as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(
                db.execute("SELECT count(*) FROM project_generations").fetchone()[0], 3
            )
            times = db.execute(
                "SELECT created_at, updated_at, started_at FROM projects p "
                "JOIN project_generations g ON p.id=g.project_id WHERE p.id=?",
                (other["id"],),
            ).fetchone()
            self.assertLess(times["created_at"], times["updated_at"])
            self.assertEqual(times["started_at"], times["created_at"])

    def test_grants_are_project_generation_and_user_scoped_and_append_only(self):
        other = self.db.create_user("other", "Other")
        self.register("different", "2")
        grant = self.grant(user="other")
        self.assertEqual(grant["project_id"], self.project["id"])
        self.assertEqual(grant["generation"], 1)
        self.assertEqual(grant["changed_by"], self.user)
        self.assertEqual(grant["user_id"], other["id"])
        self.assertIs(grant["enabled"], True)
        self.assertTrue(grant["changed_at"])
        self.assertEqual(grant["version"], 1)
        self.assertEqual(self.grant(user="other", version=1), grant)
        self.assertFalse(self.db.baseline_authority("sample", "other")["enabled"])
        self.assertFalse(self.db.recovery_authority("different", "other")["enabled"])
        self.assertFalse(self.db.recovery_authority("sample", "operator")["enabled"])
        with self.assertRaises(ConcurrentUpdateError):
            self.grant(user="other", enabled=False)
        with self.assertRaises(ConcurrentUpdateError):
            self.grant(user="other", version=1, enabled=False, generation=2)
        self.assertEqual(
            Database(self.db.path).recovery_authority("sample", "other"), grant
        )
        off = self.grant(user="other", version=1, enabled=False)
        self.assertEqual((off["version"], off["enabled"]), (2, False))
        self.assertEqual(self.grant(user="other", version=2)["version"], 3)
        with closing(self.db.connect()) as db:
            for table, field in (
                ("recovery_authority_versions", "version"),
                ("project_generations", "generation"),
            ):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(f"UPDATE {table} SET {field}={field}")  # noqa: S608
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(f"DELETE FROM {table}")  # noqa: S608
            self.assertEqual(
                [
                    r[0]
                    for r in db.execute(
                        "SELECT enabled FROM recovery_authority_versions "
                        "ORDER BY version"
                    )
                ],
                [1, 0, 1],
            )

    def test_a_successor_starts_without_the_previous_generations_grant(self):
        self.grant()
        # Exercise the scope in isolation. There is no cutover command yet.
        with closing(self.db.connect()) as db:
            db.execute(
                "INSERT INTO project_generations VALUES (?, 2, ?)",
                (self.project["id"], self.db.now()),
            )
            db.commit()
        current = Database(self.db.path).recovery_authority("sample", "operator")
        self.assertEqual(current["generation"], 2)
        self.assertEqual(current["version"], 0)
        self.assertIs(current["enabled"], False)
        with self.assertRaises(ConcurrentUpdateError):
            self.grant(generation=1, version=0)
        grant = self.grant(generation=2, version=0)
        self.assertEqual((grant["generation"], grant["version"]), (2, 1))

    def test_unseeded_project_cannot_display_or_issue_a_recovery_grant(self):
        # Simulate a registration regression in a disposable database.
        with closing(self.db.connect()) as db:
            db.execute("DROP TRIGGER project_first_generation")
            db.commit()
        self.register("unseeded", "2")
        with self.assertRaisesRegex(ConflictError, "no current generation"):
            self.db.recovery_authority("unseeded", "operator")
        with self.assertRaisesRegex(ConflictError, "no current generation"):
            self.grant(project="unseeded")

    def test_large_valid_selectors_are_checked_for_staleness(self):
        high = 2**63 - 1
        for args in ({"version": high}, {"generation": high}):
            with self.subTest(**args), self.assertRaises(ConcurrentUpdateError):
                self.grant(**args)
        self.grant()
        self.admit()
        self.advance()
        with self.assertRaises(ConcurrentUpdateError):
            self.preview(observation=high)

    def test_prior_with_parent_does_not_require_a_history_walk(self):
        from magic_glass_box import baseline_delta
        from magic_glass_box.workspace import GitSnapshotter

        self.point(self.next)
        self.admit()
        self.advance()
        self.grant()
        # The former admission is a real non-root commit. Never traverse
        # its parent chain to establish the presence of this single object.
        original = GitSnapshotter._run
        calls = []

        def run(git, args, **kwargs):
            calls.append((args, kwargs["deadline"]))
            return original(git, args, **kwargs)

        with (
            patch.object(GitSnapshotter, "_run", run),
            patch.object(
                baseline_delta,
                "validate_git_source",
                wraps=baseline_delta.validate_git_source,
            ) as validate,
            self.assertRaisesRegex(ConflictError, "ordinary"),
        ):
            self.preview()
        deadline = calls[0][1]
        self.assertIsNotNone(deadline)
        validate.assert_called_once_with(self.source, deadline=deadline)
        self.assertEqual({end for _, end in calls}, {deadline})
        self.assertEqual(
            [args[args.index("rev-list") :] for args, _ in calls if "rev-list" in args],
            [["rev-list", "--ignore-missing", "--no-walk", "--count", self.next, "--"]],
        )

    def test_only_active_actors_and_a_valid_generation_can_receive_a_grant(self):
        self.db.create_user("other", "Other")
        self.grant(user="other")
        with closing(self.db.connect()) as db:
            db.execute("UPDATE users SET active=0 WHERE handle='other'")
            db.commit()
        with self.assertRaisesRegex(ConflictError, "inactive"):
            self.grant(operator="other")
        self.assertFalse(self.grant(user="other", enabled=False, version=1)["enabled"])
        with self.assertRaisesRegex(ConflictError, "inactive"):
            self.grant(user="other", version=2)
        for kwargs in (
            {"enabled": 1},
            {"version": True},
            {"version": -1},
            {"version": 2**63},
            {"generation": 0},
            {"generation": True},
            {"generation": 2**63},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValidationError):
                self.grant(**kwargs)
        with closing(self.db.connect()) as db:
            db.execute("UPDATE projects SET active=0")
            db.commit()
        with self.assertRaisesRegex(ConflictError, "inactive"):
            self.grant()

    def test_authority_cli_requires_explicit_version_generation_and_operator(self):
        self.admit()
        args = ["--user", "operator"]
        current = self.command("recovery-authority", *args)
        self.assertTrue(self.command("baseline-authority", *args)["enabled"])
        self.assertEqual(current, self.db.recovery_authority("sample", "operator"))
        self.assertEqual((current["generation"], current["version"]), (1, 0))
        self.assertFalse(current["enabled"])
        required = [
            ["--changed-by", "operator"],
            ["--expected-version", "0"],
            ["--generation", "1"],
        ]
        for flag in ([], *required, "generation-only"):
            with (
                self.subTest(flag=flag),
                redirect_stderr(io.StringIO()),
                redirect_stdout(io.StringIO()),
            ):
                change = ["--grant"] if flag else []
                rest = [v for pair in required if pair != flag for v in pair]
                if flag == "generation-only":
                    change, rest = [], ["--generation", "1"]
                self.assertNotEqual(
                    cli.main(
                        [
                            "--db",
                            str(self.db.path),
                            "project",
                            "recovery-authority",
                            "sample",
                            *args,
                            *change,
                            *rest,
                        ]
                    ),
                    0,
                )
        grant = self.command(
            "recovery-authority",
            *args,
            "--grant",
            "--changed-by",
            "operator",
            "--generation",
            "1",
            "--expected-version",
            "0",
        )
        self.assertEqual(grant, self.db.recovery_authority("sample", "operator"))
        self.assertTrue(grant["enabled"])
        self.assertEqual(self.command("recovery-authority", *args), grant)
        self.assertFalse(
            self.command(
                "recovery-authority",
                *args,
                "--revoke",
                "--changed-by",
                "operator",
                "--generation",
                "1",
                "--expected-version",
                "1",
            )["enabled"]
        )
        revoked = self.command("recovery-authority", *args)
        self.assertEqual((revoked["generation"], revoked["version"]), (1, 2))
        self.assertFalse(revoked["enabled"])
        self.assertTrue(self.command("baseline-authority", *args)["enabled"])


class RecoveryPreviewTests(RecoveryFixture):
    def setUp(self):
        super().setUp()
        self.admit()
        self.advance()

    def test_bad_work_cursor_is_rejected_before_checking_authority(self):
        with self.assertRaises(ValidationError):
            self.preview(work_page="bad")
        with self.assertRaisesRegex(ConflictError, "lacks project recovery authority"):
            self.preview()

    def test_verified_new_object_format_describes_the_gap(self):
        self.grant()
        self.source = self.root / "new-format.git"
        self.git(
            "init",
            "--bare",
            "--object-format=sha256",
            "--initial-branch=main",
            str(self.source),
        )
        self.tree = self.git("mktree")
        self.advance()
        view = self.preview()
        self.assertEqual(view["evidence_gap"], "object_format_changed")
        self.assertEqual(view["prior"]["revision"], self.first["remote"])
        self.assertEqual(view["proposed"], {"head": self.new, "tree": self.tree})
        self.assertEqual(len(self.new), 64)
        self.assertEqual(
            self.db.baseline_anchor(self.project["id"]), self.first["remote"]
        )

    def test_unknown_observation_cannot_be_used_for_recovery(self):
        self.grant()
        self.current = self.observe("0" * 40)
        self.assertEqual(self.current["classification"], "unknown")
        with self.assertRaisesRegex(ConflictError, "incomplete observation"):
            self.preview()

    def test_notes_boundary_static_metadata_and_missing_proposed_tree(self):
        self.grant()
        blob = self.git("hash-object", "-w", "--stdin", data=b"3.13\n")
        self.tree = self.git(
            "mktree", data=f"100644 blob {blob}\t.python-version\n".encode()
        )
        self.advance()
        self.lose_commit()
        text = "é" * 1024
        view = self.preview(reason=text, restoration_attempts=text)
        self.assertEqual(view["reason"], text)
        self.assertEqual(view["restoration_attempts"], text)
        self.assertEqual(
            view["proposed_metadata"],
            {".python-version": {"python": "3.13", "oid": blob}},
        )
        with self.assertRaises(ValidationError):
            self.preview(reason=text + "x")
        (self.source / "objects" / self.tree[:2] / self.tree[2:]).unlink()
        with self.assertRaisesRegex(ConflictError, "proposed"):
            self.preview()

    def test_inactive_operator_or_project_blocks_a_granted_preview_before_git(self):
        self.grant()
        self.lose_commit()
        with (
            closing(self.db.connect()) as db,
            patch("magic_glass_box.workspace.GitSnapshotter._run") as run,
        ):
            db.execute("UPDATE users SET active=0")
            db.commit()
            with self.assertRaisesRegex(ConflictError, "inactive"):
                self.preview()
            db.execute("UPDATE users SET active=1")
            db.execute("UPDATE projects SET active=0")
            db.commit()
            with self.assertRaisesRegex(ConflictError, "inactive"):
                self.preview()
            run.assert_not_called()

    def test_corrupt_prior_requires_repair_before_it_can_be_treated_as_absent(self):
        self.grant()
        self.lose_commit()
        raw = self.saved.read_bytes()
        for length in (0, 2, 10, 50):
            with self.subTest(length=length):
                self.original.write_bytes(raw[:length])
                with self.assertRaisesRegex(ConflictError, "repair") as exc:
                    self.preview()
                self.assertNotIn(str(self.source), str(exc.exception))
        self.original.unlink()
        self.assertEqual(self.preview()["evidence_gap"], "admitted_commit_unavailable")

    def test_absence_requires_a_clean_negative_object_lookup(self):
        from magic_glass_box.workspace import GitSnapshotter

        self.grant()
        self.lose_commit()
        original = GitSnapshotter._bounded_process
        for status, out, err in (
            (0, b"", b""),
            (1, b"", b"private diagnostic"),
            (1, b"unexpected", b""),
            (2, b"", b""),
            (-1, b"", b""),
        ):

            def run(git, command, *args, status=status, out=out, err=err, **kwargs):
                if command[-3:] == ["cat-file", "-e", self.base]:
                    return subprocess.CompletedProcess(command, status, out, err)
                return original(git, command, *args, **kwargs)

            with (
                self.subTest(status=status, stdout=out, stderr=err),
                patch.object(GitSnapshotter, "_bounded_process", run),
            ):
                with self.assertRaisesRegex(ConflictError, "repair") as exc:
                    self.preview()
                self.assertNotIn("private", str(exc.exception))
                if err:
                    self.assertIn("Git diagnostics", str(exc.exception))

    def test_timeout_and_ambiguous_history_read_do_not_prove_a_gap(self):
        from magic_glass_box.workspace import GitSnapshotter, WorkspaceError

        self.grant()
        self.lose_commit()
        original = GitSnapshotter._run
        for result in [b"", b"00\n", b"2\n", WorkspaceError("private details")]:
            deadlines = []

            def read(git, args, result=result, deadlines=deadlines, **kwargs):
                deadlines.append(kwargs["deadline"])
                if "rev-list" in args:
                    if isinstance(result, Exception):
                        raise result
                    return result
                return original(git, args, **kwargs)

            with (
                self.subTest(result=result),
                patch.object(GitSnapshotter, "_run", read),
                self.assertRaisesRegex(ConflictError, "prior") as exc,
            ):
                self.preview()
            self.assertNotIn("private", str(exc.exception))
            self.assertEqual(len(set(deadlines)), 1)
            self.assertIsNotNone(deadlines[0])

    def test_restoration_during_proposal_validation_stops_the_preview(self):
        from magic_glass_box.workspace import GitSnapshotter

        self.grant()
        self.lose_commit()
        original = GitSnapshotter._run

        def read(git, args, **kwargs):
            result = original(git, args, **kwargs)
            if "ls-tree" in args and self.saved.exists():
                self.saved.rename(self.original)
            return result

        with (
            patch.object(GitSnapshotter, "_run", read),
            self.assertRaisesRegex(ConflictError, "ordinary"),
        ):
            self.preview()
        self.assertTrue(self.original.exists())

    def test_first_admission_or_baseline_grant_alone_cannot_prepare_recovery(self):
        self.lose_commit()
        self.db.create_user("other", "Other")
        self.grant(user="other")
        with self.assertRaisesRegex(ConflictError, "recovery authority"):
            self.preview()
        self.preview(recorded_by="other")
        with self.assertRaisesRegex(ConflictError, "baseline authority"):
            self.service.preview_baseline(
                "sample",
                source=self.source,
                observation=self.current["sequence"],
                recorded_by="other",
            )
        self.register("fresh", "2")
        self.grant(project="fresh")
        observed = self.observe(self.new, project="fresh")
        with self.assertRaisesRegex(ConflictError, "first admission"):
            self.service.preview_project_recovery(
                "fresh",
                source=self.source,
                observation=observed["sequence"],
                recorded_by="operator",
                generation=1,
                reason="New",
                restoration_attempts="Checked storage",
            )

    def test_missing_commit_preview_is_read_only_exact_and_reproducible_after_restart(
        self,
    ):
        grant = self.grant()
        self.lose_commit()
        state = self.db.project_baseline("sample")
        history = self.db.list_project_observations("sample")
        view = self.preview()
        self.assertEqual(view["authority"], grant)
        self.assertEqual(view["observation"], self.current)
        self.assertEqual(view["prior"]["revision"], self.first["remote"])
        self.assertEqual(view["prior"]["sequence"], self.admitted["sequence"])
        self.assertEqual(view["proposed"], self.current["remote"])
        self.assertEqual(view["last_decision"], self.admitted["sequence"])
        self.assertEqual(view["evidence_gap"], "admitted_commit_unavailable")
        self.assertEqual(view["reason"], "Mirror rebuilt")
        self.assertEqual(
            view["restoration_attempts"], "Archive did not contain the old commit"
        )
        self.assertEqual(
            view["effects"],
            {
                "review_only": True,
                "changes_baseline": False,
                "archives_project": False,
                "activates_successor": False,
                "starts_work": False,
            },
        )
        self.assertNotIn("preview_sha256", view)
        self.assertNotIn(str(self.root), json.dumps(view))
        payload = dict(view)
        digest = payload.pop("recovery_preview_sha256")
        self.assertEqual(
            digest, hashlib.sha256(canonical_json(payload).encode()).hexdigest()
        )
        self.service = ControlPlane(Database(self.db.path))
        self.assertEqual(self.preview(), view)
        self.assertNotEqual(
            self.preview(reason="Different")["recovery_preview_sha256"], digest
        )
        self.assertEqual(
            self.command(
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
            ),
            view,
        )
        args = dict(
            source=self.source,
            observation=self.current["sequence"],
            recorded_by="operator",
        )
        with self.assertRaisesRegex(ConflictError, "prior admission"):
            self.service.preview_baseline("sample", **args, page="first")
        self.saved.rename(self.original)
        with self.assertRaisesRegex(ConflictError, "ordinary"):
            self.preview()
        with self.assertRaises(ConcurrentUpdateError):
            self.service.decide_baseline(
                "sample", **args, decision="admit", preview_sha256=digest
            )
        self.assertEqual(self.db.project_baseline("sample"), state)
        self.assertEqual(self.db.list_project_observations("sample"), history)
        self.assertEqual(self.db.get_project("sample"), self.project)

    def test_fresh_observation_and_current_generation_required_before_git(self):
        self.grant()
        copy = self.root / "copy.git"
        shutil.copytree(self.source, copy)
        with patch("magic_glass_box.workspace.GitSnapshotter._run") as run:
            for change in (
                {"generation": 2},
                {"observation": self.first["sequence"]},
                {"source": copy},
            ):
                with (
                    self.subTest(change=change),
                    self.assertRaises(ConcurrentUpdateError),
                ):
                    self.preview(**change)
            self.db.add_project_context(
                "sample", ProjectContext(purpose="Changed"), self.user
            )
            with self.assertRaises(ConcurrentUpdateError):
                self.preview()
            run.assert_not_called()

    def test_bad_notes_or_selectors_fail_before_git(self):
        self.grant()
        with patch("magic_glass_box.workspace.GitSnapshotter._run") as run:
            for key in ("reason", "restoration_attempts"):
                for value in (None, "", " \t ", "\0", "é" * 1025):
                    with (
                        self.subTest(field=key, value=value),
                        self.assertRaises(ValidationError),
                    ):
                        self.preview(**{key: value})
            for key in ("generation", "observation"):
                for value in (0, False, 2**63, -1):
                    with (
                        self.subTest(field=key, value=value),
                        self.assertRaises(ValidationError),
                    ):
                        self.preview(**{key: value})
            run.assert_not_called()

    def test_oversized_delta_is_still_an_ordinary_comparison_problem(self):
        self.grant()
        blob = self.git("hash-object", "-w", "--stdin", data=b"v")
        self.tree = self.git(
            "mktree",
            data=b"".join(f"100644 blob {blob}\tf{i}\n".encode() for i in range(4097)),
        )
        self.advance()
        with self.assertRaisesRegex(ConflictError, "aggregate"):
            self.service.preview_baseline(
                "sample",
                source=self.source,
                observation=self.current["sequence"],
                recorded_by="operator",
                page="first",
            )
        with self.assertRaisesRegex(ConflictError, "ordinary"):
            self.preview()

    def test_moved_or_missing_proposal_and_missing_source_cannot_seed_a_preview(self):
        self.grant()
        self.lose_commit()
        self.point(self.fork)
        with self.assertRaisesRegex(ConflictError, "branch changed"):
            self.preview()
        self.point(self.new)
        (self.source / "objects" / self.new[:2] / self.new[2:]).unlink()
        with self.assertRaisesRegex(ConflictError, "proposed"):
            self.preview()
        self.source.rename(self.root / "offline")
        with self.assertRaisesRegex(ConflictError, "source"):
            self.preview()

    def test_revoke_and_regrant_during_git_read_invalidates_the_preview(self):
        self.grant()
        self.lose_commit()
        from magic_glass_box.workspace import GitSnapshotter

        original = GitSnapshotter._run
        changed = False

        def interleave(*args, **kwargs):
            nonlocal changed
            if not changed:
                changed = True
                self.grant(enabled=False, version=1)
                self.grant(version=2)
            return original(*args, **kwargs)

        with (
            patch.object(GitSnapshotter, "_run", interleave),
            self.assertRaises(ConcurrentUpdateError),
        ):
            self.preview()
        self.assertTrue(changed)
        self.assertEqual(self.preview()["authority"]["version"], 3)
