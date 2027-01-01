from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from magic_glass_box import cli
from magic_glass_box.db import ConcurrentUpdateError, Database, NotFoundError
from magic_glass_box.domain import ProjectContext, ValidationError
from magic_glass_box.service import ControlPlane
from tests.schema_helpers import drop_krab_recovery


class BaselineFixture(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = Database(self.root / "control-plane.db")
        self.db.initialize()
        self.user = self.db.create_user("operator", "Operator")["id"]
        self.instance = self.db.create_krab_instance("local", "http://localhost:8765")
        self.project = self.register("sample", "1")
        self.service = ControlPlane(self.db)
        self.source = self.root / "upstream.git"
        self.git("init", "--bare", "--initial-branch=other", str(self.source))
        self.tree = self.git("mktree")
        self.base = self.commit("base")
        self.next = self.commit("next", self.base)
        self.fork = self.commit("fork", self.base)
        self.point(self.base)
        self.git("update-ref", "refs/heads/other", self.fork)

    def register(self, key, digit):
        return self.db.create_project(
            instance_id=self.instance["id"],
            krab_project_id="prj_" + digit * 32,
            krab_project_key=key,
            display_name=key,
            context=ProjectContext(purpose="Read only"),
            created_by=self.user,
        )

    def git(self, *args, data=b""):
        return (
            subprocess.run(  # noqa: S603, S607 - disposable local Git fixture
                [
                    shutil.which("git"),
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.org",
                    *args,
                ],
                cwd=self.source if self.source.exists() else self.root,
                env={"PATH": os.environ["PATH"], "HOME": str(self.root)},
                input=data,
                capture_output=True,
                check=True,
            )
            .stdout.decode()
            .strip()
        )

    def commit(self, message, parent=None):
        parents = ["-p", parent] if parent else []
        return self.git("commit-tree", self.tree, *parents, "-m", message)

    def point(self, commit):
        self.git("update-ref", "refs/heads/main", commit)

    def observe(self, baseline=None, project="sample"):
        return self.service.observe_project(
            project,
            source=self.source,
            baseline=self.base if baseline is None else baseline,
        )

    def command(self, action, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(
                ["--db", str(self.db.path), "project", action, "sample", *args]
            )
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue())


class BaselineTests(BaselineFixture):
    def test_first_read_uses_exact_branch_and_pins_both_identities(self):
        observed = self.observe()
        self.assertEqual(observed["classification"], "in_sync")
        self.assertEqual(observed["ref"], "refs/heads/main")
        self.assertEqual(observed["project_id"], self.project["id"])
        self.assertEqual(
            observed["context_version_id"], self.project["context_version_id"]
        )
        self.assertIsNone(observed["previous_remote"])
        self.assertEqual(observed["remote"], {"head": self.base, "tree": self.tree})
        self.assertEqual(observed["baseline"], observed["remote"])
        self.assertEqual(self.db.get_project("sample"), self.project)
        self.assertNotIn(str(self.root), json.dumps(observed))

    def test_graph_relationships_even_with_identical_trees(self):
        self.assertEqual(self.observe(self.next)["classification"], "local_ahead")
        self.point(self.next)
        advanced = self.observe()
        self.assertEqual(advanced["classification"], "remote_ahead")
        self.assertEqual(advanced["previous_remote"]["head"], self.base)
        self.assertEqual(advanced["remote"]["head"], self.next)
        self.assertEqual(advanced["baseline"]["head"], self.base)
        self.assertEqual(self.observe(self.fork)["classification"], "diverged")
        self.assertEqual(
            self.observe(self.commit("other"))["classification"], "diverged"
        )
        self.point(self.fork)
        self.assertEqual(self.observe()["classification"], "rewritten")
        self.point(self.commit("merge", self.fork))
        self.assertEqual(self.observe()["classification"], "remote_ahead")

    def test_unknown_never_substitutes_head_or_forgets_a_rewind(self):
        self.point(self.next)
        first = self.observe()
        self.git("update-ref", "-d", "refs/heads/main")
        unavailable = self.observe()
        self.assertEqual(unavailable["classification"], "unknown")
        self.assertIsNone(unavailable["remote"])
        self.assertEqual(unavailable["baseline"], first["baseline"])
        self.assertEqual(unavailable["previous_remote"], first["remote"])
        self.assertNotIn("fatal", json.dumps(unavailable))
        self.point(self.base)
        self.service = ControlPlane(Database(self.db.path))
        rewind = self.observe()
        self.assertEqual(rewind["classification"], "rewritten")
        self.assertEqual(rewind["remote"], first["baseline"])
        self.assertEqual(rewind["previous_remote"], first["remote"])
        self.assertEqual(
            self.db.list_project_observations("sample"), [rewind, unavailable, first]
        )
        self.assertEqual(self.db.list_project_observations("sample", limit=1), [rewind])
        self.assertEqual(self.db.get_project("sample"), self.project)

    def test_pruned_old_tip_does_not_leave_the_stream_permanently_unknown(self):
        self.point(self.next)
        prior = self.observe()
        self.point(self.fork)
        self.git("reflog", "expire", "--expire=now", "--all")
        self.git("gc", "--prune=now", "--quiet")
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("cat-file", "-t", self.next)
        rewrite = self.observe()
        self.assertEqual(rewrite["classification"], "rewritten")
        self.assertEqual(rewrite["previous_remote"], prior["remote"])
        self.assertEqual(rewrite["remote"]["head"], self.fork)
        self.point(self.commit("after rewrite", self.fork))
        recovered = self.observe()
        self.assertEqual(recovered["classification"], "remote_ahead")
        self.assertEqual(recovered["previous_remote"], rewrite["remote"])

    def test_corrupt_previous_tip_cannot_be_counted_as_pruned(self):
        self.point(self.next)
        prior = self.observe()
        self.point(self.fork)
        obj = self.source / "objects" / self.next[:2] / self.next[2:]
        saved = obj.rename(self.root / "saved-tip")
        obj.touch()
        damaged = self.observe()
        self.assertEqual(damaged["classification"], "unknown")
        self.assertEqual(damaged["unavailable"], "history")
        self.assertEqual(damaged["previous_remote"], prior["remote"])
        saved.replace(obj)
        restored = self.observe()
        self.assertEqual(restored["classification"], "rewritten")
        self.assertEqual(restored["previous_remote"], prior["remote"])

    def test_an_incomplete_new_history_cannot_prove_a_rewrite(self):
        self.point(self.next)
        prior = self.observe()
        missing = self.commit("missing parent", self.base)
        tip = self.commit("broken", missing)
        self.point(tip)
        for oid in (self.next, missing):
            (self.source / "objects" / oid[:2] / oid[2:]).unlink()
        result = self.observe(tip)
        self.assertEqual(result["classification"], "unknown")
        self.assertEqual(result["unavailable"], "history")
        self.assertEqual(result["previous_remote"], prior["remote"])

    def test_unknown_history_and_unavailable_source(self):
        missing = self.observe("0" * 40)
        self.assertEqual(missing["classification"], "unknown")
        self.assertIsNone(missing["baseline"]["tree"])
        self.assertEqual(missing["remote"]["head"], self.base)
        (self.source / "shallow").write_text(self.base + "\n")
        self.assertEqual(self.observe(self.fork)["classification"], "unknown")
        self.source.rename(self.root / "gone")
        result = self.observe()
        self.assertEqual(result["classification"], "unknown")
        self.assertIsNone(result["remote"])
        self.assertIsNone(result["baseline"]["tree"])

    def test_scope_isolates_projects_sources_and_branches(self):
        self.register("second", "2")
        self.point(self.next)
        self.observe()
        self.point(self.base)
        self.assertIsNone(self.observe(project="second")["previous_remote"])
        self.assertEqual(len(self.db.list_project_observations("sample")), 1)
        other = self.root / "second.git"
        shutil.copytree(self.source, other)
        first_source = self.source
        self.source = other
        self.assertIsNone(self.observe()["previous_remote"])
        self.source = first_source
        self.db.add_project_context(
            "sample", ProjectContext(purpose="Other", default_branch="other"), self.user
        )
        changed = self.observe()
        self.assertEqual(changed["ref"], "refs/heads/other")
        self.assertIsNone(changed["previous_remote"])
        self.assertEqual(changed["remote"]["head"], self.fork)

    def test_rejects_bad_input_without_writing_history(self):
        for value in ("HEAD", self.base[:8], "--help", "A" * 40, "a" * 41, "", True):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                self.observe(value)
        self.source = Path("relative")
        with self.assertRaises(ValidationError):
            self.observe()
        for n in (0, 501, True, 1.5):
            with self.assertRaises(ValidationError):
                self.db.list_project_observations("sample", limit=n)
        with self.assertRaises(NotFoundError):
            self.db.list_project_observations("missing")
        self.assertEqual(self.db.list_project_observations("sample"), [])

    def test_observer_ignores_ambient_git_redirects_and_replace_refs(self):
        self.point(self.next)
        self.git("replace", self.next, self.fork)
        self.git("pack-refs", "--all")
        before = self.git("show-ref")
        with patch.dict(
            os.environ, GIT_DIR="/missing", GIT_OBJECT_DIRECTORY="/missing"
        ):
            observed = self.observe()
        self.assertEqual(observed["classification"], "remote_ahead")
        self.assertEqual(observed["remote"]["head"], self.next)
        self.assertEqual(before, self.git("show-ref"))
        self.assertFalse((self.source / "index").exists())

    def test_history_is_append_only(self):
        self.observe()
        with closing(self.db.connect()) as conn:
            for sql in (
                "DELETE FROM project_observations",
                "UPDATE project_observations SET ref='refs/heads/other'",
            ):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(sql)
        self.assertEqual(len(self.db.list_project_observations("sample")), 1)

    def test_bounded_history_keeps_repeat_attempts_in_sequence_order(self):
        self.source = self.root / "offline"
        rows = [self.observe() for _ in range(21)]
        self.assertEqual(self.db.list_project_observations("sample"), rows[:0:-1])
        self.assertEqual(self.command("observations"), rows[:0:-1])
        self.assertEqual(self.command("observations", "--limit", "500"), rows[::-1])
        self.assertEqual(
            self.db.list_project_observations("sample", limit=500), rows[::-1]
        )
        self.assertEqual(len({row["sequence"] for row in rows}), 21)
        for row in rows:
            self.assertIsNone(row["previous_remote"])
            self.assertEqual(row["baseline"], {"head": self.base, "tree": None})
            self.assertEqual(row["unavailable"], "source")

    def test_slow_reader_cannot_publish_over_a_later_observation_or_context(self):
        from magic_glass_box.baseline import GitBaselineObserver

        original = GitBaselineObserver.observe

        def race(observer, **kwargs):
            value = original(observer, **kwargs)
            self.point(self.next)
            with patch.object(GitBaselineObserver, "observe", original):
                self.observe()
            return value

        def revise(observer, **kwargs):
            value = original(observer, **kwargs)
            self.db.add_project_context(
                "sample", ProjectContext(purpose="New"), self.user
            )
            return value

        for change in (race, revise):
            with (
                patch.object(GitBaselineObserver, "observe", change),
                self.assertRaises(ConcurrentUpdateError),
            ):
                self.observe()
        history = self.db.list_project_observations("sample")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["remote"]["head"], self.next)

    def test_cli_observation_and_history(self):
        args = ("--source", str(self.source), "--baseline", self.base)
        self.assertEqual(self.command("observations"), [])
        row = self.command("observe", *args)
        self.assertEqual(row["classification"], "in_sync")
        self.assertEqual(self.command("observations", "--limit", "1"), [row])

    def test_cli_rejects_invalid_limits_and_explains_the_source_boundary(self):
        for value in ("0", "501", "1.5"):
            with (
                self.subTest(limit=value),
                redirect_stderr(io.StringIO()) as err,
                self.assertRaises(SystemExit) as exit_status,
            ):
                cli.main(["project", "observations", "sample", "--limit", value])
            self.assertEqual(exit_status.exception.code, 2)
            self.assertIn("--limit", err.getvalue())
        with redirect_stderr(io.StringIO()) as err:
            code = cli.main(
                [
                    "--db",
                    str(self.db.path),
                    "project",
                    "observe",
                    "sample",
                    "--source",
                    "/repo/../other",
                    "--baseline",
                    self.base,
                ]
            )
        self.assertNotEqual(code, 0)
        self.assertIn("..", err.getvalue())
        self.assertEqual(self.db.list_project_observations("sample"), [])

    def test_cli_help_describes_the_source_and_history_limits(self):
        for action, fragments in (
            ("observe", ["absolute path", "bare Git repository"]),
            ("observations", ["1 to 500", "default 20"]),
        ):
            with (
                self.subTest(command=action),
                redirect_stdout(io.StringIO()) as out,
                self.assertRaises(SystemExit) as status,
            ):
                cli.main(["project", action, "--help"])
            self.assertEqual(status.exception.code, 0)
            for fragment in fragments:
                self.assertIn(fragment, " ".join(out.getvalue().split()))

    def test_upgrade_from_59_preserves_context_without_guessing_a_baseline(self):
        with closing(self.db.connect()) as conn:
            drop_krab_recovery(conn)
            conn.executescript(
                "DROP TRIGGER project_first_generation; "
                "DROP VIEW frozen_projects; "
                "DROP TABLE project_recovery_confirmations; "
                "DROP TABLE project_recovery_events; "
                "DROP TABLE recovery_authority_versions; "
                "DROP TABLE project_generations; "
                "DROP TABLE baseline_decisions; "
                "DROP TABLE baseline_authority_versions; "
                "DROP TABLE IF EXISTS project_observations; PRAGMA user_version = 59;"
            )
        self.assertEqual(self.db.initialize()["schema_version"], 69)
        self.assertEqual(self.db.get_project("sample"), self.project)
        self.assertEqual(self.db.list_project_observations("sample"), [])
        row = self.observe()
        self.db.initialize()
        self.assertEqual(self.db.list_project_observations("sample"), [row])

    def test_unmigrated_commands_name_the_old_schema_before_git_io(self):
        with closing(self.db.connect()) as conn:
            drop_krab_recovery(conn)
            conn.executescript(
                "DROP TRIGGER project_first_generation; "
                "DROP VIEW frozen_projects; "
                "DROP TABLE project_recovery_confirmations; "
                "DROP TABLE project_recovery_events; "
                "DROP TABLE recovery_authority_versions; "
                "DROP TABLE project_generations; "
                "DROP TABLE baseline_decisions; "
                "DROP TABLE baseline_authority_versions; "
                "DROP TABLE project_observations; PRAGMA user_version = 59;"
            )
        args = ("--source", str(self.source), "--baseline", self.base)
        for command in (("observe", *args), ("observations",)):
            with (
                self.subTest(command=command),
                patch("magic_glass_box.baseline.GitBaselineObserver.observe") as read,
                redirect_stderr(io.StringIO()) as err,
                redirect_stdout(io.StringIO()) as out,
            ):
                rc = cli.main(
                    [
                        "--db",
                        str(self.db.path),
                        "project",
                        command[0],
                        "sample",
                        *command[1:],
                    ]
                )
                self.assertNotEqual(rc, 0)
                self.assertIn("database schema 59 is not supported", err.getvalue())
                self.assertEqual(out.getvalue(), "")
                read.assert_not_called()

    def test_unwritable_scratch_is_an_unknown_observation(self):
        prior = self.observe()
        with patch(
            "magic_glass_box.baseline.tempfile.TemporaryDirectory",
            side_effect=OSError("cannot create private path"),
        ):
            row = self.observe()
        self.assertEqual(row["classification"], "unknown")
        self.assertEqual(row["unavailable"], "source")
        self.assertEqual(row["previous_remote"], prior["remote"])
        self.assertIsNone(row["remote"])
        self.assertNotIn("private path", json.dumps(row))
        self.assertEqual(self.db.list_project_observations("sample"), [row, prior])

    def test_another_writer_is_excluded_between_recheck_and_insert(self):
        connect = self.db.connect
        attempts = []
        with closing(connect()) as competitor:
            competitor.execute("PRAGMA busy_timeout = 0")

            def try_write(statement):
                if (
                    statement.startswith("INSERT INTO project_observations")
                    and not attempts
                ):
                    try:
                        competitor.execute("BEGIN IMMEDIATE")
                    except sqlite3.OperationalError as exc:
                        attempts.append(exc.sqlite_errorcode)
                    else:
                        attempts.append(sqlite3.SQLITE_OK)
                        competitor.rollback()

            def instrument():
                connection = connect()
                connection.set_trace_callback(try_write)
                return connection

            with patch.object(self.db, "connect", instrument):
                row = self.observe()
            self.assertEqual(attempts, [sqlite3.SQLITE_BUSY])
            competitor.execute("BEGIN IMMEDIATE")
            competitor.rollback()
        self.assertEqual(self.db.list_project_observations("sample"), [row])

    def test_changed_tree_with_hooks_stays_read_only(self):
        marker = self.root / "ran"
        hook = self.source / "hooks" / "reference-transaction"
        hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        hook.chmod(0o700)
        self.git("config", "core.hooksPath", str(hook.parent))
        self.git("config", "log.showSignature", "true")
        self.git("config", "gpg.program", str(hook))
        blob = self.git("hash-object", "-w", "--stdin", data=b"v2")
        self.tree = self.git("mktree", data=f"100644 blob {blob}\tuv.lock\n".encode())
        tip = self.commit("dependency change", self.base)
        self.point(tip)
        self.assertTrue(marker.is_file())
        marker.unlink()
        self.git("gc", "--quiet")
        marker.unlink(missing_ok=True)

        def snapshot():
            return {
                p.relative_to(self.source): p.read_bytes()
                for p in self.source.rglob("*")
                if p.is_file()
            }

        before = snapshot()
        latest = self.observe()
        self.assertEqual(latest["remote"], {"head": tip, "tree": self.tree})
        self.assertNotEqual(latest["baseline"]["tree"], self.tree)
        self.assertIsNone(latest["unavailable"])
        self.assertFalse(marker.exists())
        self.assertEqual(before, snapshot())

    def test_missing_comparison_does_not_consume_a_rewrite(self):
        self.point(self.next)
        previous = self.observe()
        self.point(self.fork)
        partial = self.observe("0" * 40)
        self.assertEqual(partial["classification"], "unknown")
        self.assertEqual(partial["remote"]["head"], self.fork)
        recovered = self.observe()
        self.assertEqual(recovered["previous_remote"], previous["remote"])
        self.assertEqual(recovered["classification"], "rewritten")
        self.assertEqual(partial["unavailable"], "baseline")
        self.assertEqual(self.db.status()["counts"]["project_observations"], 3)

    def test_only_a_complete_bare_source_counts_and_reasons_are_bounded(self):
        self.source = self.root / "checkout"
        self.git("init", "--initial-branch=main", str(self.source))
        self.assertEqual(self.observe()["unavailable"], "source")
        self.source = self.source / ".git"
        self.assertEqual(self.observe()["unavailable"], "source")
        self.source = self.root / "upstream.git"
        self.git("update-ref", "-d", "refs/heads/main")
        result = self.observe()
        self.assertEqual(result["unavailable"], "remote")
        self.assertIsNone(result["remote"])
        self.assertEqual(result["classification"], "unknown")

    def test_git_failure_does_not_leak_private_diagnostics(self):
        from magic_glass_box.workspace import GitSnapshotter, WorkspaceError

        with patch.object(
            GitSnapshotter, "_run", side_effect=WorkspaceError("private fixture")
        ):
            value = self.observe()
        self.assertEqual(value["unavailable"], "source")
        self.assertEqual(value["classification"], "unknown")
        self.assertNotIn("private fixture", json.dumps(value))

    def test_sha256_object_format_and_baseline_width(self):
        self.source = self.root / "sha256.git"
        self.git("init", "--bare", "--object-format=sha256", str(self.source))
        self.tree = self.git("mktree")
        self.base = self.commit("root")
        self.point(self.base)
        latest = self.observe()
        self.assertEqual(latest["classification"], "in_sync")
        self.assertEqual(latest["remote"], {"head": self.base, "tree": self.tree})
        short = self.observe(self.base[:40])
        self.assertEqual(short["classification"], "unknown")
        self.assertEqual(short["unavailable"], "baseline")

    def test_format_transition_is_visible_once_then_uses_the_new_verified_tip(self):
        prior = self.observe()
        self.source.rename(self.root / "retired.git")
        self.git("init", "--bare", "--object-format=sha256", str(self.source))
        self.tree = self.git("mktree")
        root = self.commit("new repository")
        tip = self.commit("first", root)
        self.point(tip)
        missing = self.observe()
        self.assertEqual(missing["unavailable"], "baseline")
        self.assertEqual(missing["previous_remote"], prior["remote"])
        boundary = self.observe(root)
        self.assertEqual(boundary["classification"], "unknown")
        self.assertEqual(boundary["unavailable"], "object_format")
        self.assertEqual(boundary["previous_remote"], prior["remote"])
        self.assertEqual(boundary["remote"], {"head": tip, "tree": self.tree})
        self.assertEqual(boundary["source_id"], prior["source_id"])
        self.assertEqual(boundary["baseline"], {"head": root, "tree": self.tree})

        self.service = ControlPlane(Database(self.db.path))
        self.point(root)
        rewind = self.observe(root)
        self.assertEqual(rewind["previous_remote"], boundary["remote"])
        self.assertEqual(rewind["classification"], "rewritten")
        restored = self.observe(root)
        self.assertEqual(restored["classification"], "in_sync")
        self.assertEqual(
            self.db.list_project_observations("sample"),
            [restored, rewind, boundary, missing, prior],
        )

    def test_inactive_project_does_not_read_or_record(self):
        from magic_glass_box.baseline import GitBaselineObserver
        from magic_glass_box.db import ConflictError

        with closing(self.db.connect()) as conn:
            conn.execute("UPDATE projects SET active=0")
            conn.commit()
        with (
            patch.object(GitBaselineObserver, "observe") as read,
            self.assertRaises(ConflictError),
        ):
            self.observe()
        read.assert_not_called()
        self.assertEqual(self.db.list_project_observations("sample"), [])

    def test_deactivation_during_git_io_refuses_publication(self):
        from magic_glass_box.baseline import GitBaselineObserver

        observe = GitBaselineObserver.observe

        def revoke(observer, **kwargs):
            value = observe(observer, **kwargs)
            with closing(self.db.connect()) as conn:
                conn.execute("UPDATE projects SET active=0")
                conn.commit()
            return value

        with (
            patch.object(GitBaselineObserver, "observe", revoke),
            self.assertRaises(ConcurrentUpdateError),
        ):
            self.observe()
        self.assertEqual(self.db.list_project_observations("sample"), [])


class GitObservationBoundaryTests(unittest.TestCase):
    """Exercise malformed and partial Git results without mutating an object store."""

    def setUp(self):
        from magic_glass_box.baseline import GitBaselineObserver, Revision

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / "unavailable.git"
        self.source.mkdir()
        self.observer = GitBaselineObserver(self.source)
        self.previous = Revision("a" * 40, "b" * 40)
        self.head = "c" * 40
        self.tree = "d" * 40
        self.base = "e" * 40
        self.ref = "refs/heads/release/3.1"
        self.outputs = [
            b"true\nfalse\nsha1\n",
            self.head.encode() + b"\n",
            b"commit\n",
            self.tree.encode() + b"\n",
            b"commit\n",
            self.previous.tree.encode() + b"\n",
            b"0\t1\n",
            b"0\t2\n",
        ]

    def read(self):
        return self.observer.observe(
            ref=self.ref, baseline=self.base, previous=self.previous
        )

    def test_one_ref_read_exact_graph_inputs_and_one_bounded_budget(self):
        from magic_glass_box.workspace import GitSnapshotter, validate_git_source

        with (
            patch("magic_glass_box.baseline.time.monotonic", return_value=100.0),
            patch(
                "magic_glass_box.baseline.GitSnapshotter",
                return_value=GitSnapshotter(timeout=1.25),
            ),
            patch(
                "magic_glass_box.baseline.validate_git_source",
                wraps=validate_git_source,
            ) as validate,
            patch.object(GitSnapshotter, "_run", side_effect=self.outputs) as runner,
        ):
            event = self.read()
        self.assertEqual(event.classification, "remote_ahead")
        self.assertEqual(event.remote.head, self.head)
        self.assertEqual(event.remote.tree, self.tree)
        self.assertEqual(event.previous_remote, self.previous)
        self.assertEqual(event.baseline_head, self.base)
        self.assertEqual(event.baseline_tree, self.previous.tree)
        self.assertIsNone(event.unavailable)
        self.assertEqual(
            [call.args[0][3:] for call in runner.call_args_list],
            [
                [
                    "rev-parse",
                    "--is-bare-repository",
                    "--is-shallow-repository",
                    "--show-object-format",
                ],
                ["show-ref", "--verify", "--hash", self.ref],
                ["cat-file", "-t", self.head],
                ["rev-parse", "--verify", self.head + "^{tree}"],
                ["cat-file", "-t", self.base],
                ["rev-parse", "--verify", self.base + "^{tree}"],
                ["rev-list", "--left-right", "--count", self.base + "..." + self.head],
                [
                    "rev-list",
                    "--left-right",
                    "--count",
                    self.previous.head + "..." + self.head,
                ],
            ],
        )
        deadline = runner.call_args.kwargs["deadline"]
        self.assertEqual(deadline, 101.25)
        validate.assert_called_once_with(self.source, deadline=deadline)
        for call in runner.call_args_list:
            self.assertEqual(
                call.args[0][:3],
                [f"--git-dir={self.source}", "-c", "core.commitGraph=false"],
            )
            self.assertEqual(call.kwargs["deadline"], deadline)
            self.assertEqual(call.kwargs["limit"], 256)
            self.assertTrue(Path(call.kwargs["environment"]["HOME"]).is_absolute())
            self.assertEqual(call.kwargs["environment"]["GIT_GRAFT_FILE"], os.devnull)
            self.assertEqual(call.kwargs["environment"]["GIT_NO_LAZY_FETCH"], "1")

    def test_source_identity_uses_the_exact_bounded_absolute_path(self):
        from magic_glass_box.baseline import GitBaselineObserver

        name = "/a" + "é" * 2047
        self.assertEqual(len(name.encode()), 4096)
        self.assertEqual(
            GitBaselineObserver(Path(name)).source_id,
            "local-git:" + hashlib.sha256(name.encode()).hexdigest(),
        )
        for path in (name + "a", "/repo/../other"):
            with self.subTest(path=path), self.assertRaises(ValidationError):
                GitBaselineObserver(Path(path))

    def test_identical_tip_reuses_verified_tree_without_another_git_read(self):
        from magic_glass_box.workspace import GitSnapshotter

        with patch.object(GitSnapshotter, "_run", side_effect=self.outputs[:4]):
            event = self.observer.observe(
                ref=self.ref, baseline=self.head, previous=None
            )
        self.assertEqual(event.classification, "in_sync")
        self.assertEqual(event.baseline_tree, self.tree)
        self.assertEqual(event.remote.tree, self.tree)

    def test_bad_ref_never_reaches_git(self):
        from magic_glass_box.workspace import GitSnapshotter

        with patch.object(GitSnapshotter, "_run") as runner:
            for self.ref in ("main", "refs/tags/v1", "refs/heads/../releases"):
                with self.assertRaises(ValidationError):
                    self.read()
            runner.assert_not_called()

    def test_noncanonical_previous_pair_never_enters_git_history_queries(self):
        from magic_glass_box.baseline import Revision
        from magic_glass_box.workspace import GitSnapshotter

        for previous in (
            Revision("A" * 40, "b" * 40),
            Revision("a" * 40, "Z" * 40),
            Revision("a" * 40, "b" * 64),
            Revision("X" * 64, "b" * 64),
            Revision("a" * 12, "b" * 12),
            Revision(None, "b" * 40),
        ):
            with (
                self.subTest(previous=previous),
                patch.object(GitSnapshotter, "_run", side_effect=self.outputs) as git,
            ):
                self.previous = previous
                result = self.read()
                self.assertEqual(result.classification, "unknown")
                self.assertEqual(result.unavailable, "history")
                self.assertEqual(result.remote, Revision(self.head, self.tree))
                self.assertEqual(git.call_count, len(self.outputs) - 1)
                self.assertEqual(
                    git.call_args.args[0][3:],
                    [
                        "rev-list",
                        "--left-right",
                        "--count",
                        self.base + "..." + self.head,
                    ],
                )

    def test_mixed_object_formats_cannot_prove_a_rewrite(self):
        from magic_glass_box.baseline import Revision
        from magic_glass_box.workspace import GitSnapshotter

        self.previous = Revision("a" * 64, "b" * 64)
        with patch.object(GitSnapshotter, "_run", side_effect=self.outputs) as runner:
            result = self.read()
        self.assertEqual(result.classification, "unknown")
        self.assertEqual(result.unavailable, "object_format")
        self.assertEqual(result.previous_remote, self.previous)
        self.assertNotIn(self.previous.head, repr(runner.call_args_list))

    def test_failed_history_cannot_advance_a_format_transition(self):
        from magic_glass_box.baseline import Revision
        from magic_glass_box.workspace import GitSnapshotter, WorkspaceError

        self.previous = Revision("a" * 64, "b" * 64)
        outputs = self.outputs[:6] + [WorkspaceError("history unavailable")]
        with patch.object(GitSnapshotter, "_run", side_effect=outputs):
            result = self.read()
        self.assertEqual(result.classification, "unknown")
        self.assertEqual(result.unavailable, "history")
        self.assertEqual(result.previous_remote, self.previous)
        self.assertEqual(result.baseline_head, self.base)
        self.assertEqual(result.baseline_tree, "b" * 40)
        self.assertEqual(result.remote, Revision(self.head, self.tree))

    def test_silent_status_one_only_signals_absence_for_the_existence_check(self):
        from magic_glass_box.workspace import (
            GitObjectMissing,
            GitSnapshotter,
            WorkspaceError,
        )

        def fail(command, **kwargs):
            return subprocess.CompletedProcess(command, 1, b"", b"")

        reader = GitSnapshotter(binary=Path("/usr/bin/git"), runner=fail)
        for command, expected in (
            (["cat-file", "-e", self.head], GitObjectMissing),
            (["cat-file", "-t", self.head], WorkspaceError),
            (["show-ref", "--verify", self.ref], WorkspaceError),
        ):
            with self.subTest(command=command):
                with self.assertRaises(WorkspaceError) as exc:
                    reader._run(command, environment={}, operation="probe", limit=256)
                self.assertIs(type(exc.exception), expected)

    def test_pruned_tip_proof_uses_constant_output_even_for_large_histories(self):
        from magic_glass_box.workspace import (
            GitObjectMissing,
            GitSnapshotter,
            WorkspaceError,
        )

        outputs = self.outputs[:-1] + [
            WorkspaceError("comparison failed"),
            b"0\n",
            GitObjectMissing("absent"),
            b"250000\n",
        ]
        with patch.object(GitSnapshotter, "_run", side_effect=outputs) as git:
            event = self.read()
        self.assertEqual(event.classification, "rewritten")
        probe, existence, walk = git.call_args_list[-3:]
        self.assertEqual(
            probe.args[0][3:],
            [
                "rev-list",
                "--ignore-missing",
                "--no-walk",
                "--count",
                self.previous.head,
                "--",
            ],
        )
        self.assertEqual(existence.args[0][3:], ["cat-file", "-e", self.previous.head])
        self.assertEqual(walk.args[0][3:], ["rev-list", "--count", self.head, "--"])
        for call in (probe, existence, walk):
            self.assertEqual(call.kwargs["limit"], 256)
            self.assertEqual(
                call.kwargs["deadline"], git.call_args_list[0].kwargs["deadline"]
            )

    def test_prior_lookup_failure_alone_cannot_establish_a_rewrite(self):
        from magic_glass_box.workspace import (
            GitObjectMissing,
            GitSnapshotter,
            WorkspaceError,
        )

        missing = GitObjectMissing("absent")
        for proof in (
            [b"1\n"],
            [b"invalid\n"],
            [b""],
            [b"0\n", b""],
            [b"0\n", WorkspaceError("ambiguous")],
            [b"0\n", missing, b"0\n"],
            [b"0\n", missing, b"-1\n"],
            [b"0\n", missing, b"00\n"],
            [b"0\n", missing, b"1x\n"],
            [b"0\n", missing, b""],
            [b"0\n", missing, WorkspaceError("incomplete walk")],
        ):
            outputs = self.outputs[:-1] + [WorkspaceError("comparison failed"), *proof]
            with (
                self.subTest(proof=proof),
                patch.object(GitSnapshotter, "_run", side_effect=outputs),
            ):
                event = self.read()
                self.assertEqual(event.classification, "unknown")
                self.assertEqual(event.unavailable, "history")
                self.assertEqual(event.previous_remote, self.previous)

    def test_failed_baseline_comparison_cannot_use_the_prior_tip_fallback(self):
        from magic_glass_box.workspace import GitSnapshotter, WorkspaceError

        outputs = self.outputs[:6] + [WorkspaceError("comparison unavailable")]
        with patch.object(GitSnapshotter, "_run", side_effect=outputs):
            event = self.read()
        self.assertEqual(event.classification, "unknown")
        self.assertEqual(event.unavailable, "history")
        self.assertEqual(event.previous_remote, self.previous)

    def test_refuses_malformed_data_instead_of_guessing_ancestry(self):
        from magic_glass_box.workspace import GitSnapshotter, WorkspaceError

        for index, value, stage in (
            (0, b"true\ntrue\nsha1\n", "source"),
            (0, b"true\nfalse\nother\n", "source"),
            (1, b"x" * 40, "remote"),
            (1, b"c" * 64, "remote"),
            (1, b"\xff", "remote"),
            (2, b"tag\n", "remote"),
            (3, b"z" * 40, "remote"),
            (3, b"d" * 64, "remote"),
            (4, b"blob\n", "baseline"),
            (5, b"corrupt", "baseline"),
            (6, b"0\t0", "history"),
            (6, b"0 2", "history"),
            (7, b"0\tbad", "history"),
            (7, WorkspaceError("missing commit"), "history"),
        ):
            responses = self.outputs.copy()
            responses[index] = value
            if isinstance(value, WorkspaceError):
                responses.append(WorkspaceError("walk unavailable"))
            if stage == "remote":
                responses = responses[: index + 1] + self.outputs[4:6]
            with (
                self.subTest(index=index, stage=stage, value=value),
                patch.object(GitSnapshotter, "_run", side_effect=responses),
            ):
                observation = self.read()
                self.assertEqual(observation.classification, "unknown")
                self.assertEqual(observation.unavailable, stage)
                self.assertEqual(observation.previous_remote, self.previous)
                self.assertEqual(observation.remote is None, index < 4)
                self.assertEqual(
                    observation.baseline_tree is None, stage in ("source", "baseline")
                )
