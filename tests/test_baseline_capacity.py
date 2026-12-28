from __future__ import annotations

import fcntl
import io
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from magic_glass_box import cli
from magic_glass_box.db import ConcurrentUpdateError, ConflictError, Database
from magic_glass_box.domain import ValidationError
from magic_glass_box.service import ControlPlane
from tests.test_baseline import BaselineFixture


class PageBoundaryTests(unittest.TestCase):
    def test_continuation_uses_the_entire_preview_identity(self):
        from magic_glass_box.baseline_pages import page_number, render_page

        preview = {"preview_sha256": "a" * 64, "delta": {"pages": [[], []]}}
        token = render_page(preview, 1)["page"]["next"]
        self.assertEqual(page_number(preview, token), 2)
        changed = preview | {"preview_sha256": "a" * 63 + "b"}
        with self.assertRaises(ConcurrentUpdateError):
            page_number(changed, token)

    def test_contended_comparison_cache_spends_only_its_remaining_time(self):
        from magic_glass_box.candidates import CandidateError, GitCandidateStore

        with tempfile.TemporaryDirectory() as root:
            store = GitCandidateStore(Path(root), timeout=1.0)
            store._format_directory("project", "sha1", create=True)
            with (
                patch("magic_glass_box.candidates.time") as clock,
                patch(
                    "magic_glass_box.candidates.fcntl.flock",
                    side_effect=[BlockingIOError(), BlockingIOError(), None],
                ) as lock,
                patch.object(store, "_repository") as lookup,
            ):
                clock.monotonic.side_effect = [10.0, 10.995, 11.001]
                clock.sleep.side_effect = [None, AssertionError("waited past deadline")]
                with self.assertRaisesRegex(CandidateError, "timed out"):
                    store.comparison_repository(
                        "project", "sha1", admitted_head="a" * 40, source=None
                    )
            lookup.assert_not_called()
            self.assertEqual(
                [call.args[1] for call in lock.call_args_list],
                [fcntl.LOCK_EX | fcntl.LOCK_NB] * 2 + [fcntl.LOCK_UN],
            )
            clock.sleep.assert_called_once()
            self.assertAlmostEqual(clock.sleep.call_args.args[0], 0.005)

    def test_git_timeout_reports_incomplete_without_guessing_capacity(self):
        from magic_glass_box.baseline_delta import measure_trees
        from magic_glass_box.workspace import GitSnapshotter

        def stall(command, *, timeout, **kwargs):
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 1.0)
            raise subprocess.TimeoutExpired(command, timeout)

        git = GitSnapshotter(timeout=1.0, runner=stall)
        admitted = {"head": "a" * 40, "tree": "b" * 40}
        proposed = {"head": "c" * 40, "tree": "d" * 40}
        self.assertEqual(
            measure_trees(git, Path("cache.git"), admitted, proposed),
            {
                "admitted": admitted,
                "proposed": proposed,
                "status": "unavailable",
                "basis": "incomplete",
            },
        )

    def test_different_tree_formats_never_reach_git(self):
        from magic_glass_box.baseline_delta import measure_trees
        from magic_glass_box.workspace import GitSnapshotter

        git = GitSnapshotter()
        admitted = {"head": "a" * 40, "tree": "b" * 40}
        proposed = {"head": "c" * 64, "tree": "d" * 64}
        with patch.object(git, "_run") as invoke:
            result = measure_trees(git, Path("cache.git"), admitted, proposed)
        invoke.assert_not_called()
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["basis"], "incomplete")
        self.assertNotIn("paths", result)

    def test_producer_uses_the_same_bounded_raw_git_comparison(self):
        from magic_glass_box.baseline_delta import measure_trees
        from magic_glass_box.workspace import GitSnapshotter

        git = GitSnapshotter()
        admitted = {"head": "a" * 40, "tree": "b" * 40}
        proposed = {"head": "c" * 40, "tree": "d" * 40}
        before = time.monotonic()
        with patch.object(git, "_run", return_value=b"") as run:
            usage = measure_trees(git, Path("cache.git"), admitted, proposed)
        self.assertEqual(usage["basis"], "measured")
        self.assertEqual(usage["paths"], 0)
        run.assert_called_once()
        args, options = run.call_args
        self.assertEqual(options["limit"], 2097152)
        self.assertIsNotNone(options["deadline"])
        self.assertGreaterEqual(options["deadline"], before + git.timeout)
        self.assertLessEqual(options["deadline"], time.monotonic() + git.timeout)
        argv = args[0]
        self.assertEqual(argv[-3:], [admitted["tree"], proposed["tree"], "--"])
        for flag in (
            "--raw",
            "-z",
            "--no-abbrev",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--no-commit-id",
            "-r",
        ):
            self.assertIn(flag, argv)

    def test_account_for_the_whole_byte_record_on_each_page(self):
        from magic_glass_box.baseline_pages import ComparisonLimit, partition
        from magic_glass_box.workspace import WorkspaceError

        # Framing only. Path and Git header validation run after partitioning.
        record = b"header\0" + b"x" * (4096 - 8) + b"\0"
        small = b"h\0p\0"
        self.assertEqual(partition(small * 257)[0], [small * 256, small])
        exact = b"h\0" + b"x" * 131069 + b"\0"
        self.assertEqual(partition(exact)[0], [exact])
        pages, usage = partition(record * 512)
        self.assertEqual([len(page) for page in pages], [131072] * 16)
        self.assertEqual(b"".join(pages), record * 512)
        self.assertEqual(usage["raw_bytes"], 2097152)
        self.assertEqual(usage["paths"], 512)
        with self.assertRaises(ComparisonLimit):
            partition(record * 512 + b"h\0x\0")
        for malformed in (
            b"bad",
            b"header\0missing",
            record + b"bad",
            b"h\0" + b"x" * 131070 + b"\0",
        ):
            with (
                self.subTest(malformed=len(malformed)),
                self.assertRaises(WorkspaceError),
            ):
                partition(malformed)
        self.assertEqual(partition(b"")[0], [b""])

    def test_forecast_rejects_invalid_counts_in_either_dimension(self):
        from magic_glass_box.baseline_pages import capacity

        self.assertEqual(
            capacity(0, 0),
            {
                "status": "fits",
                "paths": 0,
                "raw_bytes": 0,
                "remaining_paths": 256,
                "remaining_bytes": 131072,
                "page_paths": 256,
                "page_bytes": 131072,
                "max_paths": 4096,
                "max_bytes": 2097152,
            },
        )
        for bad in (True, False, -1, None, 1.5):
            for args in ((bad, 0), (0, bad)):
                with self.subTest(args=args), self.assertRaises(ValidationError):
                    capacity(*args)


class CapacityTests(BaselineFixture):
    def setUp(self):
        super().setUp()
        self.db.set_baseline_authority(
            "sample",
            user_handle="operator",
            enabled=True,
            changed_by="operator",
            expected_version=0,
        )
        self.args = dict(source=self.source, recorded_by="operator")
        self.args["observation"] = self.observe()["sequence"]
        initial = self.service.preview_baseline("sample", **self.args)
        self.first = self.service.decide_baseline(
            "sample",
            **self.args,
            decision="admit",
            preview_sha256=initial["preview_sha256"],
        )

    def advance(self, count=257, *, prefix=""):
        blob = self.git("hash-object", "-w", "--stdin", data=b"x")
        rows = [f"100644 blob {blob}\tf{i:04}\n".encode() for i in range(count)]
        self.tree = self.git("mktree", data=b"".join(rows))
        for part in reversed(prefix.split("/")) if prefix else ():
            self.tree = self.git(
                "mktree", data=f"040000 tree {self.tree}\t{part}\n".encode()
            )
        proposed = self.commit("tip", self.base)
        self.point(proposed)
        self.args["observation"] = self.observe(proposed)["sequence"]
        return proposed

    def page(self, cursor="first"):
        return self.service.preview_baseline("sample", **self.args, page=cursor)

    def decide(self, token, digest, decision="admit"):
        return self.service.decide_baseline(
            "sample", **self.args, page=token, decision=decision, preview_sha256=digest
        )

    def test_complete_review_across_restart_and_archived_pages(self):
        head = self.advance(513)
        one = self.page()
        self.assertEqual(one["proposed"]["head"], head)
        self.assertEqual(one["prior"]["revision"]["head"], self.base)
        self.assertEqual(one["page"]["number"], 1)
        self.assertEqual(one["page"]["count"], 3)
        self.assertNotIn("preview_sha256", one)
        self.assertEqual(one["delta"]["capacity"]["paths"], 513)
        self.assertEqual(one["delta"]["capacity"]["status"], "paged")
        self.assertEqual(self.db.project_baseline("sample")["decisions"], [self.first])
        token = one["page"]["next"]
        self.assertRegex(token, "^[a-f0-9]{64}$")
        with self.assertRaises(ConflictError):
            self.decide("first", token)
        self.service = ControlPlane(Database(self.db.path))
        two = self.page(token)
        self.assertEqual(two["page"]["number"], 2)
        self.assertNotIn("preview_sha256", two)
        final = two["page"]["next"]
        three = self.page(final)
        self.assertIsNone(three["page"]["next"])
        digest = three["preview_sha256"]
        self.assertEqual(
            [len(p["delta"]["paths"]) for p in (one, two, three)], [256, 256, 1]
        )
        self.assertEqual(
            [v["path"] for p in (one, two, three) for v in p["delta"]["paths"]],
            [f"f{i:04}" for i in range(513)],
        )
        with self.assertRaises(ConflictError):
            self.decide(token, digest)
        with self.assertRaises(ConcurrentUpdateError):
            self.decide(final, "0" * 64)
        decision = self.decide(final, digest)
        self.assertEqual(decision["preview"], three)
        self.assertEqual(self.db.project_baseline("sample")["admitted"], decision)
        self.assertNotIn("pages", decision["preview"]["delta"])
        self.git("update-ref", "-d", "refs/heads/main")
        for i, original in enumerate((one, two, three), 1):
            archived = self.command(
                "baseline",
                "--decision-sequence",
                str(decision["sequence"]),
                "--page",
                str(i),
            )
            self.assertEqual(archived["preview"], original)
        self.register("other", "2")
        with self.assertRaises(ConflictError):
            self.db.baseline_decision_page("other", decision["sequence"], 1)
        for sequence, number in [
            (decision["sequence"], 4),
            (self.first["sequence"], 1),
        ]:
            with self.assertRaises(ConflictError):
                self.db.baseline_decision_page("sample", sequence, number)
        for number in (0, True, -1, 2**63):
            with self.assertRaises(ValidationError):
                self.db.baseline_decision_page("sample", decision["sequence"], number)
            with self.assertRaises(ValidationError):
                self.db.baseline_decision_page("sample", number, 1)
        with self.assertRaisesRegex(ConflictError, "no such baseline decision"):
            self.db.baseline_decision_page("sample", 2**63 - 1, 1)

    def test_raw_bytes_split_before_the_path_limit(self):
        prefix = "/".join(["abc" * 70] * 3)
        self.advance(200, prefix=prefix)
        first = self.page()
        cap = first["delta"]["capacity"]
        self.assertEqual(cap["paths"], 200)
        self.assertEqual(cap["status"], "paged")
        self.assertEqual(cap["remaining_bytes"], 0)
        self.assertEqual(cap["remaining_paths"], 56)
        # Two 40-digit OIDs, the raw Git framing, and the complete byte path.
        size = len(
            b":000000 100644 "
            + b"0" * 40
            + b" "
            + b"a" * 40
            + b" A\0"
            + prefix.encode()
            + b"/f0000\0"
        )
        self.assertEqual(cap["raw_bytes"], 200 * size)
        self.assertEqual(len(first["delta"]["paths"]), 131072 // size)
        next_page = self.page(first["page"]["next"])
        self.assertEqual(next_page["page"]["count"], 2)
        self.assertEqual(len(next_page["delta"]["paths"]), 200 - 131072 // size)

    def test_producer_tracks_combined_trees_before_landing_and_after_refold(self):
        from magic_glass_box.baseline_delta import measure_trees
        from magic_glass_box.workspace import GitSnapshotter

        anchor = self.first["preview"]["proposed"]
        blob = self.git("hash-object", "-w", "--stdin", data=b"edit")

        def combined(indices):
            rows = [f"100644 blob {blob}\t{i:04}\n".encode() for i in sorted(indices)]
            self.tree = self.git("mktree", data=b"".join(rows))
            head = self.commit("combined", self.base)
            return {"head": head, "tree": self.tree}

        left = set(range(140))
        for other, expected, status in (
            (set(), 140, "fits"),
            (set(range(100, 240)), 240, "near_limit"),
            (set(range(140, 280)), 280, "paged"),
            (left, 140, "fits"),
        ):
            tip = combined(left | other)
            measured = measure_trees(GitSnapshotter(), self.source, anchor, tip)
            self.assertEqual(measured["basis"], "measured")
            self.assertEqual(measured["paths"], expected)
            self.assertEqual(measured["remaining_paths"], max(0, 256 - expected))
            self.assertEqual(measured["status"], status)
            self.assertEqual(measured["admitted"], anchor)
            self.assertEqual(measured["proposed"], tip)
            self.point(tip["head"])
            self.args["observation"] = self.observe()["sequence"]
            self.assertEqual(
                self.page()["delta"]["capacity"]["raw_bytes"], measured["raw_bytes"]
            )
        self.assertEqual(self.db.project_baseline("sample")["admitted"], self.first)

    def test_unavailable_or_oversized_comparison_never_claims_room(self):
        from magic_glass_box.baseline_delta import measure_trees
        from magic_glass_box.workspace import GitSnapshotter

        anchor = self.first["preview"]["proposed"]
        tip = {"head": self.advance(4097), "tree": self.tree}
        over = measure_trees(GitSnapshotter(), self.source, anchor, tip)
        self.assertEqual(over["status"], "exceeds_budget")
        self.assertEqual(over["basis"], "incomplete")
        self.assertNotIn("remaining_paths", over)
        missing = measure_trees(
            GitSnapshotter(), self.root / "missing.git", anchor, tip
        )
        self.assertEqual(missing["status"], "unavailable")
        self.assertEqual(missing["basis"], "incomplete")
        self.assertNotIn("remaining_paths", missing)
        self.assertNotIn(str(self.root), str(missing))

    def test_renames_are_two_records_and_a_decline_preserves_the_anchor(self):
        head = self.advance(129, prefix="old")
        first = self.page()
        self.assertEqual(first["page"], {"number": 1, "count": 1, "next": None})
        admitted = self.decide("first", first["preview_sha256"])
        self.advance(129, prefix="new")
        args = [
            "--source",
            str(self.source),
            "--observation",
            str(self.args["observation"]),
            "--recorded-by",
            "operator",
        ]
        page = self.command("baseline-preview", *args, "--page", "first")
        self.assertEqual(page["prior"]["revision"]["head"], head)
        self.assertEqual(page["delta"]["capacity"]["paths"], 258)
        token = page["page"]["next"]
        end = self.command("baseline-preview", *args, "--page", token)
        rows = page["delta"]["paths"] + end["delta"]["paths"]
        self.assertEqual(sorted(v["status"] for v in rows), ["A"] * 129 + ["D"] * 129)
        result = self.command(
            "baseline-decide",
            *args,
            "--page",
            token,
            "--decision",
            "decline",
            "--preview-sha256",
            end["preview_sha256"],
        )
        self.assertEqual(result["decision"], "decline")
        self.assertEqual(self.db.project_baseline("sample")["admitted"], admitted)
        estimate = self.command(
            "baseline", "--estimated-paths", "258", "--estimated-raw-bytes", "30000"
        )
        self.assertEqual(estimate["admitted"], admitted["preview"]["proposed"])
        self.assertNotEqual(estimate["admitted"], result["preview"]["proposed"])
        with self.assertRaises(ConcurrentUpdateError):
            self.page(token)

    def test_continuations_bind_grant_actor_observation_and_fresh_tip(self):
        self.advance()
        first = self.page()
        token = first["page"]["next"]
        end = self.page(token)
        self.db.create_user("other", "Other")
        self.db.set_baseline_authority(
            "sample",
            user_handle="other",
            enabled=True,
            changed_by="operator",
            expected_version=0,
        )
        with self.assertRaises(ConcurrentUpdateError):
            self.service.preview_baseline(
                "sample", page=token, **(self.args | {"recorded_by": "other"})
            )
        for version, enabled in [(1, False), (2, True)]:
            self.db.set_baseline_authority(
                "sample",
                user_handle="operator",
                enabled=enabled,
                changed_by="operator",
                expected_version=version,
            )
            with self.assertRaises(ConflictError):
                self.decide(token, end["preview_sha256"])
        fresh = self.page()["page"]["next"]
        self.args["observation"] = self.observe()["sequence"]
        with self.assertRaises(ConcurrentUpdateError):
            self.page(fresh)
        current = self.page()["page"]["next"]
        self.point(self.base)
        with self.assertRaisesRegex(ConflictError, "branch changed"):
            self.page(current)
        self.assertEqual(self.db.project_baseline("sample")["decisions"], [self.first])

    def test_aggregate_limits_and_malformed_tokens_cannot_produce_a_decision(self):
        self.advance(4097)
        with self.assertRaisesRegex(ConflictError, "aggregate"):
            self.page()
        self.advance(4096)
        self.assertEqual(self.page()["page"]["count"], 16)
        self.advance(3500, prefix="/".join(["abc" * 70] * 3))
        with self.assertRaisesRegex(ConflictError, "aggregate"):
            self.page()
        for invalid in ("", False, "wrong", "0" * 65):
            with self.assertRaises(ValidationError):
                self.page(invalid)
        self.assertEqual(self.db.project_baseline("sample")["decisions"], [self.first])

    def test_paging_cannot_create_a_prior_admission_or_skip_a_bad_last_page(self):
        self.register("other", "2")
        self.assertIsNone(self.db.baseline_anchor(self.db.get_project("other")["id"]))
        self.db.set_baseline_authority(
            "other",
            user_handle="operator",
            enabled=True,
            changed_by="operator",
            expected_version=0,
        )
        other = self.observe(project="other")
        with self.assertRaisesRegex(ConflictError, "first admission"):
            self.service.preview_baseline(
                "other",
                source=self.source,
                observation=other["sequence"],
                recorded_by="operator",
                page="first",
            )
        self.advance()
        raw = b":000000 100644 " + b"0" * 40 + b" " + b"b" * 40 + b" A\0"
        safe = b"".join(raw + str(i).encode() + b"\0" for i in range(256))
        with (
            patch(
                "magic_glass_box.baseline_delta._raw_diff",
                return_value=safe + raw + b"../bad\0",
            ),
            self.assertRaisesRegex(ConflictError, "baseline diff unavailable"),
        ):
            self.page()
        self.assertEqual(self.db.project_baseline("sample")["decisions"], [self.first])

    def test_cursor_rejects_changed_evidence_under_the_same_observation(self):
        self.advance()
        cursor = self.page()["page"]["next"]
        end = self.page(cursor)
        with patch(
            "magic_glass_box.baseline_delta._metadata", return_value={"changed": {}}
        ):
            with self.assertRaises(ConcurrentUpdateError):
                self.page(cursor)
            with self.assertRaises(ConcurrentUpdateError):
                self.decide(cursor, end["preview_sha256"])
        self.assertEqual(self.db.project_baseline("sample")["decisions"], [self.first])

    def test_remaining_capacity_warning_and_forecast_are_explicitly_advisory(self):
        for n, size, expected in (
            (204, 104857, "fits"),
            (205, 40000, "near_limit"),
            (1, 104858, "near_limit"),
            (256, 131072, "near_limit"),
            (257, 31000, "paged"),
            (1, 131073, "paged"),
            (4096, 2097152, "paged"),
            (4097, 2097152, "exceeds_budget"),
            (1, 2097153, "exceeds_budget"),
        ):
            with self.subTest(paths=n, raw_bytes=size):
                result = self.command(
                    "baseline",
                    "--estimated-paths",
                    str(n),
                    "--estimated-raw-bytes",
                    str(size),
                )
                self.assertEqual(result["basis"], "estimate")
                self.assertEqual(result["admitted"]["head"], self.base)
                self.assertEqual(result["status"], expected)
                self.assertEqual(result["paths"], n)
                self.assertEqual(result["raw_bytes"], size)
                self.assertEqual(result["remaining_bytes"], max(0, 131072 - size))
                self.assertEqual(result["remaining_paths"], max(0, 256 - n))
        self.assertEqual(self.db.project_baseline("sample")["decisions"], [self.first])
        for bad in (
            ["--estimated-paths", "0"],
            ["--estimated-raw-bytes", "1"],
            ["--estimated-paths", "-1", "--estimated-raw-bytes", "0"],
            ["--page", "1"],
            ["--decision-sequence", "1"],
            [
                "--decision-sequence",
                "1",
                "--page",
                "1",
                "--estimated-paths",
                "1",
                "--estimated-raw-bytes",
                "1",
            ],
        ):
            with (
                self.subTest(bad=bad),
                redirect_stderr(io.StringIO()),
                redirect_stdout(io.StringIO()),
            ):
                self.assertNotEqual(
                    cli.main(
                        [
                            "--db",
                            str(self.db.path),
                            "project",
                            "baseline",
                            "sample",
                            *bad,
                        ]
                    ),
                    0,
                )
