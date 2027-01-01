"""M21D offline proof. Only the fixed two-file fixture may be replayed."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import subprocess
import tempfile
from pathlib import Path

from magic_glass_box.domain import AgentProfileSpec, NetworkMode, WorkspaceMode
from magic_glass_box.executor import (
    DockerCLI,
    DockerExecutor,
    SandboxRequest,
    SandboxResult,
)
from magic_glass_box.gates import IMAGE_ID_RE
from magic_glass_box.runtime import RuntimeLaunch
from magic_glass_box.workspace import GitSnapshotter

COMMAND = (
    "python",
    "-B",
    "-c",
    "import sys, unittest, test_contract; "
    "result=unittest.TextTestRunner(stream=sys.stdout).run("
    "test_contract.Contract('test_contract')); "
    "sys.exit(int(not result.wasSuccessful()))",
)
TEST = """import unittest
from library import contract


class Contract(unittest.TestCase):
    def test_contract(self):
        self.assertEqual(contract(), {expected!r})
"""


def classify(result: SandboxResult, image: str) -> str:
    if result.image_id != image:
        raise RuntimeError("validation image changed")
    output = result.stdout.strip()
    if "Ran 1 test in " in output:
        if result.exit_code == 0 and output.endswith("\nOK"):
            return "passed"
        if (
            result.exit_code == 1
            and "FAIL: test_contract (test_contract.Contract.test_contract)" in output
            and "AssertionError: 'v2' != 'v1'" in output
            and output.endswith("FAILED (failures=1)")
        ):
            return "changed_expectation"
    return "missing_or_incompatible"


def exercise(root: Path, image: str) -> dict:
    snapshotter = GitSnapshotter()
    executor = DockerExecutor(DockerCLI(run_timeout=60))
    profile = AgentProfileSpec.create(
        image=image,
        command=COMMAND,
        workspace_mode=WorkspaceMode.READ_ONLY.value,
        network_mode=NetworkMode.NONE.value,
    )
    repo = root / "fixture"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(  # noqa: S603 - fixed fixture commands in a disposable repository
            [str(snapshotter.binary), *args],
            cwd=repo,
            env={"PATH": os.defpath, "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            text=True,
            timeout=20,
        ).stdout.strip()

    def revision(version: str) -> dict:
        (repo / "library.py").write_text(f"def contract():\n    return {version!r}\n")
        (repo / "test_contract.py").write_text(TEST.format(expected=version))
        git("add", "--", "library.py", "test_contract.py")
        git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            version,
        )
        return {
            "head": git("rev-parse", "HEAD"),
            "tree": git("rev-parse", "HEAD^{tree}"),
        }

    git("init", "--quiet", "--initial-branch=main")
    base = revision("v1")
    candidate = revision("v2")
    checks = {}
    for label, code, tests in (
        ("base_control", base, base),
        ("candidate", candidate, candidate),
        ("independent", candidate, base),
    ):
        workspace = root / label
        workspace.mkdir()
        snapshotter.snapshot(repo, code["head"], workspace)
        test = workspace / "test_contract.py"
        if code != tests:
            # The only compatible substitution is the known standalone fixture.
            # No operator-provided paths, commands, repositories or overlay rules.
            test.write_bytes((root / "base_control" / test.name).read_bytes())
        request = SandboxRequest(
            run_id="run_" + secrets.token_hex(16),
            profile=profile,
            workspace=workspace,
            launch=RuntimeLaunch(COMMAND),
            validation_tmpfs=True,
        )
        result = executor.execute(request)
        checks[label] = {
            "code": code,
            "checks": tests,
            "code_sha256": hashlib.sha256(
                (workspace / "library.py").read_bytes()
            ).hexdigest(),
            "test_sha256": hashlib.sha256(test.read_bytes()).hexdigest(),
            "run_id": request.run_id,
            "outcome": classify(result, image),
            "exit_code": result.exit_code,
            "output_sha256": hashlib.sha256(result.stdout.encode()).hexdigest(),
            "output": result.stdout,
        }
    return {
        "image_id": image,
        "command": COMMAND,
        "network": profile.network_mode.value,
        "workspace": profile.workspace_mode.value,
        "results": checks,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--image-id",
        required=True,
        help="Local sha256 ID of the Python validation image",
    )
    args = parser.parse_args()
    if not IMAGE_ID_RE.fullmatch(args.image_id):
        parser.error("provide an exact image ID")
    with tempfile.TemporaryDirectory(prefix="mgb-review-proof-") as scratch:
        report = exercise(Path(scratch), args.image_id)
    print(json.dumps(report, indent=2))
    results = report["results"]
    return int(
        not (
            results["base_control"]["outcome"] == "passed"
            and results["candidate"]["outcome"] == "passed"
            and results["independent"]["outcome"] == "changed_expectation"
            and results["independent"]["test_sha256"]
            == results["base_control"]["test_sha256"]
            and results["independent"]["code_sha256"]
            == results["candidate"]["code_sha256"]
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
