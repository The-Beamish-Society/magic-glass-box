from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from unittest.mock import patch

from magic_glass_box.baseline import GitBaselineObserver
from magic_glass_box.db import ConcurrentUpdateError, ConflictError, Database
from magic_glass_box.domain import ProjectContext, ValidationError, canonical_json
from tests.schema_helpers import drop_krab_recovery
from tests.test_baseline import BaselineFixture


class AdmissionTests(BaselineFixture):
    def grant(self, *, user="operator", enabled=True, version=0):
        return self.db.set_baseline_authority(
            "sample",
            user_handle=user,
            enabled=enabled,
            changed_by="operator",
            expected_version=version,
        )

    def preview(self, observation, **kwargs):
        return self.service.preview_baseline(
            "sample",
            source=self.source,
            observation=observation["sequence"],
            recorded_by=kwargs.get("actor", "operator"),
        )

    def decide(self, preview, decision="admit", **overrides):
        args = {
            "source": self.source,
            "observation": preview["observation"]["sequence"],
            "recorded_by": "operator",
            "preview_sha256": preview["preview_sha256"],
            "decision": decision,
        }
        return self.service.decide_baseline("sample", **(args | overrides))

    def state(self):
        return self.db.project_baseline("sample")

    def test_explicit_first_admission_is_not_the_comparison_pin(self):
        self.assertEqual(self.state(), {"admitted": None, "decisions": []})
        grant = self.grant()
        observed = self.observe(self.fork)
        preview = self.preview(observed)
        self.assertEqual(preview["observation"], observed)
        self.assertEqual(preview["authority"], grant)
        self.assertIsNone(preview["prior"])
        self.assertIsNone(preview["last_decision"])
        self.assertIsNone(preview["delta"]["paths"])
        digest = preview.pop("preview_sha256")
        self.assertEqual(
            digest, hashlib.sha256(canonical_json(preview).encode()).hexdigest()
        )
        preview["preview_sha256"] = digest
        self.assertIsNone(self.state()["admitted"])
        result = self.decide(preview)
        self.assertEqual(result["decision"], "admit")
        self.assertEqual(result["preview"], preview)
        self.assertEqual(result["recorded_by"], self.user)
        self.assertEqual(result["project_id"], self.project["id"])
        self.assertEqual(result["observation_sequence"], observed["sequence"])
        self.assertIn("decided_at", result)
        state = Database(self.db.path).project_baseline("sample")
        self.assertEqual(state["admitted"], result)
        self.assertEqual(state["decisions"], [result])
        self.assertEqual(self.db.get_project("sample"), self.project)
        self.assertEqual(self.db.list_project_observations("sample"), [observed])
        self.assertNotIn(str(self.source), json.dumps(state))
        self.assertEqual(self.git("rev-parse", "main"), self.base)

    def test_new_pin_cannot_skip_a_large_advance_but_net_change_can_shrink(self):
        self.grant()
        first = self.decide(self.preview(self.observe()))
        blob = self.git("hash-object", "-w", "--stdin", data=b"x")
        entries = [f"100644 blob {blob}\tf{i}\n".encode() for i in range(257)]
        self.tree = self.git("mktree", data=b"".join(entries))
        large = self.commit("large", self.base)
        self.point(large)
        observed = self.observe(large)
        self.assertEqual(observed["classification"], "in_sync")
        with self.assertRaisesRegex(ConflictError, "path limit"):
            self.preview(observed)
        self.assertEqual(self.state(), {"admitted": first, "decisions": [first]})

        self.tree = self.git("mktree", data=entries[0])
        smaller = self.commit("reduce net change", large)
        self.point(smaller)
        preview = self.preview(self.observe(smaller))
        self.assertEqual(preview["prior"]["sequence"], first["sequence"])
        self.assertEqual([p["path"] for p in preview["delta"]["paths"]], ["f0"])
        self.assertEqual(self.state()["admitted"], first)
        accepted = self.decide(preview)
        self.assertEqual(self.state()["decisions"], [accepted, first])

    def test_new_pin_cannot_replace_missing_admitted_objects(self):
        self.grant()
        first = self.decide(self.preview(self.observe()))
        other = self.commit("unrelated")
        self.point(other)
        observed = self.observe(other)
        obj = self.source / "objects" / self.base[:2] / self.base[2:]
        saved = obj.rename(self.root / "archived-object")
        with self.assertRaisesRegex(ConflictError, "prior admission"):
            self.preview(observed)
        self.assertEqual(self.state(), {"admitted": first, "decisions": [first]})
        saved.rename(obj)
        preview = self.preview(self.observe(other))
        self.assertEqual(preview["prior"]["sequence"], first["sequence"])
        self.assertEqual(preview["delta"]["paths"], [])
        self.assertEqual(self.state()["admitted"], first)

    def test_decline_retains_old_admission_and_consumes_preview(self):
        self.grant()
        first = self.decide(self.preview(self.observe()))
        self.point(self.next)
        change = self.observe(self.next)
        preview = self.preview(change)
        self.assertEqual(
            preview["prior"]["revision"], first["preview"]["observation"]["remote"]
        )
        self.assertEqual(preview["prior"]["sequence"], first["sequence"])
        self.assertEqual(preview["last_decision"], first["sequence"])
        self.assertEqual(preview["delta"]["paths"], [])
        refused = self.decide(preview, "decline")
        self.assertEqual(refused["decision"], "decline")
        self.assertEqual(
            self.state(), {"admitted": first, "decisions": [refused, first]}
        )
        with self.assertRaises(ConcurrentUpdateError):
            self.decide(preview)
        revised = self.preview(change)
        self.assertEqual(revised["last_decision"], refused["sequence"])
        self.assertEqual(revised["prior"], preview["prior"])
        accepted = self.decide(revised)
        self.assertEqual(
            self.state(),
            {"admitted": accepted, "decisions": [accepted, refused, first]},
        )
        with self.assertRaises(ConcurrentUpdateError):
            self.decide(revised)

    def test_stale_choice_cannot_admit_a_new_tip_or_an_old_one(self):
        self.grant()
        initial = self.decide(self.preview(self.observe()))
        self.point(self.next)
        second = self.observe()
        preview = self.preview(second)
        self.point(self.fork)
        with self.assertRaises(ConflictError):
            self.decide(preview)
        third = self.observe()
        self.point(self.next)
        with self.assertRaises(ConcurrentUpdateError):
            self.decide(preview)
        self.assertEqual(self.state(), {"admitted": initial, "decisions": [initial]})
        self.assertEqual(self.db.list_project_observations("sample")[0], third)

    def test_unavailable_observation_and_missing_source_do_not_fall_back(self):
        self.grant()
        preview = self.preview(self.observe())
        self.git("update-ref", "-d", "refs/heads/main")
        with self.assertRaises(ConflictError):
            self.decide(preview)
        missing = self.observe()
        self.point(self.base)
        with self.assertRaises(ConflictError):
            self.preview(missing)
        with self.assertRaises(ConcurrentUpdateError):
            self.decide(preview)
        partial = self.observe("1" * 40)
        self.assertIsNotNone(partial["remote"])
        with self.assertRaises(ConflictError):
            self.preview(partial)
        self.assertIsNone(self.state()["admitted"])

    def test_grants_are_project_and_actor_specific_versioned_and_revocable(self):
        observed = self.observe()
        initial = self.db.baseline_authority("sample", "operator")
        self.assertEqual(
            initial,
            {
                "project_id": self.project["id"],
                "user_id": self.user,
                "enabled": False,
                "version": 0,
            },
        )
        with self.assertRaises(ConflictError):
            self.preview(observed)
        grant = self.grant()
        self.assertEqual(grant, self.db.baseline_authority("sample", "operator"))
        self.assertEqual(grant["version"], 1)
        self.assertIs(grant["enabled"], True)
        self.assertEqual(
            set(grant), set(initial) | {"changed_by", "changed_at", "sequence"}
        )
        self.assertEqual(grant["changed_by"], self.user)
        self.assertEqual(grant["user_id"], self.user)
        with self.assertRaises(ConcurrentUpdateError):
            self.grant(enabled=False)
        self.db.create_user("another", "Other")
        self.register("other", "2")
        other = self.observe(project="other")
        with self.assertRaises(ConflictError):
            self.service.preview_baseline(
                "other",
                source=self.source,
                observation=other["sequence"],
                recorded_by="operator",
            )
        with self.assertRaises(ConflictError):
            self.preview(other)
        with self.assertRaises(ConflictError):
            self.preview(observed, actor="another")
        preview = self.preview(observed)
        self.grant(user="another")
        with self.assertRaises(ConcurrentUpdateError):
            self.decide(preview, recorded_by="another")
        self.grant(enabled=False, version=1)
        with self.assertRaises(ConflictError):
            self.decide(preview)
        self.grant(version=2)
        with self.assertRaises(ConcurrentUpdateError):
            self.decide(preview)
        self.assertEqual(self.state()["decisions"], [])

    def test_incomplete_decision_or_bad_page_cannot_become_a_preview(self):
        self.grant()
        observed = self.observe()
        args = dict(observer=GitBaselineObserver(self.source), recorded_by="operator")
        for options in (
            {"page": "bad"},
            {"decision": "admit"},
            {"preview_sha256": "a" * 64},
        ):
            with self.subTest(options=options), self.assertRaises(ValidationError):
                self.db.review_project_baseline(
                    "sample", **args, observation=observed["sequence"], **options
                )
        # A well-formed sequence beyond the latest observation is stale.
        with self.assertRaises(ConcurrentUpdateError):
            self.db.review_project_baseline("sample", **args, observation=2**63 - 1)

    def test_bad_input_digest_context_and_source(self):
        self.grant()
        observation = self.observe()
        preview = self.preview(observation)
        with self.assertRaises(ConcurrentUpdateError):
            self.decide(preview, preview_sha256="f" * 64)
        with self.assertRaises(ConflictError):
            self.decide(preview, source=self.root / "another.git")
        for overrides in (
            {"decision": "accept"},
            {"observation": True},
            {"observation": 0},
            {"observation": 2**63},
            {"preview_sha256": "short"},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValidationError):
                self.decide(preview, **overrides)
        self.db.add_project_context(
            "sample", ProjectContext(purpose="Changed"), self.user
        )
        with self.assertRaises(ConcurrentUpdateError):
            self.decide(preview)
        self.assertEqual(self.state()["decisions"], [])

    def test_publication_rechecks_latest_observation_after_git_io(self):
        from magic_glass_box.storage import baseline_admission

        self.grant()
        preview = self.preview(self.observe())
        original = baseline_admission.describe_baseline

        def advance(*args, **kwargs):
            delta = original(*args, **kwargs)
            self.point(self.next)
            self.observe()
            return delta

        with (
            patch.object(baseline_admission, "describe_baseline", advance),
            self.assertRaises(ConcurrentUpdateError),
        ):
            self.decide(preview)
        self.assertEqual(self.state()["decisions"], [])

    def test_migration_preserves_observations_without_grant_or_admission(self):
        observed = self.observe()
        with closing(self.db.connect()) as connection:
            drop_krab_recovery(connection)
            connection.executescript("""
                DROP TRIGGER IF EXISTS project_first_generation;
                DROP VIEW IF EXISTS frozen_projects;
                DROP TABLE IF EXISTS project_recovery_confirmations;
                DROP TABLE IF EXISTS project_recovery_events;
                DROP TABLE IF EXISTS recovery_authority_versions;
                DROP TABLE IF EXISTS project_generations;
                DROP TABLE IF EXISTS baseline_decisions;
                DROP TABLE IF EXISTS baseline_authority_versions;
                PRAGMA user_version = 60;
            """)
        self.assertEqual(self.db.initialize()["schema_version"], 67)
        self.assertEqual(self.db.list_project_observations("sample"), [observed])
        self.assertEqual(self.state(), {"admitted": None, "decisions": []})
        self.assertFalse(self.db.baseline_authority("sample", "operator")["enabled"])
        self.grant()
        self.decide(self.preview(observed))
        self.db.initialize()
        with closing(self.db.connect()) as connection:
            for sql in (
                "DELETE FROM baseline_decisions",
                "DELETE FROM baseline_authority_versions",
                "UPDATE baseline_decisions SET project_id='x'",
                "UPDATE baseline_authority_versions SET project_id='x'",
            ):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
                    connection.execute(sql)
            self.assertEqual(
                connection.execute("PRAGMA foreign_key_check").fetchall(), []
            )
        counts = self.db.status()["counts"]
        self.assertEqual(counts["baseline_decisions"], 1)
        self.assertEqual(counts["baseline_authority_versions"], 1)

    def test_operator_cli_previews_decides_and_recovers(self):
        self.assertEqual(self.command("baseline"), {"admitted": None, "decisions": []})
        actor = ("--user", "operator")
        self.assertEqual(self.command("baseline-authority", *actor)["version"], 0)
        grant = self.command(
            "baseline-authority",
            *actor,
            "--grant",
            "--changed-by",
            "operator",
            "--expected-version",
            "0",
        )
        self.assertEqual(self.command("baseline-authority", *actor), grant)
        observed = self.observe()
        args = (
            "--source",
            str(self.source),
            "--observation",
            str(observed["sequence"]),
            "--recorded-by",
            "operator",
        )
        preview = self.command("baseline-preview", *args)
        decision = self.command(
            "baseline-decide",
            *args,
            "--decision",
            "admit",
            "--preview-sha256",
            preview["preview_sha256"],
        )
        self.assertEqual(decision["preview"], preview)
        self.assertEqual(self.command("baseline")["admitted"], decision)
        revoke = self.command(
            "baseline-authority",
            *actor,
            "--revoke",
            "--changed-by",
            "operator",
            "--expected-version",
            "1",
        )
        self.assertFalse(revoke["enabled"])

    def test_preview_identifies_proposal_separately_from_pin_and_effects(self):
        self.grant()
        observed = self.observe(self.next)
        preview = self.preview(observed)
        self.assertEqual(preview["proposed"], observed["remote"])
        self.assertNotEqual(preview["proposed"], observed["baseline"])
        self.assertEqual(
            preview["effects"],
            {
                "admit": "select_proposed_baseline",
                "decline": "retain_current_baseline",
                "changes_running_workspaces": False,
                "authorizes_execution": False,
            },
        )

    def test_missing_decision_is_never_silently_treated_as_preview(self):
        self.grant()
        preview = self.preview(self.observe())
        with self.assertRaises(ValidationError):
            self.decide(preview, None, preview_sha256=None)

    def test_concurrent_decision_or_revoke_wins_during_git_read(self):
        from magic_glass_box.storage import baseline_admission

        self.grant()
        observed = self.observe()
        original = baseline_admission.describe_baseline
        preview = self.preview(observed)

        def compete(*args, **kwargs):
            with patch.object(baseline_admission, "describe_baseline", original):
                self.decide(preview, "decline")
            return original(*args, **kwargs)

        with (
            patch.object(baseline_admission, "describe_baseline", compete),
            self.assertRaises(ConcurrentUpdateError),
        ):
            self.decide(preview)
        preview = self.preview(observed)

        def revoke(*args, **kwargs):
            self.grant(enabled=False, version=1)
            return original(*args, **kwargs)

        with (
            patch.object(baseline_admission, "describe_baseline", revoke),
            self.assertRaises(ConflictError),
        ):
            self.decide(preview)
        self.assertIsNone(self.state()["admitted"])
        self.assertEqual(
            [d["decision"] for d in self.state()["decisions"]], ["decline"]
        )

    def test_inactive_user_project_or_bad_grant_never_read_git(self):
        from magic_glass_box.storage import baseline_admission

        observed = self.observe()
        first = self.grant()
        self.assertEqual(self.grant(version=1), first)
        for args in ({"version": -1}, {"version": True}, {"enabled": 1}):
            with self.assertRaises(ValidationError):
                self.grant(**args)
        with (
            patch.object(baseline_admission, "describe_baseline") as read,
            closing(self.db.connect()) as db,
        ):
            db.execute("UPDATE users SET active=0 WHERE id=?", (self.user,))
            with self.assertRaises(ConflictError):
                self.preview(observed)
            with self.assertRaises(ConflictError):
                self.grant(version=1)
            db.execute("UPDATE users SET active=1 WHERE id=?", (self.user,))
            db.execute("UPDATE projects SET active=0")
            with self.assertRaises(ConflictError):
                self.preview(observed)
            read.assert_not_called()

    def test_cli_denies_incomplete_authority_changes(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout

        from magic_glass_box import cli

        for suffix in (
            ["--grant"],
            ["--generation", "1"],
            [
                "--grant",
                "--expected-version",
                "0",
                "--changed-by",
                "operator",
                "--generation",
                "0",
            ],
            ["--changed-by", "operator"],
            ["--revoke", "--expected-version", "0"],
        ):
            with (
                self.subTest(args=suffix),
                redirect_stderr(io.StringIO()),
                redirect_stdout(io.StringIO()),
            ):
                code = cli.main(
                    [
                        "--db",
                        str(self.db.path),
                        "project",
                        "baseline-authority",
                        "sample",
                        "--user",
                        "operator",
                        *suffix,
                    ]
                )
                self.assertNotEqual(code, 0)
        self.assertEqual(self.db.baseline_authority("sample", "operator")["version"], 0)

    def test_admitted_pair_always_anchors_the_delta_not_the_operator_pin(self):
        self.grant()
        a = self.observe()
        self.decide(self.preview(a))
        self.register("second", "2")
        self.assertEqual(
            self.db.project_baseline("second"), {"admitted": None, "decisions": []}
        )
        blob = self.git("hash-object", "-w", "--stdin", data=b"new")
        self.tree = self.git("mktree", data=f"100644 blob {blob}\tnew.py\n".encode())
        b = self.commit("B", self.base)
        self.point(b)
        observed = self.observe(b)
        self.assertEqual(observed["classification"], "in_sync")
        preview = self.preview(observed)
        self.assertEqual(
            preview["prior"],
            {
                "revision": a["remote"],
                "sequence": 1,
                "context_version_id": a["context_version_id"],
                "source_id": a["source_id"],
                "ref": a["ref"],
            },
        )
        self.assertEqual(
            preview["delta"]["paths"],
            [
                {
                    "path": "new.py",
                    "status": "A",
                    "before": None,
                    "after": {"mode": "100644", "oid": blob},
                }
            ],
        )
        self.assertEqual(
            self.decide(preview)["preview"]["proposed"], {"head": b, "tree": self.tree}
        )

    def test_write_lock_covers_final_checks_and_decision(self):
        self.grant()
        preview = self.preview(self.observe())
        attempts = []
        connect = self.db.connect
        with closing(connect()) as rival:
            rival.execute("PRAGMA busy_timeout = 0")

            def try_write(sql):
                if sql.startswith("INSERT INTO baseline_decisions") and not attempts:
                    try:
                        rival.execute("BEGIN IMMEDIATE")
                    except sqlite3.OperationalError as error:
                        attempts.append(error.sqlite_errorcode)
                    else:
                        rival.rollback()
                        attempts.append(sqlite3.SQLITE_OK)

            def instrument():
                connection = connect()
                connection.set_trace_callback(try_write)
                return connection

            with patch.object(self.db, "connect", instrument):
                self.decide(preview)
        self.assertEqual(attempts, [sqlite3.SQLITE_BUSY])

    def test_recent_history_keeps_the_admission_outside_the_window(self):
        from magic_glass_box.storage import baseline_admission

        self.grant()
        observed = self.observe()
        with patch.object(baseline_admission, "describe_baseline", return_value={}):
            admitted = self.decide(self.preview(observed))
            declined = [
                self.decide(self.preview(observed), "decline") for _ in range(21)
            ]
        state = self.state()
        self.assertEqual(state["admitted"], admitted)
        self.assertEqual(state["decisions"], declined[::-1][:20])

    def test_grant_checks_operator_recipient_and_project_independently(self):
        owner = self.db.create_user("owner", "Maintainer")["id"]
        with closing(self.db.connect()) as connection:
            for turn_off, restore in (
                (
                    "UPDATE users SET active=0 WHERE handle='operator'",
                    "UPDATE users SET active=1",
                ),
                (
                    "UPDATE users SET active=0 WHERE handle='owner'",
                    "UPDATE users SET active=1",
                ),
                ("UPDATE projects SET active=0", "UPDATE projects SET active=1"),
            ):
                with self.subTest(turn_off=turn_off):
                    connection.execute(turn_off)
                    with self.assertRaises(ConflictError):
                        self.grant(user="owner")
                    connection.execute(restore)
                    self.assertEqual(
                        self.db.baseline_authority("sample", "owner")["version"], 0
                    )
            first = self.grant(user="owner")
            self.assertEqual(first["changed_by"], self.user)
            self.assertEqual(first["user_id"], owner)
            connection.execute("UPDATE users SET active=0 WHERE handle='operator'")
            with self.assertRaises(ConflictError):
                self.grant(user="owner", version=1, enabled=False)
            connection.execute("UPDATE users SET active=1 WHERE handle='operator'")
            connection.execute("UPDATE users SET active=0 WHERE handle='owner'")
            self.assertFalse(
                self.grant(user="owner", version=1, enabled=False)["enabled"]
            )

    def test_regrant_records_exact_version_after_restart(self):
        self.grant()
        self.grant(version=1, enabled=False)
        latest = self.grant(version=2)
        self.assertEqual(latest["version"], 3)
        self.decide(self.preview(self.observe()))
        row = Database(self.db.path).project_baseline("sample")["admitted"]
        self.assertEqual(row["authority_version"], 3)
        self.assertEqual(row["preview"]["authority"], latest)

    def test_identical_bare_copy_cannot_supply_another_sources_evidence(self):
        import shutil

        self.grant()
        observed = self.observe()
        preview = self.preview(observed)
        other = self.root / "mirror.git"
        shutil.copytree(self.source, other)
        with self.assertRaises(ConcurrentUpdateError):
            self.decide(preview, source=other)
        self.assertEqual(self.state()["decisions"], [])
        self.assertEqual(self.decide(preview)["preview"], preview)
