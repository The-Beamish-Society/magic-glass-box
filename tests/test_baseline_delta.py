from __future__ import annotations

import json
from unittest.mock import patch

from magic_glass_box.baseline import GitBaselineObserver, Revision
from magic_glass_box.db import ConflictError
from magic_glass_box.workspace import GitSnapshotter, WorkspaceError
from tests.test_baseline import BaselineFixture


class DeltaTests(BaselineFixture):
    def revision(self, files, parent=None):
        rows = []
        for name, content in files.items():
            mode, body = content if isinstance(content, tuple) else ("100644", content)
            blob = self.git("hash-object", "-w", "--stdin", data=body)
            rows.append(f"{mode} blob {blob}\t{name}\0".encode())
        self.tree = self.git("mktree", "-z", data=b"".join(rows))
        return Revision(self.commit("secret commit title", parent), self.tree)

    def describe(self, old, new):
        from magic_glass_box.baseline_delta import describe_baseline

        self.point(new.head)
        return describe_baseline(
            GitBaselineObserver(self.source),
            ref="refs/heads/main",
            previous=old,
            proposed=new,
        )

    def test_recovery_requires_an_exact_prior_pair_before_selecting_a_format(self):
        from magic_glass_box import baseline_delta

        for previous in (
            Revision("x" * 40, self.tree),
            Revision("A" * 64, "b" * 64),
            Revision(self.base[:12], self.tree[:12]),
            Revision(self.base, "g" * 40),
            Revision("a" * 64, self.tree),
            Revision(None, self.tree),
            Revision(self.base, None),
        ):
            with (
                self.subTest(previous=previous),
                patch.object(
                    baseline_delta, "_reader", wraps=baseline_delta._reader
                ) as reader,
            ):
                with self.assertRaisesRegex(ConflictError, "prior admission"):
                    baseline_delta.recovery_evidence(
                        GitBaselineObserver(self.source),
                        ref="refs/heads/main",
                        previous=previous,
                        proposed=Revision(self.base, self.tree),
                    )
                reader.assert_not_called()

    def test_normal_review_rejects_noncanonical_ids_even_if_git_resolves_them(self):
        from magic_glass_box.baseline_delta import describe_baseline

        old = self.revision({"a": b"before"})
        new = self.revision({"a": b"after"}, old.head)
        self.point(new.head)
        self.assertEqual(self.git("cat-file", "-t", old.head.upper()), "commit")
        for before, after, reason in (
            (Revision(old.head.upper(), old.tree), new, "prior admission"),
            (old, Revision(new.head.upper(), new.tree), "proposed revision"),
            (Revision(old.head, old.tree.upper()), new, "prior admission"),
            (old, Revision(new.head, new.tree.upper()), "proposed revision"),
        ):
            with (
                self.subTest(before=before, after=after),
                self.assertRaisesRegex(ConflictError, reason),
            ):
                describe_baseline(
                    GitBaselineObserver(self.source),
                    ref="refs/heads/main",
                    previous=before,
                    proposed=after,
                )

    def test_exact_raw_metadata_and_static_facts_without_execution(self):
        def files(version):
            return {
                "pyproject.toml": (
                    '[project]\nrequires-python = ">=3.13"\n'
                    f'dependencies=["demo>={version}"]'
                ).encode(),
                "uv.lock": (
                    f'[[package]]\nname = "demo"\nversion = "{version}.4"\n'
                ).encode(),
                "Dockerfile": f"FROM python:3.{version} AS build\nRUN never".encode(),
                ".python-version": f"3.{version}\n".encode(),
            }

        a = self.revision(
            files(12) | {"removed.py": b"private contents", "run": b"code"}
        )
        b = self.revision(
            files(13) | {"run": ("100755", b"code"), "new": b"ok"}, a.head
        )
        self.git("config", "diff.external", str(self.root / "must-not-run"))
        data = self.describe(a, b)
        paths = {row["path"]: row for row in data["paths"]}
        self.assertEqual(set(paths), set(files(13)) | {"removed.py", "new", "run"})
        self.assertEqual(paths["removed.py"]["status"], "D")
        self.assertIsNone(paths["removed.py"]["after"])
        self.assertEqual(paths["new"]["status"], "A")
        self.assertIsNone(paths["new"]["before"])
        self.assertEqual(paths["run"]["status"], "M")
        self.assertEqual(paths["run"]["before"]["mode"], "100644")
        self.assertEqual(
            paths["run"]["after"],
            {"mode": "100755", "oid": self.git("rev-parse", b.head + ":run")},
        )
        for key, version in (("before", 12), ("after", 13)):
            facts = data[key]
            self.assertEqual(
                facts["pyproject.toml"]["dependencies"], [f"demo>={version}"]
            )
            self.assertEqual(facts["pyproject.toml"]["requires_python"], ">=3.13")
            self.assertEqual(
                facts["uv.lock"]["packages"],
                [{"name": "demo", "version": f"{version}.4"}],
            )
            self.assertEqual(facts[".python-version"]["python"], f"3.{version}")
            self.assertEqual(facts["Dockerfile"]["images"], [f"python:3.{version}"])
            self.assertEqual(facts["uv.lock"]["oid"], paths["uv.lock"][key]["oid"])
        self.assertEqual(data["runtime"], "unmeasured")
        for secret in (
            "private contents",
            "secret commit title",
            "RUN echo",
            str(self.source),
        ):
            self.assertNotIn(secret, json.dumps(data))

    def test_first_admission_missing_unsupported_oversize_and_untrusted_content(self):
        new = self.revision(
            {
                "pyproject.toml": b'[project]\ndependencies=["demo @ https://secret/path"]',
                "uv.lock": b"x" * (512 * 1024 + 1),
                ".python-version": ("120000", b"/secret"),
                "Dockerfile": b"FROM ${SECRET}\n",
            }
        )
        data = self.describe(None, new)
        self.assertIsNone(data["before"])
        self.assertIsNone(data["paths"])
        self.assertNotIn("secret", json.dumps(data).lower())
        self.assertEqual(data["after"]["uv.lock"]["unavailable"], "too_large")
        self.assertEqual(data["after"][".python-version"]["unavailable"], "not_regular")
        for path in ("pyproject.toml", "Dockerfile"):
            self.assertEqual(data["after"][path]["unavailable"], "unsupported")
        malformed = self.revision({"uv.lock": b"this is not TOML"})
        facts = self.describe(None, malformed)["after"]
        self.assertEqual(facts["uv.lock"]["unavailable"], "unsupported")
        self.assertNotIn("pyproject.toml", facts)

    def test_caps_and_malformed_git_fail_without_diagnostics(self):
        from magic_glass_box.baseline_delta import _PathLimitError
        from magic_glass_box.workspace import GitOutputLimitError

        base = Revision(self.base, self.tree)
        many = self.revision({f"f{i}": b"one" for i in range(3)})
        with (
            patch("magic_glass_box.baseline_delta.MAX_CHANGED_PATHS", 2),
            self.assertRaises(ConflictError),
        ):
            self.describe(base, many)
        source = "baseline source unavailable, check the complete bare repository"
        for error, expected in (
            (WorkspaceError("private"), source),
            (OSError("private"), source),
            (
                GitOutputLimitError("private"),
                "baseline comparison exceeds the Git output limit",
            ),
            (_PathLimitError("private"), "baseline change exceeds the path limit"),
        ):
            with self.subTest(error=type(error)):
                with (
                    patch.object(GitSnapshotter, "_run", side_effect=error),
                    self.assertRaises(ConflictError) as failure,
                ):
                    self.describe(base, many)
                self.assertEqual(str(failure.exception), expected)
                self.assertTrue(failure.exception.__suppress_context__)
                self.assertIsNone(failure.exception.__cause__)

    def test_missing_git_object_identifies_diff_or_correct_metadata_side(self):
        def blob(data):
            return self.git("hash-object", "-w", "--stdin", data=data)

        old = blob(b"FROM alpine\n")
        subtree = self.git("mktree", data=f"100644 blob {old}\tfile\n".encode())
        rows = f"040000 tree {subtree}\tsrc\n100644 blob {old}\tDockerfile\n"
        self.tree = self.git("mktree", data=rows.encode())
        prior = Revision(self.commit("prior"), self.tree)
        proposed = self.revision({"Dockerfile": b"FROM scratch\n"}, prior.head)
        new = self.git("rev-parse", f"{proposed.head}:Dockerfile")
        paths = self.describe(prior, proposed)["paths"]
        self.assertEqual({row["path"] for row in paths}, {"Dockerfile", "src/file"})
        for oid, expected in (
            (subtree, "baseline diff unavailable, verify both trees and changed paths"),
            (old, "prior admission metadata unavailable, verify the admitted objects"),
            (new, "proposed metadata unavailable, verify the proposed objects"),
        ):
            with self.subTest(expected=expected):
                obj = self.source / "objects" / oid[:2] / oid[2:]
                saved = obj.rename(self.root / "archived-object")
                try:
                    with self.assertRaises(ConflictError) as failure:
                        self.describe(prior, proposed)
                    self.assertEqual(str(failure.exception), expected)
                finally:
                    saved.rename(obj)
        self.assertEqual(self.describe(prior, proposed)["paths"], paths)

    def test_pinned_trees_deadline_and_no_workspace(self):
        a = Revision(self.base, self.tree)
        b = self.revision({"run.py": b"code"}, a.head)
        calls = []
        run = GitSnapshotter._run

        def capture(git, args, **kwargs):
            calls.append((args, kwargs))
            return run(git, args, **kwargs)

        with patch.object(GitSnapshotter, "_run", capture):
            self.describe(a, b)
        self.assertEqual(len({kw["deadline"] for _, kw in calls}), 1)
        self.assertTrue(all(kw["limit"] <= 512 * 1024 for _, kw in calls))
        (diff,) = [args for args, _ in calls if "diff-tree" in args]
        for value in (
            a.tree,
            b.tree,
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "-z",
        ):
            self.assertIn(value, diff)
        for bad in (Revision(a.head, b.tree), Revision(b.head, a.tree)):
            with self.assertRaises(ConflictError):
                self.describe(a, bad)
        with self.assertRaises(ConflictError):
            self.describe(Revision(a.head, b.tree), b)

    def test_reports_incomplete_python_and_image_declarations(self):
        from magic_glass_box.baseline_delta import _facts

        for raw in (
            b'[project]\ndynamic=["requires-python"]',
            b'[project]\ndynamic=["dependencies"]',
        ):
            with self.assertRaises(ValueError):
                _facts("pyproject.toml", raw)
        pinned = "python@sha256:" + "d" * 64
        self.assertEqual(
            _facts("Dockerfile", f"FROM {pinned}\n".encode()), {"images": [pinned]}
        )
        self.assertEqual(
            _facts(
                "pyproject.toml",
                b'[project]\n[project.optional-dependencies]\ntest=["demo==1"]',
            )["optional_dependencies"],
            {"test": ["demo==1"]},
        )

    def test_bounded_static_facts_and_incomplete_git_metadata(self):
        from magic_glass_box.baseline_delta import _facts, _metadata

        invalid = [
            ("Dockerfile", b"FROM"),
            ("Dockerfile", b"ARG secret"),
            (".python-version", b"1" * 161),
            ("pyproject.toml", b'[project]\ndependencies="abc"'),
            ("pyproject.toml", b"[project]\ndependencies=[1]"),
            ("pyproject.toml", b"[project]\ndependencies=[" + b'"demo",' * 513 + b"]"),
            ("uv.lock", b'[[package]]\nname="pkg"\nversion="bad/@url"'),
        ]
        for name, raw in invalid:
            with self.subTest(name=name), self.assertRaises((ValueError, IndexError)):
                _facts(name, raw)

        def fake(*args, **kwargs):
            if "ls-tree" in args:
                return b"100644 blob " + b"a" * 40 + b" 12\tuv.lock\0"
            return b"short"

        with self.assertRaises(WorkspaceError):
            _metadata(fake, self.tree)

    def test_diff_rejects_unusable_paths_and_partial_or_malformed_records(self):
        from magic_glass_box.baseline_delta import _paths

        left = b"0" * 40
        right = b"a" * 40
        add = b":000000 100644 " + left + b" " + right + b" A\0x\0"
        for invalid in (
            add + b"unterminated",
            add[:-1],
            add[:-2],
            add.replace(b"x", b"../x"),
            add.replace(b"A", b"R"),
            add.replace(b":", b"!"),
            add.replace(left, right),
            add.replace(b"000000", b"100755"),
            add.replace(right, left),
            add.replace(right, b"h" * 40),
            add.replace(right, right[:-1]),
            add.replace(b"100644", b"000001"),
        ):
            with self.subTest(record=invalid), self.assertRaises(WorkspaceError):
                _paths(invalid, 40)
        self.assertEqual(
            _paths(add, 40),
            [
                {
                    "path": "x",
                    "status": "A",
                    "before": None,
                    "after": {"mode": "100644", "oid": "a" * 40},
                }
            ],
        )

    def test_python_version_markers_are_reported_without_evaluation(self):
        from magic_glass_box.baseline_delta import _facts

        requirements = [
            "PyYAML>=6,<7; python_version != '3.13'",
            "PyYAML-ft>=8,<9; python_version == '3.13'",
        ]
        raw = "[project.optional-dependencies]\ndevelopment=" + json.dumps(requirements)
        self.assertEqual(
            _facts("pyproject.toml", raw.encode())["optional_dependencies"],
            {"development": requirements},
        )
        with self.assertRaises(ValueError):
            _facts("pyproject.toml", b"[project]\noptional-dependencies=0")
        with self.assertRaises(ValueError):
            _facts(
                "pyproject.toml",
                b'[project]\ndependencies=["pkg @ https://example.org/"]',
            )

    def test_gitlink_change_is_visible_even_when_normal_diffs_hide_submodules(self):
        a = Revision(self.base, self.tree)
        self.tree = self.git(
            "mktree", data=f"160000 commit {self.fork}\tchild\n".encode()
        )
        b = Revision(self.commit("add gitlink", a.head), self.tree)
        self.git("config", "diff.ignoreSubmodules", "all")
        delta = self.describe(a, b)
        self.assertEqual(
            delta["paths"],
            [
                {
                    "path": "child",
                    "status": "A",
                    "before": None,
                    "after": {"mode": "160000", "oid": self.fork},
                }
            ],
        )

    def test_sha256_source_reports_type_changes_and_never_follows_a_link(self):
        self.source = self.root / "sha256.git"
        self.git("init", "--bare", "--object-format=sha256", str(self.source))
        old = self.revision({".python-version": ("120000", b"/ignored")})
        new = self.revision({".python-version": ("100755", b"3.15\n")}, old.head)
        data = self.describe(old, new)
        (change,) = data["paths"]
        self.assertEqual(change["status"], "T")
        self.assertEqual(change["before"]["mode"], "120000")
        self.assertEqual(change["after"]["mode"], "100755")
        self.assertEqual(len(change["after"]["oid"]), 64)
        self.assertEqual(
            data["before"][".python-version"]["unavailable"], "not_regular"
        )
        self.assertEqual(data["after"][".python-version"]["python"], "3.15")

    def test_metadata_bounds_and_dynamic_groups(self):
        from magic_glass_box.baseline_delta import _facts, _metadata

        exact = "x" * 160
        raw = b"[project]\ndependencies=" + json.dumps([exact] * 512).encode()
        self.assertEqual(_facts("pyproject.toml", raw)["dependencies"], [exact] * 512)
        static = b"[project.optional-dependencies]\n" + b"".join(
            f"Extra{i}=[]\n".encode() for i in range(32)
        )
        self.assertEqual(
            _facts("pyproject.toml", static)["optional_dependencies"],
            {f"Extra{i}": [] for i in range(32)},
        )
        for raw in (
            static + b"other=[]",
            b'[project]\ndynamic=["optional-dependencies"]',
        ):
            with self.assertRaises(ValueError):
                _facts("pyproject.toml", raw)

        def wrong_file(*args, **kwargs):
            return b"100644 blob " + b"a" * 40 + b" 9\tother\0"

        with self.assertRaises(WorkspaceError):
            _metadata(wrong_file, self.tree)

    def test_validate_source_and_all_git_operations_share_one_real_budget(self):
        import itertools
        import os

        from magic_glass_box import baseline_delta

        head = b"a" * 40
        tree = b"b" * 40
        contents = b"3.13".ljust(512 * 1024)
        listing = b"100644 blob " + b"c" * 40 + b" 524288\t.python-version\0"
        replies = [
            b"true\nfalse\nsha1\n",
            b"commit\n",
            tree + b"\n",
            listing,
            contents,
            head + b"\n",
        ]
        git = GitSnapshotter(timeout=1.25)
        with (
            patch.object(
                baseline_delta, "GitSnapshotter", return_value=git, wraps=GitSnapshotter
            ),
            patch.object(
                baseline_delta.time,
                "monotonic",
                side_effect=itertools.count(100.0, 0.01),
            ),
            patch.object(baseline_delta, "validate_git_source") as validate,
            patch.object(git, "_run", side_effect=replies) as run,
        ):
            result = baseline_delta.describe_baseline(
                GitBaselineObserver(self.source),
                ref="refs/heads/main",
                previous=None,
                proposed=Revision(head.decode(), tree.decode()),
            )
        validate.assert_called_once_with(self.source, deadline=101.25)
        self.assertEqual(result["after"][".python-version"]["python"], "3.13")
        self.assertEqual(
            [c.kwargs["limit"] for c in run.call_args_list],
            [256, 256, 256, 4096, len(contents), 256],
        )
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["deadline"], 101.25)
            self.assertEqual(call.kwargs["environment"]["GIT_GRAFT_FILE"], os.devnull)
            self.assertIn("core.commitGraph=false", call.args[0])
        self.assertNotEqual(run.call_args.kwargs["environment"]["HOME"], "None")
        self.assertEqual(
            run.call_args.args[0][-4:],
            ["show-ref", "--verify", "--hash", "refs/heads/main"],
        )

    def test_path_limit_accepts_256_and_refuses_the_next_entry(self):
        from magic_glass_box.baseline_delta import _paths

        header = b":000000 100644 " + b"0" * 40 + b" " + b"a" * 40 + b" A\0"
        records = b"".join(header + str(i).encode() + b"\0" for i in range(256))
        self.assertEqual(len(_paths(records, 40)), 256)
        with self.assertRaises(WorkspaceError):
            _paths(records + header + b"256\0", 40)

    def test_image_evidence_excludes_stage_aliases_and_ambiguous_lines(self):
        from magic_glass_box.baseline_delta import _facts

        self.assertEqual(
            _facts(
                "Dockerfile",
                b"FROM alpine AS Build\r\nRUN echo test\r\n"
                b"FROM build\r\nFROM python:3.13\r\n",
            ),
            {"images": ["alpine", "python:3.13"]},
        )
        for raw in (
            b"from alpine As build\nFROM BUILD AS test\nFROM test\n",
            b"FROM alpine AS Build\nFROM build\n",
            b"# comment \\\nFROM alpine\n",
            "FROM alpine\nRUN echo x\u2028FROM ignored\n".encode(),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(_facts("Dockerfile", raw), {"images": ["alpine"]})

    def test_image_evidence_rejects_complex_syntax(self):
        from magic_glass_box.baseline_delta import _facts

        for raw in (
            b"FROM alpine\nRUN echo \\\nFROM ignored\n",
            b"FROM alpine\r\nRUN echo \\\r\nFROM ignored\r\n",
            b"FROM alpine AS build extra",
            b"FROM alpine AS $(invalid)",
            b"FROM alpine\nRUN <<EOF\nFROM ignored\nEOF\n",
            b"# escape=`\nFROM alpine\nRUN echo `\nFROM ignored\n",
            b"FROM alpine invalid syntax\n",
            b"FROM https://invalid.example",
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                _facts("Dockerfile", raw)

    def test_deep_toml_is_unavailable_without_discarding_other_evidence(self):
        nested = b"[project]\ndependencies=" + b"[" * 5000 + b"]" * 5000
        new = self.revision({"pyproject.toml": nested, ".python-version": b"3.13"})
        result = self.describe(None, new)["after"]
        self.assertEqual(result["pyproject.toml"]["unavailable"], "unsupported")
        self.assertEqual(result[".python-version"]["python"], "3.13")
        with patch(
            "magic_glass_box.baseline_delta.tomllib.loads",
            side_effect=RecursionError("private"),
        ):
            self.assertEqual(self.describe(None, new)["after"], result)

    def test_nonregular_metadata_does_not_need_a_workspace_link_target(self):
        new = self.revision(
            {"Dockerfile": ("120000", b"x" * 4097), ".python-version": b"3.13"}
        )
        result = self.describe(None, new)["after"]
        self.assertEqual(result["Dockerfile"]["unavailable"], "not_regular")
        self.assertEqual(result[".python-version"]["python"], "3.13")

    def test_comparison_obstacles_identify_the_next_operator_step(self):
        from magic_glass_box.baseline_delta import describe_baseline

        a = Revision(self.base, self.tree)
        b = self.revision({"a": b"a", "b": b"b"}, a.head)
        for name, reason in (
            ("MAX_CHANGED_PATHS", "path limit"),
            ("MAX_DIFF_BYTES", "output limit"),
        ):
            with (
                self.subTest(name=name),
                patch("magic_glass_box.baseline_delta." + name, 1),
                self.assertRaisesRegex(ConflictError, reason),
            ):
                self.describe(a, b)
        with (
            self.subTest("previous"),
            self.assertRaisesRegex(ConflictError, "prior admission"),
        ):
            self.describe(Revision("a" * 40, a.tree), b)
        with (
            self.subTest("proposed"),
            self.assertRaisesRegex(ConflictError, "proposed"),
        ):
            self.describe(a, Revision(b.head, a.tree))
        self.git("update-ref", "-d", "refs/heads/main")
        with (
            self.subTest("missing ref"),
            self.assertRaisesRegex(ConflictError, "branch unavailable"),
        ):
            describe_baseline(
                GitBaselineObserver(self.source),
                ref="refs/heads/main",
                previous=a,
                proposed=b,
            )

    def test_oversized_static_evidence_is_reported_without_opening_the_blob(self):
        from magic_glass_box.baseline_delta import _metadata

        def listing(*args, **kwargs):
            self.assertIn("ls-tree", args)
            return b"100644 blob " + b"a" * 40 + b" 536870913\tuv.lock\0"

        self.assertEqual(
            _metadata(listing, self.tree),
            {"uv.lock": {"oid": "a" * 40, "unavailable": "too_large"}},
        )

    def test_timeout_is_distinct_from_a_missing_baseline(self):
        from magic_glass_box import baseline_delta

        base = Revision(self.base, self.tree)
        with (
            patch.object(baseline_delta.time, "monotonic", side_effect=[0.0, 1e6]),
            patch.object(
                baseline_delta,
                "validate_git_source",
                side_effect=WorkspaceError("private path"),
            ),
            self.assertRaisesRegex(ConflictError, "timed out") as result,
        ):
            baseline_delta.describe_baseline(
                GitBaselineObserver(self.source),
                ref="refs/heads/main",
                previous=None,
                proposed=base,
            )
        self.assertNotIn("private", str(result.exception))
