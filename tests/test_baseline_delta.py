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
        base = Revision(self.base, self.tree)
        many = self.revision({f"f{i}": b"one" for i in range(3)})
        with (
            patch("magic_glass_box.baseline_delta.MAX_CHANGED_PATHS", 2),
            self.assertRaises(ConflictError),
        ):
            self.describe(base, many)
        for error in (WorkspaceError("private"), OSError("private")):
            with (
                patch.object(GitSnapshotter, "_run", side_effect=error),
                self.assertRaises(ConflictError) as failure,
            ):
                self.describe(base, many)
            self.assertNotIn("private", str(failure.exception))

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
