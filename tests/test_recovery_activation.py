"""Archive and replace only the reviewed generation, once."""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr
from io import StringIO
from threading import Barrier
from unittest.mock import Mock, patch

from magic_glass_box.cli import _dispatch, build_parser, main
from magic_glass_box.db import ConcurrentUpdateError, ConflictError, Database
from magic_glass_box.domain import ValidationError, canonical_json
from magic_glass_box.service import ControlPlane
from magic_glass_box.storage import project_recovery
from magic_glass_box.storage.baseline_dispatch import admitted_pin
from tests import test_krab_reconciliation as krab
from tests import test_recovery_freeze as freeze
from tests import test_recovery_review as review
from tests.schema_helpers import drop_baseline_dispatch, drop_krab_recovery
from tests.test_interaction_transport import FakeInteractionClient
from tests.test_krab_reconciliation import InventoryRecoveryFixture, claim
from tests.test_project_recovery import RecoveryFixture


class ActivationTests(InventoryRecoveryFixture):
    def prepare(self, *, inventory=True, **selections):
        if inventory:
            self.capture()
        self.freeze(self.preview(work_page="first"))
        self.options = self.args | dict(expected_version=1, **selections)
        self.confirm()

    def confirm(self):
        self.plan = self.service.plan_project_recovery("sample", **self.options)
        self.confirmation = self.service.confirm_project_recovery(
            "sample",
            **self.options,
            plan_sha256=self.plan["plan_sha256"],
            justification="Use the verified replacement",
        )
        self.request = dict(
            generation=1,
            expected_version=1,
            source=self.source,
            confirmation=self.confirmation["sequence"],
            plan_sha256=self.confirmation["plan_sha256"],
            recorded_by="operator",
            authority_version=1,
        )

    def activate(self, **changes):
        return self.service.activate_project_recovery(
            "sample", **(self.request | changes)
        )

    def assert_original(self, *, frozen=True):
        self.assertEqual(self.db.get_project("sample")["generation"], 1)
        self.assertEqual(self.db.project_baseline("sample")["admitted"], self.admitted)
        self.assertEqual(
            self.db.recovery_status("sample", generation=1, recorded_by="operator")[
                "frozen"
            ],
            frozen,
        )
        with self.db._read_snapshot() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM project_recovery_activations"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                db.execute("SELECT count(*) FROM project_generations").fetchone()[0], 1
            )

    def test_recover_with_the_same_public_identity_and_no_operational_authority(self):
        old = self.db.get_project("sample")
        self.prepare()
        result = self.activate()
        new = self.db.get_project("sample")
        self.assertEqual(
            (new["id"], new["generation"], new["active"]), (old["id"], 2, 1)
        )
        self.assertNotEqual(new["scope_id"], old["scope_id"])
        self.assertTrue(new["scope_id"].startswith("boxp_"))
        self.assertTrue(new["context_version_id"].startswith("ctx_"))
        self.assertEqual(new["context"], old["context"])
        self.assertNotEqual(new["context_version_id"], old["context_version_id"])
        self.assertEqual(new["krab_project_id"], old["krab_project_id"])
        self.assertEqual(result["project_id"], old["id"])
        self.assertEqual(result["original_scope_id"], old["scope_id"])
        self.assertEqual(result["successor_scope_id"], new["scope_id"])
        self.assertEqual(result["successor_generation"], 2)
        self.assertEqual(result["recorded_by"], self.user)
        self.assertEqual(result["plan_sha256"], self.request["plan_sha256"])
        self.assertEqual(result["baseline"], self.current["remote"])
        self.assertEqual(result["proposals"], [])
        self.assertEqual(result["knowledge"], [])
        self.assertFalse(self.db.baseline_authority("sample", "operator")["enabled"])
        self.assertFalse(self.db.recovery_authority("sample", "operator")["enabled"])
        self.assertEqual(
            self.db.baseline_anchor(new["scope_id"]), self.current["remote"]
        )
        self.assertEqual(self.db.baseline_anchor(old["scope_id"]), self.first["remote"])
        state = self.db.project_baseline("sample")
        self.assertEqual(state["decisions"], [])
        admitted = state["admitted"]
        self.assertEqual(admitted["decision"], "recover")
        self.assertIsNone(admitted["sequence"])
        self.assertEqual(admitted["activation"], result)
        self.assertEqual(admitted["project_id"], new["scope_id"])
        self.assertEqual(admitted["preview"]["proposed"], self.current["remote"])
        # A new generation starts at its activation receipt. Neither an ordinary
        # decision nor the predecessor's sequence belongs to this planning pin.
        with closing(self.db.connect()) as db:
            self.assertEqual(
                admitted_pin(db, new["scope_id"]),
                self.current["remote"] | {"sequence": None, "change_sequence": None},
            )
        self.assertEqual(
            admitted["preview"]["observation"]["project_id"], old["scope_id"]
        )
        baseline = build_parser().parse_args(["project", "baseline", "sample"])
        self.assertEqual(_dispatch(baseline, self.service), state)
        with self.db._read_snapshot() as db:
            self.assertEqual(
                db.execute("SELECT project_id FROM frozen_projects").fetchone()[0],
                old["scope_id"],
            )
            self.assertEqual(
                db.execute("SELECT count(*) FROM current_projects").fetchone()[0], 1
            )
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            for sql in (
                "DELETE FROM project_recovery_activations",
                "UPDATE project_recovery_activations SET activated_at='later'",
            ):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
                    db.execute(sql)
        self.db.set_baseline_authority(
            "sample",
            user_handle="operator",
            enabled=True,
            changed_by="operator",
            expected_version=0,
            generation=2,
        )
        self.point(self.commit("newer", self.new))
        observation = self.observe(self.new)
        args = dict(
            source=self.source,
            observation=observation["sequence"],
            recorded_by="operator",
        )
        view = self.service.preview_baseline("sample", **args)
        self.assertEqual(view["prior"]["revision"], self.current["remote"])
        self.assertEqual(view["prior"]["context_version_id"], new["context_version_id"])
        self.service.decide_baseline(
            "sample", **args, decision="admit", preview_sha256=view["preview_sha256"]
        )
        self.assertEqual(
            self.db.baseline_anchor(new["scope_id"]), observation["remote"]
        )

    def test_only_selected_items_become_linked_unplanned_work(self):
        original = review.ReviewTests.item(self, 1)
        other = review.ReviewTests.item(self, 2)
        thread = original["work_thread"]["thread_id"]
        self.prepare(propose_threads=[thread])
        result = self.activate()
        (link,) = result["proposals"]
        self.assertEqual(link["thread_id"], thread)
        self.assertEqual(link["work_item_id"], original["id"])
        self.assertEqual(link["work_item_version_id"], original["work_item_version_id"])
        self.assertTrue(link["new_work_item_id"].startswith("wki_"))
        self.assertTrue(link["new_work_item_version_id"].startswith("wiv_"))
        self.assertTrue(link["new_thread_id"].startswith("wth_"))
        fresh = self.db.get_work_item(link["new_work_item_id"])
        self.assertEqual(fresh["work_thread"]["thread_id"], link["new_thread_id"])
        self.assertEqual(
            fresh["work_item_version_id"], link["new_work_item_version_id"]
        )
        self.assertEqual(fresh["content"], original["content"])
        self.assertEqual(fresh["external_id"], original["external_id"])
        self.assertNotEqual(fresh["id"], original["id"])
        self.assertNotEqual(fresh["work_thread"]["thread_id"], thread)
        self.assertEqual(fresh["work_thread"]["log_sequence"], 0)
        self.assertEqual(
            self.db.get_work_item(other["id"])["content"], other["content"]
        )
        with self.db._read_snapshot() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM work_items WHERE project_id=?",
                    (result["successor_scope_id"],),
                ).fetchone()[0],
                1,
            )
            self.assertEqual(db.execute("SELECT count(*) FROM runs").fetchone()[0], 0)
            self.assertEqual(
                db.execute("SELECT count(*) FROM work_planning_selections").fetchone()[
                    0
                ],
                0,
            )

    def test_missing_inventory_never_means_empty_even_after_an_offline_confirmation(
        self,
    ):
        self.prepare(inventory=False)
        with self.assertRaisesRegex(ConflictError, "Krab inventory"):
            self.activate()
        self.capture()
        with self.assertRaises(ConflictError):
            self.activate()
        self.assert_original()
        self.confirm()
        self.assertEqual(self.activate()["successor_generation"], 2)

    def test_changed_claim_assignment_or_new_observation_requires_new_review(self):
        self.prepare()
        for kind in ("issue", "pull_request"):
            with self.subTest(kind=kind):
                self.route.claims = [claim(project_key="sample", kind=kind)]
                with self.assertRaisesRegex(
                    ConcurrentUpdateError, "Krab inventory changed"
                ):
                    self.activate()
        self.route.claims = []
        self.capture()
        with self.assertRaises(ConcurrentUpdateError):
            self.activate()
        self.assert_original()

    def test_moved_tip_restored_history_or_new_work_invalidates_confirmation(self):
        self.prepare()
        self.point(self.fork)
        with self.assertRaisesRegex(ConflictError, "branch changed"):
            self.activate()
        self.point(self.new)
        self.saved.rename(self.original)
        with self.assertRaises(ConflictError):
            self.activate()
        self.original.rename(self.saved)
        review.ReviewTests.item(self, 3)
        with self.assertRaises(ConcurrentUpdateError):
            self.activate()
        self.assert_original()

    def test_withdrawn_and_reissued_grant_cannot_reuse_the_decision(self):
        self.prepare()
        self.grant(enabled=False, version=1)
        with self.assertRaises(ConflictError):
            self.activate()
        self.grant(version=2)
        for v in (1, 3):
            with self.assertRaises(ConflictError):
                self.activate(authority_version=v)
        self.assert_original()

    def test_old_confirmation_and_abandoned_freeze_never_activate(self):
        self.prepare()
        old = self.request.copy()
        self.confirm()
        for bad in (
            old,
            dict(confirmation=1),
            dict(plan_sha256=old["plan_sha256"]),
            dict(expected_version=2),
            dict(generation=2),
        ):
            with self.subTest(bad=bad), self.assertRaises(ConflictError):
                self.activate(**bad)
        self.db.abandon_project_recovery(
            "sample",
            generation=1,
            recorded_by="operator",
            expected_version=1,
            reason="Reopen",
        )
        with self.assertRaises(ConflictError):
            self.activate()
        self.assert_original(frozen=False)

    def test_deactivating_the_operator_blocks_even_an_exact_receipt_retry(self):
        self.prepare()
        receipt = self.activate()
        self.assertEqual(self.activate(), receipt)
        with closing(self.db.connect()) as db:
            db.execute("UPDATE users SET active=0 WHERE id=?", (self.user,))
            db.commit()
        before = review.dump(self.db)
        with self.assertRaisesRegex(ConflictError, "inactive"):
            self.activate()
        self.assertEqual(review.dump(self.db), before)

    def test_retry_after_restart_uses_exact_receipt_without_reading_remote_state(self):
        self.prepare()
        receipt = self.activate()
        before = review.dump(self.db)
        self.source.rename(self.root / "unavailable")
        self.db = Database(self.db.path)
        self.db.initialize()
        self.service = ControlPlane(
            self.db, client_factory=Mock(side_effect=AssertionError("network"))
        )
        self.assertEqual(self.activate(), receipt)
        for bad in (
            dict(source=self.root / "unavailable"),
            dict(authority_version=2),
            dict(authority_version=2**63 - 1),
            dict(expected_version=3),
            dict(confirmation=2),
            dict(plan_sha256="b" * 64),
        ):
            with self.subTest(bad=bad), self.assertRaises(ConflictError):
                self.activate(**bad)
        self.assertEqual(review.dump(self.db), before)

    def test_submission_requires_exact_positive_versions_and_digest(self):
        self.prepare()
        for field in (
            "generation",
            "confirmation",
            "expected_version",
            "authority_version",
        ):
            for value in (True, None, "1", 0, -1, 2**63):
                with (
                    self.subTest(field=field, value=value),
                    self.assertRaises(ValidationError),
                ):
                    self.activate(**{field: value})
        for bad in (None, True, 1, "a" * 63, "Z" * 64, "c" * 64 + "\n"):
            with self.assertRaises(ValidationError):
                self.activate(plan_sha256=bad)
        self.assert_original()

    def test_racing_operators_do_not_create_two_successors_or_share_a_receipt(self):
        self.db.create_user("second", "Second")
        self.grant(user="second")
        self.prepare()
        barrier = Barrier(2)
        original = self.service._krab_inventory

        def read(*args):
            result = original(*args)
            barrier.wait(timeout=20)
            return result

        def act(handle):
            try:
                return self.activate(recorded_by=handle)
            except ConflictError:
                return None

        with (
            patch.object(self.service, "_krab_inventory", read),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            results = list(pool.map(act, ["operator", "second"]))
        winners = [r for r in results if r is not None]
        self.assertEqual(len(winners), 1, "only one operator can own the receipt")
        winner = winners[0]
        self.assertEqual(winner["successor_generation"], 2)
        for actor, r in zip(["operator", "second"], results, strict=True):
            if r:
                self.assertEqual(self.activate(recorded_by=actor), r)
            else:
                with self.assertRaises(ConflictError):
                    self.activate(recorded_by=actor)
        with self.db._read_snapshot() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM projects").fetchone()[0], 2
            )
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM project_recovery_activations"
                ).fetchone()[0],
                1,
            )

    def test_confirmation_from_before_krab_inventory_needs_a_new_review(self):
        # Before v66, offline previews omitted the field entirely. Recreate
        # that shape at serialization time, including the signed-off digest.
        def legacy_preview(value):
            if isinstance(value, dict) and "krab_inventory" in value:
                value = value.copy()
                self.assertIsNone(value.pop("krab_inventory"))
            return canonical_json(value)

        with patch.object(project_recovery, "canonical_json", legacy_preview):
            self.prepare(inventory=False)
        with closing(self.db.connect()) as db:
            preview = db.execute(
                "SELECT preview_json FROM project_recovery_confirmations"
            ).fetchone()[0]
            self.assertNotIn("krab_inventory", json.loads(preview))
            drop_krab_recovery(db)
            db.execute("PRAGMA user_version=65")

        self.db.initialize()
        before = review.dump(self.db)
        with redirect_stderr(StringIO()) as errors:
            rc = main(
                [
                    "--db",
                    str(self.db.path),
                    "project",
                    "recovery-activate",
                    "sample",
                    "--recorded-by",
                    "operator",
                    "--generation",
                    "1",
                    "--authority-version",
                    "1",
                    "--expected-version",
                    "1",
                    "--confirmation",
                    "1",
                    "--plan-sha256",
                    self.request["plan_sha256"],
                    "--source",
                    str(self.source),
                ]
            )
        self.assertEqual(rc, 2)
        self.assertEqual(
            json.loads(errors.getvalue())["error"],
            {
                "type": "ConflictError",
                "message": (
                    "record a Krab inventory and confirm a new plan before activation"
                ),
            },
        )
        self.assertEqual(review.dump(self.db), before)
        self.assert_original()
        self.capture()
        with self.assertRaisesRegex(ConflictError, "Krab inventory"):
            self.activate()
        self.confirm()
        self.assertEqual(self.activate()["confirmation_sequence"], 2)

    def test_upgrade_preserves_confirmation_without_starting_a_generation(self):
        self.prepare()
        with closing(self.db.connect()) as db, db:
            drop_baseline_dispatch(db)
            db.execute("DROP TABLE IF EXISTS project_recovery_activations")
            db.execute("PRAGMA user_version=66")
        rebuilt = Database(self.db.path)
        self.assertEqual(rebuilt.initialize()["schema_version"], 69)
        self.assert_original()
        self.assertEqual(self.activate()["successor_generation"], 2)

    def test_cli_activates_exact_plan_and_can_read_frozen_evidence_with_fresh_authority(
        self,
    ):
        self.prepare()
        self.db.abandon_project_recovery(
            "sample",
            generation=1,
            recorded_by="operator",
            expected_version=1,
            reason="Reconsider the replacement",
        )
        self.freeze(self.preview(work_page="first"))
        with self.assertRaisesRegex(ConcurrentUpdateError, "latest confirmation"):
            self.activate()
        self.assert_original()

        # Distinct pins make swapped options visible in a real CLI round trip.
        for version in range(1, 5):
            self.grant(enabled=version % 2 == 0, version=version)
        self.options["expected_version"] = 3
        self.confirm()
        self.confirm()
        self.request.update(expected_version=3, authority_version=5)
        parser = build_parser()
        activate = parser.parse_args(
            [
                "project",
                "recovery-activate",
                "sample",
                "--recorded-by",
                "operator",
                "--generation",
                "1",
                "--authority-version",
                "5",
                "--expected-version",
                "3",
                "--confirmation",
                "2",
                "--plan-sha256",
                self.request["plan_sha256"],
                "--source",
                str(self.source),
            ]
        )
        receipt = _dispatch(activate, self.service)
        self.assertEqual(receipt, self.activate())
        self.assertEqual(receipt["generation"], 1)
        self.assertEqual(receipt["authority_version"], 5)
        self.assertEqual(receipt["freeze_version"], 3)
        self.assertEqual(receipt["confirmation_sequence"], 2)

        def archive(page):
            args = parser.parse_args(
                [
                    "project",
                    "recovery-archive",
                    "sample",
                    "--generation",
                    "1",
                    "--recorded-by",
                    "operator",
                    "--page",
                    str(page),
                ]
            )
            return _dispatch(args, self.service)

        with self.assertRaisesRegex(ConflictError, "recovery authority"):
            archive(1)
        self.grant(generation=2)
        info = archive(1)
        self.assertEqual(info["activation"], receipt)
        self.assertEqual(info["confirmation"], self.confirmation)
        self.assertEqual(info["records"], self.plan["review"]["records"])
        self.assertEqual(info["page"], {"number": 1, "count": 1})
        self.assertNotIn("evidence_json", json.dumps(info))
        for missing in (2, 2**63 - 1):
            with (
                self.subTest(page=missing),
                self.assertRaisesRegex(ConflictError, "no such archive page"),
            ):
                archive(missing)

    def test_current_actor_must_have_its_own_unchanged_grant(self):
        self.db.create_user("second", "Second")
        self.prepare()
        with self.assertRaisesRegex(ConflictError, "recovery authority"):
            self.activate(recorded_by="second")
        self.grant(user="second")
        self.grant(user="second", enabled=False, version=1)
        self.grant(user="second", version=2)
        with self.assertRaisesRegex(ConcurrentUpdateError, "activation grant"):
            self.activate(recorded_by="second")
        self.grant(enabled=False, version=1)
        with self.assertRaisesRegex(ConflictError, "recovery authority"):
            self.activate(recorded_by="second", authority_version=3)
        self.grant(version=2)
        with self.assertRaises(ConcurrentUpdateError):
            self.activate(recorded_by="second", authority_version=3)
        self.confirm()
        receipt = self.activate(recorded_by="second", authority_version=3)
        self.assertEqual(receipt["recorded_by"], self.db.get_user("second")["id"])
        self.assertEqual(receipt["authority_version"], 3)

    def test_tip_moving_during_the_krab_read_cannot_activate(self):
        self.prepare()
        original = self.service._krab_inventory

        def read(*args):
            value = original(*args)
            self.point(self.fork)
            return value

        with (
            patch.object(self.service, "_krab_inventory", read),
            self.assertRaisesRegex(ConflictError, "branch changed"),
        ):
            self.activate()
        self.assert_original()

    def test_no_writer_can_enter_between_final_review_and_archive(self):
        self.prepare()
        read = project_recovery.work_records
        reads = 0
        attempts = []

        def contend(statement):
            # SQLite invokes this before each statement. A COMMIT followed by
            # a second BEGIN would let the other connection acquire the writer.
            try:
                other.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                attempts.append((statement.split()[0], exc.sqlite_errorcode))
            else:
                other.rollback()
                attempts.append((statement.split()[0], None))

        def observe(db, scope):
            nonlocal reads
            records = read(db, scope)
            reads += 1
            if reads == 2:  # First read is preflight, second is the final check.
                db.set_trace_callback(contend)
            return records

        with closing(self.db.connect()) as other:
            other.execute("PRAGMA busy_timeout=0")
            with patch.object(project_recovery, "work_records", observe):
                receipt = self.activate()
            self.assertEqual(receipt["successor_generation"], 2)
            self.assertIn(("INSERT", sqlite3.SQLITE_BUSY), attempts)
            self.assertEqual({result for _, result in attempts}, {sqlite3.SQLITE_BUSY})
            other.execute("BEGIN IMMEDIATE")
            other.rollback()

    def test_last_local_check_rejects_new_evidence_that_arrives_during_remote_io(self):
        self.prepare()
        original = self.service._krab_inventory

        def read(*args):
            result = original(*args)
            review.ReviewTests.item(self, 9)
            return result

        with (
            patch.object(self.service, "_krab_inventory", read),
            self.assertRaisesRegex(ConcurrentUpdateError, "preview inputs changed"),
        ):
            self.activate()
        self.assert_original()

    def test_a_later_confirmation_during_activation_wins_without_changing_work(self):
        self.prepare()
        original = self.service._krab_inventory

        def read(*args):
            result = original(*args)
            with patch.object(self.service, "_krab_inventory", original):
                self.confirm()
            return result

        with (
            patch.object(self.service, "_krab_inventory", read),
            self.assertRaisesRegex(ConcurrentUpdateError, "latest confirmation"),
        ):
            self.activate()
        self.assert_original()
        self.assertEqual(self.activate()["confirmation_sequence"], 2)

    def test_activating_grant_reissued_during_inventory_requires_a_fresh_request(self):
        self.prepare()
        self.db.create_user("second", "Second")
        self.grant(user="second")
        original = self.service._krab_inventory

        def revoke(*args):
            result = original(*args)
            self.grant(user="second", version=1, enabled=False)
            self.grant(user="second", version=2)
            return result

        with (
            patch.object(self.service, "_krab_inventory", revoke),
            self.assertRaisesRegex(ConcurrentUpdateError, "activation grant changed"),
        ):
            self.activate(recorded_by="second")
        self.assert_original()

    def test_retry_while_loading_the_confirmation_does_not_reread_krab(self):
        self.prepare()
        evaluate = self.db._evaluate_project_recovery

        def finish_before_read(*args, **kwargs):
            with patch.object(self.db, "_evaluate_project_recovery", evaluate):
                committed = self.activate()
            reader = Mock(side_effect=AssertionError("second read"))
            self.assertEqual(
                evaluate(*args, **(kwargs | {"inventory_reader": reader})), committed
            )
            reader.assert_not_called()
            return committed

        with patch.object(self.db, "_evaluate_project_recovery", finish_before_read):
            receipt = self.activate()
        self.assertEqual(self.activate(), receipt)

    def test_same_request_racing_itself_returns_one_durable_receipt(self):
        self.prepare()
        barrier = Barrier(2)
        original = self.service._krab_inventory

        def read(*args):
            result = original(*args)
            barrier.wait(timeout=20)
            return result

        with (
            patch.object(self.service, "_krab_inventory", read),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            a, b = list(pool.map(lambda _: self.activate(), range(2)))
        self.assertEqual(a, b)
        self.assertEqual(a, self.activate())

    def test_inventory_reader_must_observe_same_actor_and_be_available(self):
        self.prepare()
        original = self.service._krab_inventory

        def read(*args):
            return "someone-else", original(*args)[1]

        with (
            patch.object(self.service, "_krab_inventory", read),
            self.assertRaisesRegex(ConcurrentUpdateError, "Krab inventory changed"),
        ):
            self.activate()
        with self.assertRaisesRegex(ConflictError, "authenticated recheck"):
            from magic_glass_box.baseline import GitBaselineObserver

            self.db.activate_project_recovery(
                "sample",
                observer=GitBaselineObserver(self.source),
                inventory_reader=None,
                **{k: v for k, v in self.request.items() if k != "source"},
            )
        self.assert_original()

    def test_confirmed_replacement_only_uses_the_reviewed_repository(self):
        self.prepare()
        with self.assertRaisesRegex(ConflictError, "confirmed replacement source"):
            self.activate(source=self.root / "other.git")
        self.observe(self.new)
        with self.assertRaisesRegex(ConcurrentUpdateError, "latest observation"):
            self.activate()
        self.assert_original()

    def test_recovery_can_repeat_without_overwriting_the_first_archive(self):
        self.prepare()
        first = self.activate()
        old = self.request.copy()
        self.grant(generation=2)
        newest = self.commit("independent again")
        self.point(newest)
        reading = self.observe(newest)
        (self.source / "objects" / self.new[:2] / self.new[2:]).rename(
            self.root / "lost"
        )
        self.service.observe_recovery_krab(
            "sample", generation=2, recorded_by="operator", krab_handle="agent_one"
        )
        self.args.update(generation=2, observation=reading["sequence"])
        view = self.preview(**self.args)
        self.assertEqual(view["prior"]["revision"], self.current["remote"])
        self.freeze(view)
        self.options.update(self.args)
        self.confirm()
        second = self.activate(generation=2)
        self.assertEqual(second["original_scope_id"], first["successor_scope_id"])
        self.assertEqual(self.db.get_project("sample")["generation"], 3)
        self.assertEqual(
            self.db.baseline_anchor(second["successor_scope_id"]), reading["remote"]
        )
        self.assertEqual(self.activate(**old), first)
        self.grant(generation=3)
        for n, receipt in enumerate((first, second), 1):
            archive = self.db.recovery_archive(
                "sample", generation=n, recorded_by="operator"
            )
            self.assertEqual(archive["activation"], receipt)
        with self.assertRaisesRegex(ConflictError, "no archived"):
            self.db.recovery_archive("sample", generation=3, recorded_by="operator")
        for page in (True, 0, 2**63):
            with self.assertRaises(ValidationError):
                self.db.recovery_archive(
                    "sample", generation=1, recorded_by="operator", page=page
                )

    def test_multi_page_activation_preserves_every_confirmed_page(self):
        items = [review.ReviewTests.item(self, i) for i in range(25)]
        self.capture()
        options = dict(
            self.args, reason="Mirror rebuilt", restoration_attempts="No evidence"
        )
        while True:
            preview = self.service.preview_project_recovery("sample", **options)
            page = preview["review"]
            if not page["page"]["next"]:
                break
            options["work_page"] = page["page"]["next"]
        self.service.freeze_project_recovery(
            "sample", **options, reconciliation_sha256=page["reconciliation_sha256"]
        )
        selections = [items[i]["work_thread"]["thread_id"] for i in (0, 24)]
        self.options = dict(self.args, expected_version=1, propose_threads=selections)
        pages = []
        while True:
            plan = self.service.plan_project_recovery("sample", **self.options)
            pages.append(plan["review"]["records"])
            if not plan["review"]["page"]["next"]:
                break
            self.options["work_page"] = plan["review"]["page"]["next"]
        self.assertGreater(len(pages), 1)
        self.confirm()
        receipt = self.activate()
        self.assertEqual(
            {p["thread_id"] for p in receipt["proposals"]}, set(selections)
        )
        self.grant(generation=2)
        for number, expected in enumerate(pages, 1):
            page = self.db.recovery_archive(
                "sample", generation=1, recorded_by="operator", page=number
            )
            self.assertEqual(page["records"], expected)
            self.assertEqual(page["page"], {"number": number, "count": len(pages)})
            self.assertNotIn("Do not echo this brief", json.dumps(page))

    def test_process_exit_on_either_side_of_commit_is_recoverable(self):
        import subprocess
        import sys

        item = review.ReviewTests.item(self, 1)
        self.prepare(propose_threads=[item["work_thread"]["thread_id"]])

        def project_state(database):
            # Credential verification refreshes two timestamps before the writer.
            with database._read_snapshot() as db:
                actors = [
                    tuple(r)
                    for r in db.execute(
                        "SELECT id,krab_instance_id,krab_user_id,handle,token_version,"
                        "credential_ref,created_at FROM krab_identities ORDER BY id"
                    )
                ]
            return actors, [
                sql
                for sql in review.dump(database)
                if not sql.startswith('INSERT INTO "krab_identities"')
            ]

        before = project_state(self.db)
        for stage, code in (("archive", 71), ("receipt", 72), ("committed", 73)):
            child = subprocess.run(  # noqa: S603 - local fixture, no shell
                [
                    sys.executable,
                    "-B",
                    "-c",
                    "from tests.test_recovery_activation import interrupt_activation\n"
                    "interrupt_activation()",
                    str(self.db.path),
                    stage,
                    json.dumps(self.request, default=str),
                ],
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(child.returncode, code, child.stderr)
            reopened = Database(self.db.path)
            reopened.initialize()
            if stage != "committed":
                self.assert_original()
                self.assertEqual(project_state(reopened), before)
        self.assertEqual(reopened.get_project("sample")["generation"], 2)
        committed = review.dump(reopened)
        receipt = self.activate()
        self.assertEqual(len(receipt["proposals"]), 1)
        self.assertEqual(review.dump(reopened), committed)


def interrupt_activation():
    """Exit an isolated process with a real writer, bypassing graceful close."""
    import os
    import sys
    from contextlib import contextmanager
    from pathlib import Path

    from tests.test_interaction_transport import FakeInteractionClient
    from tests.test_krab_reconciliation import Route

    path, stage, serialized = sys.argv[1:]
    request = json.loads(serialized)
    request["source"] = Path(request["source"])

    class Interrupted(Database):
        @contextmanager
        def _connection(self, connection=None):
            with super()._connection(connection) as db:
                inserted = False

                def trace(sql):
                    nonlocal inserted
                    if stage == "archive" and sql.startswith("INSERT INTO projects "):
                        os._exit(71)
                    if sql.startswith("INSERT INTO project_recovery_activations "):
                        inserted = True
                    if stage == "receipt" and inserted and sql == "COMMIT":
                        os._exit(72)

                db.set_trace_callback(trace)
                yield db
                if stage == "committed" and inserted and not db.in_transaction:
                    os._exit(73)

    db = Interrupted(Path(path))
    client = FakeInteractionClient()
    Route(client, "sample", db.get_project("sample")["krab_project_id"])
    control = ControlPlane(
        db, client_factory=lambda *args: client, credential_resolver=Mock()
    )
    control.activate_project_recovery("sample", **request)


class IntegratedActivationTests(RecoveryFixture):
    fixture = freeze.FreezeWorkTests.fixture
    freeze_request = freeze.FreezeWorkTests.freeze_request
    key = "box-project"

    def prepare(self, t, client=None):
        request = self.freeze_request(t, self.key)
        self.service.freeze_project_recovery(self.key, **request)
        if client is None:
            client = FakeInteractionClient()
            krab.Route(
                client, self.key, self.db.get_project(self.key)["krab_project_id"]
            )
        self.service.client_factory = lambda url, token: client
        self.service.credential_resolver = Mock()
        self.service.observe_recovery_krab(
            self.key, generation=1, recorded_by="operator", krab_handle="agent_one"
        )
        self.args = dict(
            source=self.source,
            generation=1,
            observation=request["observation"],
            recorded_by="operator",
            expected_version=1,
            work_page="first",
        )
        return self.service.plan_project_recovery(self.key, **self.args)

    def activate(self, **choices):
        self.args.update(choices)
        while True:
            plan = self.service.plan_project_recovery(self.key, **self.args)
            cursor = plan["review"]["page"]["next"]
            if not cursor:
                break
            self.args["work_page"] = cursor
        confirmation = self.service.confirm_project_recovery(
            self.key,
            **self.args,
            justification="Rebuild from reviewed history",
            plan_sha256=plan["plan_sha256"],
        )
        return self.service.activate_project_recovery(
            self.key,
            generation=1,
            recorded_by="operator",
            source=self.source,
            expected_version=1,
            authority_version=1,
            confirmation=confirmation["sequence"],
            plan_sha256=confirmation["plan_sha256"],
        )

    def test_prior_approval_replay_cannot_authorize_a_shared_claim(self):
        from magic_glass_box.krab import KrabIdentity

        case = self.fixture(krab.RouteTests)
        done, verdict = case.approved_chain(generation=1)
        t = case.t
        plan = self.prepare(t, t.client)
        self.assertEqual(plan["succession"]["counts"].get("settle", 0), 0)
        result = self.activate(
            propose_threads=[t.work_item["work_thread"]["thread_id"]]
        )
        t.work_item = self.db.get_work_item(result["proposals"][0]["new_work_item_id"])
        self.assertEqual(case.records("krab_operation"), [])
        t.client.identity = KrabIdentity(krab.HUMAN.user_id, krab.HUMAN.handle, 1)
        for generation in (1, 2):
            with self.subTest(generation=generation), self.assertRaises(ConflictError):
                case.control.review_krab_work_claim(
                    **(verdict | {"generation": generation})
                )
        t.client.review_work_claim.assert_called_once()
        self.assertEqual(case.records("krab_operation"), [])
        self.assertEqual(case.route.claims, [done])
        self.grant(project=self.key, generation=2)
        page = self.db.recovery_archive(self.key, generation=1, recorded_by="operator")
        self.assertEqual(
            {r["action"] for r in review.select(page["records"], "krab_operation")},
            {"submitted", "approved"},
        )
        self.assertNotIn("PRIVATE", json.dumps(page))

    def test_delayed_reply_remains_with_the_archived_question(self):
        from magic_glass_box.krab import KrabError

        case = self.fixture(krab.RouteTests)
        t = case.t

        def replace_project():
            case.route.events = [krab.event(t.client.request_item.event_seq)]
            self.prepare(t, t.client)
            receipt = self.activate(
                propose_threads=[t.work_item["work_thread"]["thread_id"]]
            )
            t.work_item = self.db.get_work_item(
                receipt["proposals"][0]["new_work_item_id"]
            )

        first, second, late = case.questions(
            private=True, replace_project=replace_project
        )
        with self.assertRaisesRegex(KrabError, "reply binding"):
            t.control.accept_interaction_response(
                second["id"], response_item_id=late.item_id, expected_version=1
            )
        t.control.accept_interaction_response(
            first["id"], response_item_id=late.item_id, expected_version=1
        )
        self.assertEqual(self.db.get_interaction(second["id"])["state"], "open")
        self.assertEqual(self.db.get_interaction(first["id"])["state"], "answered")
        self.assertEqual(self.db.get_run(first["run_id"])["state"], "waiting_for_input")
        self.grant(project=self.key, generation=2)
        archive = self.db.recovery_archive(
            self.key, generation=1, recorded_by="operator"
        )
        (question,) = review.select(archive["records"], "interaction")
        self.assertEqual((question["id"], question["treatment"]), (first["id"], "hold"))
        self.assertNotIn("SECRET", json.dumps(archive))

    def test_legacy_claim_without_a_binding_blocks_confirmation_after_offline_freeze(
        self,
    ):
        case = self.fixture(krab.RouteTests)
        t = case.t
        self.db = t.database
        self.db.create_run(
            project_key=self.key,
            profile_name="Disposable Worker",
            work_item_id=t.work_item["id"],
            requested_by=t.operator["id"],
            krab_session_id=krab.transport.SESSION_ID,
            krab_claim_id=krab.transport.CLAIM_ID,
        )
        plan = self.prepare(t, t.client)
        self.assertEqual(plan["succession"]["counts"]["settle"], 1)
        (pin,) = review.select(plan["review"]["records"], "krab_pin")
        self.assertEqual(pin["state"], "unresolved")
        with self.assertRaisesRegex(ConflictError, "settle"):
            self.activate()
        self.assertEqual(self.db.get_project(self.key)["generation"], 1)

    def test_carry_links_to_selected_knowledge_without_inheriting_a_work_log(self):
        from tests import test_work_memory as memory

        t = self.fixture(memory.WorkMemoryDatabaseTests)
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
            rid, memory.log_entry("omit this"), idempotency_key="other-log"
        )
        db.complete_run_attempt(
            attempt["id"],
            owner_id="orchestrator-work-memory-test",
            expected_attempt_version=attempt["version"],
            exit_code=0,
            image_id=attempt["image_id"],
        )
        plan = self.prepare(t)
        rows = plan["review"]["records"]
        (checkpoint,) = review.select(rows, "checkpoint")
        selected, omitted = review.select(rows, "log")
        (thread,) = review.select(rows, "thread")
        result = self.activate(
            carry=[selected["id"], checkpoint["id"]], propose_threads=[thread["id"]]
        )
        self.assertEqual(
            result["knowledge"],
            [
                {key: r[key] for key in ("kind", "id", "content_sha256")}
                for r in (checkpoint, selected)
            ],
        )
        self.assertNotIn(omitted["id"], json.dumps(result))
        new = db.get_work_item(result["proposals"][0]["new_work_item_id"])
        self.assertEqual(new["work_thread"]["log_sequence"], 0)
        self.assertEqual(
            db.get_work_item(t.work_item["id"])["work_thread"]["log_sequence"], 2
        )

    def test_successor_budget_still_includes_the_actual_predecessor_charge(self):
        from tests import test_inference_dispatch_service as inference

        t = self.fixture(inference.InferenceDispatchServiceTests)
        run = t.create_budgeted_run(run_microusd=100_000, project_microusd=10_020)
        accepted = t.control.invoke_provider(
            run["id"], grant_name="budget-main", request={"input": "first"}
        )
        self.assertEqual(accepted.estimated_microusd, 28)
        attempt = t.database.get_run(run["id"])["attempts"][-1]
        # Losing a worker after a charge cannot reset a project ceiling.
        t.database.fail_run_attempt(
            attempt["id"],
            owner_id="orchestrator-budget-test",
            expected_attempt_version=attempt["version"],
            reason="worker exited after spending",
        )
        plan = self.prepare(t)
        self.assertEqual(plan["succession"]["counts"]["accounting"], 1)
        result = self.activate(
            propose_threads=[t.work_item["work_thread"]["thread_id"]]
        )
        t.work_item = self.db.get_work_item(result["proposals"][0]["new_work_item_id"])
        t._create_budgeted_profile(
            grant_name="budget-alt",
            profile_name="Secondary",
            run_microusd=100_000,
            grant_microusd=100_000,
            project_microusd=10_020,
            revision="2026-10-18",
        )
        new = t._start_run_for_profile("Secondary", marker="b")
        self.assertEqual(new["source_revision"], result["baseline"]["head"])
        with self.assertRaises(inference.ProviderBudgetError):
            t.control.invoke_provider(
                new["id"], grant_name="budget-alt", request={"input": "second"}
            )
        (denied,) = self.db.list_provider_invocations(new["id"])
        self.assertEqual(
            (denied["outcome"], denied["error_code"], denied["request_bytes"]),
            ("denied", "budget_exhausted", 0),
        )
        self.assertEqual(len(t.client.calls), 1)
