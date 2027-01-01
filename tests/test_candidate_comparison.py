"""Reviewers compare exact trees. A target observation never replaces the base."""

import io
import json
import shutil
import unittest
from contextlib import redirect_stdout

from magic_glass_box import cli
from magic_glass_box.gates import GatePolicyManifest
from magic_glass_box.gateway import RunGateway
from tests import test_integration_gates as gates
from tests.baseline_source import ProjectSource


class ComparisonTests(unittest.TestCase):
    setUp = gates.GateLedgerTests.setUp
    _succeed_attempt = gates.GateLedgerTests._succeed_attempt
    create_policy = gates.GateLedgerTests.create_policy
    policy_spec = gates.GateLedgerTests.policy_spec
    policy_manifest = gates.GateLedgerTests.policy_manifest

    def custom(self, change):
        run = self.database.create_run(
            project_key="project",
            profile_name="Producer",
            work_item_id=self.work_item["id"],
            requested_by=self.user["id"],
            source_revision=self.base,
        )
        attempt = self._succeed_attempt(
            run,
            source_revision=self.base,
            changed=False,
            digit="8",
            mutate_workspace=change,
        )
        candidate = self.control.create_candidate(
            attempt["id"],
            created_by_handle="operator",
            result_store=self.results,
            candidate_store=self.candidate_store,
        )
        return self.database.create_gate_policy(
            GatePolicyManifest.bind(
                candidate, default_branch="main", policy=self.policy_spec()
            ),
            created_by=self.user["id"],
        )

    def test_removal_and_validation_changes_are_separate_from_target_drift(self):
        def edit(folder):
            (folder / "file.txt").unlink()
            (folder / "tests").mkdir()
            (folder / "tests" / "test_changed.py").write_text("assert 1 == 1\n")
            (folder / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
            (folder / "README.md").write_text("A note\n")

        policy = self.custom(edit)
        source = ProjectSource(
            self.root, self.database, "project", repository=self.repository
        )
        source.decide(source.a)
        source.decide(source.b)
        report = self.control.candidate_comparison(policy["id"])
        self.assertTrue(report["complete"], report)
        self.assertEqual(report["base_revision"], source.a)
        self.assertEqual(report["head_revision"], policy["head_revision"])
        self.assertEqual(report["tree_revision"], policy["tree_revision"])
        self.assertEqual(report["target"]["admitted_baseline"]["head"], source.b)
        self.assertIn("project_baseline", report["target"]["stale_reasons"])
        self.assertIn("-before\n", report["untrusted_patch"])
        self.assertIn("+assert 1 == 1", report["untrusted_patch"])
        self.assertEqual(
            report["validation_paths"], ["pyproject.toml", "tests/test_changed.py"]
        )
        self.assertEqual(report["candidate_id"], policy["candidate_id"])
        readiness = self.database.gate_readiness(policy["id"])
        self.assertEqual(
            {g["name"]: g["kind"] for g in readiness["gates"]},
            {
                "independent-review": "independent_review",
                "validation:unit": "local_validation",
            },
        )
        (check,) = report["candidate_checks"]
        self.assertEqual(check["kind"], "local_validation")
        self.assertEqual(check["name"], "validation:unit")
        self.assertEqual(check["state"], "pending")
        self.assertIsNone(check["evidence_id"])
        self.assertEqual(report["independent_checks"], "not_supplied")
        self.assertEqual(self.database.list_gate_evidence(policy["id"]), [])
        self.assertNotIn(str(self.repository), json.dumps(report))
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(
                ["--db", str(self.database.path), "gate", "diff", policy["id"]]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue()), report)

    def test_gateway_shows_only_the_assigned_candidate_and_a_way_to_request_evidence(
        self,
    ):
        policy = self.create_policy()
        run = self.control.create_review_run(
            policy["id"],
            profile_name="Reviewer",
            requested_by_handle="operator",
            expected_policy_revision=policy["policy_revision"],
        )
        gateway = RunGateway(
            self.control,
            run["id"],
            capabilities=["run.describe", "interaction.open"],
            credential_names=[],
        )

        def describe(payload):
            return gateway.handle(
                dict(
                    version=1,
                    request_id="test-compare",
                    operation="run.describe",
                    payload=payload,
                )
            )

        self.assertFalse(describe({"policy_id": "other"})["ok"])
        reply = describe({})
        self.assertTrue(reply["ok"], reply)
        diff = reply["result"]["review_assignment"]["candidate_diff"]
        self.assertIn("-before\n+after\n", diff["untrusted_patch"])
        self.assertTrue(diff["complete"])
        self.assertEqual(diff["policy_id"], policy["id"])
        shutil.rmtree(self.candidate_store.root)
        missing = describe({})["result"]["review_assignment"]["candidate_diff"]
        self.assertFalse(missing["complete"])
        self.assertIsNone(missing["untrusted_patch"])
        self.assertEqual(missing["reason"], "unavailable")
        self.assertIsNone(missing["paths"])
        self.assertIsNone(missing["validation_paths"])
        self.assertEqual(missing["request_evidence"]["operation"], "interaction.open")
        self.assertEqual(missing["request_evidence"]["kind"], "question")
        gateway = RunGateway(
            self.control, run["id"], capabilities=["run.describe"], credential_names=[]
        )
        restricted = describe({})["result"]["review_assignment"]["candidate_diff"]
        self.assertEqual(restricted["request_evidence"], {"channel": "coordinator"})

    def test_binary_patch_is_incomplete_and_preserves_validation_paths(self):
        policy = self.custom(lambda p: (p / "test_probe.py").write_bytes(b"\x00raw"))
        report = self.control.candidate_comparison(policy["id"])
        self.assertFalse(report["complete"])
        self.assertEqual(report["reason"], "binary")
        self.assertEqual(report["validation_paths"], ["test_probe.py"])
        self.assertNotIn("raw", report["untrusted_patch"] or "")

    def test_oversize_patch_preserves_metadata_and_does_not_issue_evidence(self):
        policy = self.custom(lambda p: (p / "Makefile").write_text("x" * 150000))
        report = self.control.candidate_comparison(policy["id"])
        self.assertFalse(report["complete"])
        self.assertEqual(report["reason"], "exceeds_budget")
        self.assertEqual(report["validation_paths"], ["Makefile"])
        self.assertIsNone(report["untrusted_patch"])
        self.assertEqual(self.database.list_gate_evidence(policy["id"]), [])
        self.assertFalse(self.database.gate_readiness(policy["id"])["ready"])

    def test_unknown_target_is_labeled_while_the_pinned_diff_remains_readable(self):
        policy = self.create_policy()
        source = ProjectSource(
            self.root, self.database, "project", repository=self.repository
        )
        source.decide(source.a)
        source.observe(source.b)
        shutil.rmtree(source.source)
        observed = self.control.observe_project(
            "project", source=source.source, baseline=source.a
        )
        self.assertEqual(observed["classification"], "unknown")
        report = self.control.candidate_comparison(policy["id"])
        self.assertTrue(report["complete"])
        target = report["target"]
        self.assertEqual(target["admitted_baseline"]["head"], source.a)
        self.assertEqual(target["observation"]["classification"], "unknown")
        self.assertEqual(target["observation"]["previous_remote"]["head"], source.b)
        self.assertEqual(target["observation"]["sequence"], observed["sequence"])
        view = self.control.control_room_snapshot()
        self.assertEqual(view["projects"][0]["observation"], target["observation"])
        self.assertEqual(
            view["projects"][0]["admitted_baseline"], target["admitted_baseline"]
        )

    def test_validation_hints_include_test_directories_and_build_configuration(self):
        from magic_glass_box.baseline_delta import validation_path

        for path in (
            "test/contract",
            "lib/tests/a",
            "spec/examples",
            "web/__tests__/test.js",
            ".github/workflows/python.yml",
            ".github/actions/ci/action.yml",
            "pipelines/.GitLab-ci.yml",
            "bitbucket-pipelines.yml",
            "azure-pipelines.yml",
            "testsuite/Conftest.py",
            "pytest.ini",
            "Dockerfile.build",
            "test_api.py",
            "unit_test.py",
            "logic.test.ts",
            "logic.test.js",
            "logic.spec.js",
            "logic.spec.ts",
            "tox.ini",
            "pyproject.toml",
            "setup.cfg",
            "Makefile",
            "noxfile.py",
            "package.json",
            "uv.lock",
            ".coveragerc",
            "requirements-development.lock",
            "go.mod",
            "Cargo.toml",
        ):
            with self.subTest(path=path):
                self.assertTrue(validation_path(path))
        for path in (
            "contest/module.py",
            "maintest_api.py",
            "a.test.js.old",
            "setup.cfg.txt",
        ):
            with self.subTest(path=path):
                self.assertFalse(validation_path(path))

    def test_rejects_wrong_tree_and_non_utf8_contents_without_fabricating_a_patch(self):
        from magic_glass_box.baseline_delta import candidate_patch
        from magic_glass_box.workspace import GitSnapshotter

        policy = self.custom(lambda path: (path / "test_bad.py").write_bytes(b"\xff"))
        view = self.control.candidate_comparison(policy["id"])
        self.assertFalse(view["complete"])
        self.assertIsNone(view["untrusted_patch"])
        self.assertEqual(view["validation_paths"], ["test_bad.py"])
        repo = self.candidate_store.repository_path(
            policy["project_id"], policy["object_format"]
        )
        wrong = candidate_patch(
            GitSnapshotter(),
            repo,
            base=self.base,
            head=policy["head_revision"],
            tree=self.base,
        )
        self.assertFalse(wrong["complete"])
        self.assertIsNone(wrong["paths"])
        self.assertIsNone(wrong["untrusted_patch"])

    def test_comparison_uses_the_configured_git_executable_and_time_limit(self):
        from unittest.mock import patch

        from magic_glass_box.candidates import GitCandidateStore
        from magic_glass_box.workspace import GitSnapshotter

        policy = self.create_policy()
        binary = self.root / "git"
        binary.symlink_to(self.git_binary)
        store = GitCandidateStore(self.candidate_store.root, binary=binary, timeout=11)
        with patch(
            "magic_glass_box.service.GitSnapshotter", wraps=GitSnapshotter
        ) as git:
            report = self.control.candidate_comparison(
                policy["id"], candidate_store=store
            )
        self.assertTrue(report["complete"], report)
        git.assert_called_once_with(binary=binary, timeout=11)

    def test_missing_patch_header_does_not_claim_complete_coverage(self):
        from unittest.mock import patch

        from magic_glass_box.workspace import GitSnapshotter

        policy = self.create_policy()
        real_run = GitSnapshotter._run

        def without_patch(git, args, **kwargs):
            if "--patch" in args:
                return b""
            return real_run(git, args, **kwargs)

        with patch.object(GitSnapshotter, "_run", without_patch):
            result = self.control.candidate_comparison(policy["id"])
        self.assertTrue(result["paths"])
        self.assertFalse(result["complete"])
        self.assertIsNone(result["untrusted_patch"])
        self.assertEqual(result["request_evidence"]["kind"], "question")


class PinnedPatchTests(unittest.TestCase):
    def test_gitlink_change_is_explicitly_incomplete(self):
        from magic_glass_box.baseline_delta import candidate_patch
        from magic_glass_box.workspace import GitSnapshotter
        from tests.test_baseline import BaselineFixture

        f = BaselineFixture()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.tree = f.git(
            "mktree", "-z", data=f"160000 commit {f.base}\tvendor\0".encode()
        )
        head = f.commit("reference dependency", f.base)
        r = candidate_patch(
            GitSnapshotter(), f.source, base=f.base, head=head, tree=f.tree
        )
        self.assertFalse(r["complete"])
        self.assertEqual(r["reason"], "submodule")
        self.assertIsNone(r["untrusted_patch"])
        self.assertEqual(r["paths"][0]["after"]["mode"], "160000")

    def test_sha256_removal_has_exact_paths_and_one_bounded_git_deadline(self):
        import time
        from unittest.mock import patch

        from magic_glass_box.baseline_delta import candidate_patch
        from magic_glass_box.workspace import GitSnapshotter
        from tests.test_baseline_delta import DeltaTests

        source = DeltaTests()
        self.addCleanup(source.doCleanups)
        source.setUp()
        source.source = source.root / "sha256.git"
        source.git("init", "--bare", "--object-format=sha256", str(source.source))
        base = source.revision({"test_old.py": b"assert original\n"})
        head = source.revision({"test_new.py": b"assert original\n"}, base.head)
        git = GitSnapshotter(timeout=10)
        before = time.monotonic()
        with patch.object(git, "_run", wraps=git._run) as run:
            result = candidate_patch(
                git, source.source, base=base.head, head=head.head, tree=head.tree
            )
        after = time.monotonic()
        self.assertTrue(result["complete"], result)
        self.assertIsNone(result["request_evidence"])
        self.assertIsNone(result["reason"])
        self.assertEqual(result["base_tree"], base.tree)
        self.assertEqual(
            [(p["path"], p["status"]) for p in result["paths"]],
            [("test_new.py", "A"), ("test_old.py", "D")],
        )
        self.assertIn("-assert original\n", result["untrusted_patch"])
        self.assertIn(result["paths"][1]["before"]["oid"], result["untrusted_patch"])
        deadlines = {call.kwargs.get("deadline") for call in run.call_args_list}
        self.assertNotIn(None, deadlines)
        (deadline,) = deadlines
        self.assertLessEqual(before + git.timeout, deadline)
        self.assertLessEqual(deadline, after + git.timeout)
        diffs = [call for call in run.call_args_list if "diff-tree" in call.args[0]]
        self.assertEqual(len(diffs), 2)
        for call in diffs:
            args = call.args[0]
            self.assertEqual(call.kwargs["limit"], 128 * 1024)
            for option in ("--no-ext-diff", "--no-textconv", "--no-renames", "-r"):
                self.assertIn(option, args)
            self.assertIn(base.tree, args)
            self.assertIn(head.tree, args)
