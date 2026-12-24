from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

# LibCST and our development lock select PyYAML-ft on Python 3.13.
try:
    import yaml_ft as yaml
except ModuleNotFoundError:
    import yaml

ROOT = Path(__file__).resolve().parents[1]
CHECKER = ROOT / "scripts" / "check_mutation_score.py"
MAKEFILE = ROOT / "Makefile"
MUTMUT_RUNNER = ROOT / "scripts" / "run_mutmut.py"
QUALITY_WORKFLOW = ROOT / ".github" / "workflows" / "quality.yml"
PYPROJECT = ROOT / "pyproject.toml"
PANOPTICON = ROOT / "panopticon.yml"
DEVELOPMENT_LOCK = ROOT / "requirements-development.lock"
RUNTIME_DOCKERFILE = ROOT / "docker" / "runtime-proof.Dockerfile"
DOCKERIGNORE = ROOT / ".dockerignore"
INFERENCE_CONNECTORS = ROOT / "docs" / "inference-connectors.md"
M20B_MUTATION_ATTESTATIONS = ROOT / "attestations" / "mutation"

# The M20B mutation gate, written out once. The Makefile must name exactly these
# source files and exactly these Mutmut target patterns: adding or removing one
# there without changing it here fails the gate-definition tests below.
WORK_PLANNING_EXECUTION_MUTATION_SCOPE = (
    "src/magic_glass_box/planning_director.py",
    "src/magic_glass_box/gateway.py",
    "src/magic_glass_box/storage/queries.py",
    "src/magic_glass_box/storage/runs.py",
    "src/magic_glass_box/storage/supervision.py",
    "src/magic_glass_box/storage/work_planning.py",
    "src/magic_glass_box/supervision.py",
)
WORK_PLANNING_EXECUTION_MUTATION_TARGETS = (
    "magic_glass_box.planning_director.*",
    "magic_glass_box.gateway.xǁRunGatewayǁ_describe__mutmut_*",
    "magic_glass_box.gateway.xǁRunGatewayǁ_submit_work_readiness__mutmut_*",
    "magic_glass_box.gateway.xǁRunGatewayǁ_submit_work_plan__mutmut_*",
    "magic_glass_box.storage.queries.xǁQueryStorageǁ_get_run_execution__mutmut_*",
    "magic_glass_box.storage.queries."
    "xǁQueryStorageǁ_planning_assignment_environment__mutmut_*",
    "magic_glass_box.storage.runs.xǁRunStorageǁcreate_run__mutmut_*",
    "magic_glass_box.storage.runs.xǁRunStorageǁ_create_replacement_run__mutmut_*",
    "magic_glass_box.storage.supervision."
    "xǁSupervisionStorageǁenqueue_supervisor_actions__mutmut_*",
    "magic_glass_box.storage.supervision."
    "xǁSupervisionStorageǁ_insert_supervisor_action__mutmut_*",
    "magic_glass_box.storage.work_planning."
    "xǁWorkPlanningStorageǁselect_work_item_for_planning__mutmut_*",
    "magic_glass_box.storage.work_planning."
    "xǁWorkPlanningStorageǁ_planning_gateway_submission_context__mutmut_*",
    "magic_glass_box.storage.work_planning."
    "xǁWorkPlanningStorageǁsubmit_work_readiness__mutmut_*",
    "magic_glass_box.storage.work_planning."
    "xǁWorkPlanningStorageǁsubmit_work_plan__mutmut_*",
    "magic_glass_box.storage.work_planning."
    "xǁWorkPlanningStorageǁ_require_planning_author_binding__mutmut_*",
    "magic_glass_box.storage.work_planning."
    "xǁWorkPlanningStorageǁrecord_work_readiness__mutmut_*",
    "magic_glass_box.storage.work_planning."
    "xǁWorkPlanningStorageǁrecord_work_plan__mutmut_*",
    "magic_glass_box.storage.work_planning."
    "xǁWorkPlanningStorageǁrecord_work_plan_disposition__mutmut_*",
    "magic_glass_box.storage.work_planning."
    "xǁWorkPlanningStorageǁfail_work_planning_selection__mutmut_*",
    "magic_glass_box.storage.work_planning."
    "xǁWorkPlanningStorageǁ_planning_record_failure__mutmut_*",
    "magic_glass_box.storage.work_planning."
    "xǁWorkPlanningStorageǁ_fail_planning_selections_with_exhausted_actions__mutmut_*",
    "magic_glass_box.storage.work_planning."
    "xǁWorkPlanningStorageǁopen_work_planning_ruling_if_required__mutmut_*",
    "magic_glass_box.storage.work_planning."
    "xǁWorkPlanningStorageǁresolve_work_planning_ruling__mutmut_*",
    "magic_glass_box.storage.work_planning."
    "xǁWorkPlanningStorageǁ_planning_selection_record__mutmut_*",
    "magic_glass_box.supervision.xǁSupervisorǁtick__mutmut_*",
    "magic_glass_box.supervision.xǁSupervisorǁ_run_action__mutmut_*",
    "magic_glass_box.supervision.xǁSupervisorǁ_action_is_obsolete__mutmut_*",
)

# Mutmut 3.8.1's exit-code vocabulary as the scoped exporter must report it. Only
# pytest's "tests failed" (1) and "internal error" (3) exit codes mean a kill.
MUTMUT_OUTCOME_BY_EXIT_CODE = {
    0: "survived",
    1: "killed",
    2: "check_was_interrupted_by_user",
    3: "killed",
    5: "no_tests",
    24: "timeout",
    33: "no_tests",
    34: "skipped",
    35: "suspicious",
    36: "timeout",
    37: "caught_by_type_check",
    152: "timeout",
    255: "timeout",
    -24: "timeout",
    -11: "segfault",
    -9: "segfault",
    None: "not_checked",
}


class WorkflowLoader(yaml.BaseLoader):
    """Read mappings, lists and text only. Keep 'on' and expressions literal."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise AssertionError(
                "required jobs must propagate every failure: duplicate YAML key"
            )
        return mapping


def assert_required_quality_aggregator(workflow: str) -> str:
    """Check the reviewed execution path and return its actual aggregate script."""

    loader = WorkflowLoader(workflow)
    try:
        document = loader.get_single_data()
    finally:
        loader.dispose()

    jobs = document.get("jobs", {})
    if not {"quality", "checks"} <= set(jobs):
        raise AssertionError("quality must be a dedicated aggregate job")
    aggregate = jobs["quality"]
    if aggregate.get("if") != "${{ always() }}":
        raise AssertionError("quality aggregate must run after every dependency result")
    needs = aggregate.get("needs")
    if not isinstance(needs, list) or set(needs) != set(jobs) - {"quality"}:
        raise AssertionError("quality aggregate must depend on every other job")

    # This is a contract for this repository's jobs, not an expression evaluator.
    # Any new condition, shell, environment or default needs explicit review.
    failure = "required jobs must propagate every failure"
    if (
        document.get("on") != {"pull_request": "", "push": {"branches": ["main"]}}
        or document.get("permissions") != {"contents": "read"}
        or set(document) - {"name", "on", "permissions", "concurrency", "jobs"}
    ):
        raise AssertionError(failure)
    for name, job in jobs.items():
        allowed = {"name", "runs-on", "timeout-minutes", "steps"}
        if name == "quality":
            allowed.update({"if", "needs", "env"})
        if set(job) - allowed or job.get("name", name) != name:
            raise AssertionError(failure)
        for step in job["steps"]:
            step_keys = {"name", "uses", "with"} if "uses" in step else {"name", "run"}
            if name == "quality":
                step_keys = {"name", "shell", "run"}
            if set(step) - step_keys:
                raise AssertionError(failure)

    steps = jobs["checks"]["steps"]
    if len(steps) != 4:
        raise AssertionError(failure)
    checkout, setup, install, make = steps
    if (
        not re.fullmatch(r"actions/checkout@[0-9a-f]{40}", checkout.get("uses", ""))
        or "with" in checkout
        or not re.fullmatch(r"actions/setup-python@[0-9a-f]{40}", setup.get("uses", ""))
        or setup.get("with")
        != {
            "python-version": "3.13",
            "cache": "pip",
            "cache-dependency-path": "requirements-development.lock",
        }
        or install.get("run")
        != "python -m pip install --require-hashes -r requirements-development.lock"
        or make.get("run") != "make quality PYTHON=python"
    ):
        raise AssertionError(failure)

    if (
        aggregate.get("env") != {"MGB_REQUIRED_JOB_RESULTS": "${{ toJSON(needs) }}"}
        or len(aggregate["steps"]) != 1
        or aggregate["steps"][0].get("shell") != "bash"
    ):
        raise AssertionError(failure)
    script = aggregate["steps"][0].get("run", "")
    # The only shell command is the literal Python heredoc. An environment-
    # dependent early exit must fail even if its variable is absent locally.
    lines = script.splitlines()
    if (
        not lines
        or lines[0] != "python3 - <<'PY'"
        or lines[-1] != "PY"
        or lines.count("PY") != 1
    ):
        raise AssertionError(failure)
    body = ast.parse("\n".join(lines[1:-1]))
    # The reviewed Python program reads exactly one input from the runner.
    os_refs = [
        node
        for node in ast.walk(body)
        if isinstance(node, ast.Name) and node.id == "os"
    ]
    if len(os_refs) != 1 or not any(
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Attribute)
        and node.value.value is os_refs[0]
        and node.value.attr == "environ"
        and isinstance(node.slice, ast.Constant)
        and node.slice.value == "MGB_REQUIRED_JOB_RESULTS"
        for node in ast.walk(body)
    ):
        raise AssertionError(failure)
    return script


def read_m20b_mutation_attestations(directory: Path) -> dict[int, dict[str, object]]:
    parsed = {}
    for path in directory.glob("m20b-pinned-planner-execution-v*.json"):
        match = re.fullmatch(
            r"m20b-pinned-planner-execution-v([1-9][0-9]*)\.json", path.name
        )
        if match is None:
            raise AssertionError(f"invalid M20B attestation filename: {path.name}")
        parsed[int(match.group(1))] = json.loads(path.read_text(encoding="utf-8"))
    if not parsed:
        raise AssertionError("no tracked M20B mutation attestations found")
    return parsed


def assert_m20b_mutation_attestations(
    attestations: dict[int, dict[str, object]],
    *,
    current_input_count: int,
    current_input_sha256: str,
) -> None:
    """Validate the current M20B evidence chain."""

    if not attestations:
        raise AssertionError("M20B mutation evidence must not be empty")
    versions = sorted(attestations)
    if versions[0] != 1 or any(
        right != left + 1 for left, right in zip(versions, versions[1:], strict=False)
    ):
        raise AssertionError("M20B mutation attestations must be contiguous")
    for left, right in zip(versions, versions[1:], strict=False):
        if "next_campaign_pending" in attestations[left]:
            raise AssertionError("only the latest M20B evidence may be pending")
        link = attestations[left].get("superseded_by_version")
        if type(link) is not int or link != right:
            raise AssertionError("M20B mutation evidence chain is broken")

    latest_version = versions[-1]
    latest = attestations[latest_version]
    latest_gate = latest.get("roadmap_gate")
    if not isinstance(latest_gate, dict):
        raise AssertionError("M20B mutation evidence must state the roadmap gate")
    satisfied_versions: list[int] = []
    for version in versions:
        gate = attestations[version].get("roadmap_gate")
        if not isinstance(gate, dict) or not isinstance(gate.get("satisfied"), bool):
            raise AssertionError("M20B mutation evidence must state satisfaction")
        if gate["satisfied"]:
            satisfied_versions.append(version)
        elif gate.get("status") != "invalidated_by_later_campaign_input_changes":
            raise AssertionError("unsatisfied M20B evidence must name invalidation")

    successor = latest.get("superseded_by_version")
    pending = latest.get("next_campaign_pending")
    if "superseded_by_version" in latest:
        if (
            type(successor) is not int
            or successor != latest_version + 1
            or pending is not True
            or satisfied_versions
        ):
            raise AssertionError("pending M20B evidence must name its next version")
        return
    if "next_campaign_pending" in latest or satisfied_versions != [latest_version]:
        raise AssertionError("the latest M20B mutation evidence must be current")
    if latest_gate.get("status") != "satisfied_by_exact_head_campaign":
        raise AssertionError("current M20B evidence must satisfy the exact-head gate")

    campaign_commit = latest.get("campaign_commit")
    if (
        not isinstance(campaign_commit, str)
        or re.fullmatch(r"[0-9a-f]{40}", campaign_commit) is None
    ):
        raise AssertionError("current M20B evidence must name an exact commit")
    inputs = latest.get("campaign_inputs")
    if not isinstance(inputs, dict):
        raise AssertionError("current M20B evidence must describe its inputs")
    count = inputs.get("file_count")
    if type(count) is not int or count != current_input_count:
        raise AssertionError("current M20B evidence input count is stale")
    if inputs.get("record_sha256") != current_input_sha256:
        raise AssertionError("current M20B evidence input digest is stale")
    changed = inputs.get("changed_from_campaign_commit")
    if type(changed) is not int or changed != 0:
        raise AssertionError("current M20B evidence has changed inputs")
    missing = inputs.get("missing_from_campaign_commit")
    if type(missing) is not int or missing != 0:
        raise AssertionError("current M20B evidence has missing inputs")

    timing = latest.get("campaign_timing")
    exit_code = timing.get("exit_code") if isinstance(timing, dict) else None
    if type(exit_code) is not int or exit_code != 0:
        raise AssertionError("current M20B campaign must exit successfully")
    result = latest.get("result")
    if not isinstance(result, dict):
        raise AssertionError("current M20B evidence must contain results")
    counts = [result.get(name) for name in ("killed", "survived", "other_outcomes")]
    if not all(type(value) is int and value >= 0 for value in counts):
        raise AssertionError("current M20B outcome counts must be non-negative")
    killed, survived, other = counts
    total = result.get("total")
    if type(total) is not int or total <= 0 or total != killed + survived + other:
        raise AssertionError("current M20B outcome totals are inconsistent")
    generated = result.get("generated")
    if type(generated) is not int or generated < total:
        raise AssertionError("current M20B generated count is inconsistent")
    if other != 0:
        raise AssertionError("current M20B campaign has incomplete outcomes")
    score = result.get("score_percent")
    required = result.get("required_percent")
    if score != f"{100 * killed / total:.2f}":
        raise AssertionError("current M20B mutation score is inconsistent")
    # The campaign cannot set its own policy. Compare the unrounded ratio.
    if required != "80.00":
        raise AssertionError("current M20B mutation floor is invalid")
    if 100 * killed < 80 * total:
        raise AssertionError("current M20B mutation score is below its floor")
    for field in (
        "campaign_log_sha256",
        "artifact_inventory_sha256",
    ):
        digest = latest.get(field)
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise AssertionError(f"current M20B evidence has invalid {field}")
    stats_digest = result.get("stats_sha256")
    if (
        not isinstance(stats_digest, str)
        or re.fullmatch(r"[0-9a-f]{64}", stats_digest) is None
    ):
        raise AssertionError("current M20B evidence has an invalid statistics digest")


def tracked_mutation_campaign_inputs() -> dict[str, str]:
    """Return the current tracked inputs using Mutmut 3.8.1's copy roots."""

    configuration = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    roots = {
        str(value).rstrip("/")
        for value in (
            *configuration["tool"]["mutmut"]["source_paths"],
            *configuration["tool"]["mutmut"]["also_copy"],
            "pyproject.toml",
            "uv.lock",
        )
    }
    git = shutil.which("git")
    if git is None:
        raise AssertionError("Git is required to enumerate tracked campaign inputs")
    tracked = (
        subprocess.run(  # noqa: S603 - fixed git inspection
            [git, "ls-files", "-z"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            timeout=30,
        )
        .stdout.decode("utf-8")
        .split("\0")
    )
    selected = sorted(
        name
        for name in tracked
        if name
        and any(name == root or name.startswith(root + "/") for root in roots)
        and "__pycache__" not in Path(name).parts
        and Path(name).name != ".DS_Store"
    )
    return {
        name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
        for name in selected
    }


def campaign_input_record_sha256(files: dict[str, str]) -> str:
    payload = json.dumps({"files": files}, indent=2, sort_keys=True) + "\n"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


MUTMUT_OUTCOMES = (
    "caught_by_type_check",
    "check_was_interrupted_by_user",
    "killed",
    "no_tests",
    "not_checked",
    "segfault",
    "skipped",
    "survived",
    "suspicious",
    "timeout",
)


def runtime_campaign_matches(record: dict[str, Any], current_digest: str) -> bool:
    """Verify the published exports even when they describe an older checkout."""
    result = record["result"]
    data = {}
    for key in ("stats", "groups"):
        raw = (ROOT / result[key + "_file"]).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == result[key + "_sha256"]
        data[key] = json.loads(raw)
    stats = data["stats"]
    for key in (*MUTMUT_OUTCOMES, "total"):
        assert (
            stats[key]
            == result[key]
            == sum(group[key] for group in data["groups"].values())
        )
    assert (
        stats["total"]
        == result["selected"]
        == sum(stats[key] for key in MUTMUT_OUTCOMES)
    )
    assert stats["total"] > 0 and stats["killed"] * 100 >= 80 * stats["total"]
    assert stats["not_checked"] == stats["check_was_interrupted_by_user"] == 0
    return record["campaign_inputs"]["record_sha256"] == current_digest


def scoped_stats(**outcomes: int) -> dict[str, int]:
    """The scoped exporter's payload for the given non-zero outcome counts."""
    return {
        **dict.fromkeys(MUTMUT_OUTCOMES, 0),
        **outcomes,
        "total": sum(outcomes.values()),
    }


def load_mutmut_runner() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("mgb_run_mutmut", MUTMUT_RUNNER)
    if spec is None or spec.loader is None:
        raise AssertionError(f"cannot load {MUTMUT_RUNNER}")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    return runner


def makefile_logical_lines() -> list[str]:
    """The Makefile's lines with backslash continuations joined."""
    logical: list[str] = []
    pending = ""
    for line in MAKEFILE.read_text(encoding="utf-8").splitlines():
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        logical.append(pending + line)
        pending = ""
    return logical


def makefile_variable(name: str) -> str:
    """The value of a Makefile variable that must be assigned exactly once."""
    assignments = [
        line
        for line in makefile_logical_lines()
        if re.match(rf"{re.escape(name)}\s*[:+?]?=", line)
    ]
    if len(assignments) != 1:
        raise AssertionError(f"{name} is assigned {len(assignments)} times")
    return assignments[0].partition("=")[2].strip()


def makefile_recipe(target: str) -> tuple[str, tuple[str, ...]]:
    """A Makefile target's prerequisites and its commands, whitespace-normalized."""
    lines = makefile_logical_lines()
    headers = [
        index for index, line in enumerate(lines) if line.startswith(f"{target}:")
    ]
    if len(headers) != 1:
        raise AssertionError(f"{target} is defined {len(headers)} times")
    commands: list[str] = []
    for line in lines[headers[0] + 1 :]:
        if not line.startswith("\t"):
            break
        commands.append(" ".join(line.split()))
    return lines[headers[0]].partition(":")[2].strip(), tuple(commands)


class MutationScoreGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.stats = Path(self.temporary.name) / "stats.json"

    @staticmethod
    def complete_stats(*, killed: int, survived: int) -> dict[str, int]:
        return {
            "check_was_interrupted_by_user": 0,
            "killed": killed,
            "no_tests": 0,
            "segfault": 0,
            "skipped": 0,
            "suspicious": 0,
            "survived": survived,
            "timeout": 0,
            "total": killed + survived,
        }

    def run_checker(
        self, payload: object, *, minimum: str = "80"
    ) -> subprocess.CompletedProcess[str]:
        self.stats.write_text(json.dumps(payload), encoding="utf-8")
        return subprocess.run(  # noqa: S603 - fixed interpreter and local script
            [
                sys.executable,
                str(CHECKER),
                "--stats",
                str(self.stats),
                "--minimum",
                minimum,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_accepts_score_at_floor(self) -> None:
        result = self.run_checker(self.complete_stats(killed=8, survived=2))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("80.00%", result.stdout)

    def test_rejects_score_below_floor(self) -> None:
        result = self.run_checker(self.complete_stats(killed=7, survived=3))
        self.assertEqual(result.returncode, 1)
        self.assertIn("below required 80.00%", result.stderr)

    def test_rejects_malformed_or_empty_stats(self) -> None:
        for payload in (
            {"killed": True, "total": 10},
            {"killed": 0, "total": 0},
            {"killed": 8, "total": 10},
            {
                **self.complete_stats(killed=8, survived=2),
                "total": 11,
            },
        ):
            with self.subTest(payload=payload):
                result = self.run_checker(payload)
                self.assertEqual(result.returncode, 2)
                self.assertIn("invalid mutation stats", result.stderr)

    def test_uses_exact_arithmetic_at_the_percentage_boundary(self) -> None:
        killed = 18_014_398_509_481_984
        result = self.run_checker(
            self.complete_stats(killed=killed, survived=1),
            minimum="100",
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("below required 100.00%", result.stderr)

    def test_makefile_quotes_configurable_python_executable(self) -> None:
        makefile = MAKEFILE.read_text(encoding="utf-8")

        self.assertNotIn("PYTHONPATH=src $(PYTHON)", makefile)
        self.assertNotIn("\n\t$(PYTHON) scripts/check_mutation_score.py", makefile)
        self.assertIn('MUTMUT ?= "$(PYTHON)" scripts/run_mutmut.py', makefile)
        self.assertIn("MUTMUT_RUN_ARGS ?= --max-children 4", makefile)
        self.assertIn("WORK_PLANNING_EXECUTION_MUTATION_WORKERS ?= 2\n", makefile)
        self.assertIn('PYTHONPATH=src "$(PYTHON)"', makefile)
        self.assertIn('\n\t"$(PYTHON)" scripts/check_mutation_score.py', makefile)
        self.assertIn(
            "\n\tPYTHONDONTWRITEBYTECODE=1 $(MUTMUT) run",
            makefile,
        )
        self.assertIn("\n\t$(MUTMUT) export-cicd-stats", makefile)
        self.assertIn("MGB_MUTMUT_ONLY=", makefile)
        self.assertIn("src/magic_glass_box/work_planning.py", makefile)
        self.assertIn("src/magic_glass_box/storage/work_planning.py", makefile)
        self.assertIn(
            "magic_glass_box.gateway.xǁRunGatewayǁ_submit_work_readiness__mutmut_*",
            makefile,
        )
        self.assertIn(
            "magic_glass_box.gateway.xǁRunGatewayǁ_describe__mutmut_*",
            makefile,
        )
        self.assertIn("mutation-work-planning-execution-resume:", makefile)
        self.assertIn("export-scoped-cicd-stats", makefile)
        self.assertIn(
            "magic_glass_box.storage.work_planning."
            "xǁWorkPlanningStorageǁselect_work_item_for_planning__mutmut_*",
            makefile,
        )
        self.assertIn(
            "magic_glass_box.storage.work_planning."
            "xǁWorkPlanningStorageǁrecord_work_readiness__mutmut_*",
            makefile,
        )
        self.assertIn(
            "magic_glass_box.storage.work_planning."
            "xǁWorkPlanningStorageǁrecord_work_plan__mutmut_*",
            makefile,
        )
        self.assertIn(
            "magic_glass_box.storage.supervision."
            "xǁSupervisionStorageǁ_insert_supervisor_action__mutmut_*",
            makefile,
        )
        self.assertIn(
            "magic_glass_box.supervision.xǁSupervisorǁtick__mutmut_*",
            makefile,
        )
        self.assertNotIn(
            "magic_glass_box.gateway.RunGateway._submit_work_readiness",
            makefile,
        )

    def test_github_quality_workflow_uses_the_locked_toolchain_and_make_gate(
        self,
    ) -> None:
        workflow = QUALITY_WORKFLOW.read_text(encoding="utf-8")
        for original, replacement in (
            ('python-version: "3.13"', 'python-version: "3.12"'),
            ('python-version: "3.13"', 'python-version: "3.14"'),
            ("--require-hashes ", ""),
            (
                "cache-dependency-path: requirements-development.lock",
                "cache-dependency-path: other",
            ),
            ("contents: read", "contents: write"),
            ("- main", "- other"),
            ("make quality PYTHON=python", "make lint PYTHON=python"),
        ):
            with self.subTest(original=original):
                changed = workflow.replace(original, replacement)
                self.assertNotEqual(changed, workflow)
                with self.assertRaisesRegex(
                    AssertionError, "must propagate every failure"
                ):
                    assert_required_quality_aggregator(changed)

    def test_github_quality_workflow_has_one_fail_closed_required_check(
        self,
    ) -> None:
        assert_required_quality_aggregator(QUALITY_WORKFLOW.read_text(encoding="utf-8"))

    def test_github_quality_aggregator_rejects_skip_and_dependency_drift(
        self,
    ) -> None:
        workflow = QUALITY_WORKFLOW.read_text(encoding="utf-8")
        with self.assertRaisesRegex(AssertionError, "must run"):
            assert_required_quality_aggregator(
                workflow.replace("if: ${{ always() }}", "if: ${{ false }}")
            )
        with self.assertRaisesRegex(AssertionError, "every other job"):
            assert_required_quality_aggregator(
                workflow
                + "\n  unaggregated_failure:\n"
                + "    runs-on: ubuntu-latest\n"
                + "    steps:\n"
                + "      - run: exit 1\n"
            )

    def test_github_quality_aggregator_propagates_every_terminal_failure(
        self,
    ) -> None:
        workflow = QUALITY_WORKFLOW.read_text(encoding="utf-8")
        script = assert_required_quality_aggregator(workflow)
        bash = shutil.which("bash")
        self.assertIsNotNone(bash)

        def run(results: dict[str, str]) -> subprocess.CompletedProcess[str]:
            environment = {
                # This script runs in the aggregate job, even when the caller
                # of the test is the upstream checks job.
                "PATH": os.environ["PATH"],
                "CI": "true",
                "GITHUB_ACTIONS": "true",
                "GITHUB_JOB": "quality",
                "GITHUB_WORKFLOW": "quality",
                "GITHUB_EVENT_NAME": "pull_request",
                "GITHUB_REF": "refs/pull/123/merge",
                "RUNNER_OS": "Linux",
                "RUNNER_ARCH": "X64",
                "MGB_REQUIRED_JOB_RESULTS": json.dumps(
                    {name: {"result": result} for name, result in results.items()}
                ),
            }
            return subprocess.run(  # noqa: S603 - fixed shell and tracked script
                [bash, "-eu", "-o", "pipefail", "-c", script],
                cwd=ROOT,
                env=environment,
                check=False,
                capture_output=True,
                encoding="utf-8",
                timeout=30,
            )

        for other_jobs in ({}, {"another": "success"}):
            self.assertEqual(run({**other_jobs, "checks": "success"}).returncode, 0)
            for result in ("failure", "skipped", "cancelled"):
                with self.subTest(result=result, other_jobs=other_jobs):
                    failed = run({**other_jobs, "checks": result})
                    self.assertEqual(failed.returncode, 1)
                    self.assertIn("checks", failed.stdout)
                    self.assertIn(result, failed.stdout)

    def test_github_required_jobs_cannot_mask_step_failures(self) -> None:
        workflow = QUALITY_WORKFLOW.read_text(encoding="utf-8")
        make = "        run: make quality PYTHON=python"
        aggregate = "        shell: bash"
        checks = "    name: checks"
        results = "MGB_REQUIRED_JOB_RESULTS: ${{ toJSON(needs) }}"

        def reject(original: str, replacement: str) -> None:
            with self.subTest(original=original, replacement=replacement):
                self.assertEqual(workflow.count(original), 1)
                with self.assertRaisesRegex(
                    AssertionError, "must propagate every failure"
                ):
                    assert_required_quality_aggregator(
                        workflow.replace(original, replacement)
                    )

        for directive in (
            "continue-on-error: true  # keep going",
            "continue-on-error: ${{ true }}",
            "continue-on-error: 'true'",
            "if: ${{ !cancelled() && false }}",
            "shell: bash -c 'exit 0' {0}",
            "env: {MAKEFLAGS: -n}",
            "run: exit 0",  # duplicate key
        ):
            reject(make, f"        {directive}\n{make}")
        for directive in (
            "continue-on-error: true",
            "if: false",
            "if: ${{ always() && false }}",
            "env: {MGB_REQUIRED_JOB_RESULTS: '{}'}",
        ):
            reject(aggregate, f"        {directive}\n{aggregate}")
        for label, guard in (
            ("Enforce formatting", "${{ false }}"),
            ("Require every CI", "false"),
        ):
            reject(f"- name: {label}", f"- if: {guard}\n        name: {label}")

        command = "          python3 - <<'PY'"
        reject(command, '          [ -n "$GITHUB_RUN_ID" ] && exit 0\n' + command)
        reject(command, command.replace("'PY'", "PY"))
        reject("          PY\n", "          PY\n          exit 0\n")
        reject(
            "          import os",
            "          import os\n          if os.getenv('GITHUB_SHA'): exit(0)",
        )
        reject(make, make + " || true")
        reject(make, "        run: |\n          echo 'run: make quality PYTHON=python'")
        reject("  pull_request:", "  # pull_request:")
        reject("    name: quality", "    name: optional")
        reject(results, "MGB_REQUIRED_JOB_RESULTS: '{}' # " + results)
        reject(checks, checks + "\n    continue-on-error: ${{ true }}")
        reject(checks, checks + "\n    if: ${{ false }}")
        reject("jobs:", "defaults:\n  run:\n    shell: bash -c 'exit 0' {0}\njobs:")
        reject(
            checks,
            checks + "\n    defaults:\n      run:\n        shell: bash -c 'exit 0' {0}",
        )
        reject(aggregate, aggregate + " -c 'exit 0' {0}")
        reject(
            "        run: python -m pip",
            "        if: false\n        run: python -m pip",
        )

    def test_github_quality_accepts_equivalent_yaml(self) -> None:
        workflow = QUALITY_WORKFLOW.read_text(encoding="utf-8")
        equivalent = workflow.replace("needs:\n      - checks", "needs: [checks]")
        equivalent = equivalent.replace(
            "run: make quality PYTHON=python",
            "run: 'make quality PYTHON=python' # required",
        )
        self.assertNotEqual(equivalent, workflow)
        self.assertEqual(
            assert_required_quality_aggregator(equivalent),
            assert_required_quality_aggregator(workflow),
        )

    def test_mutation_attestation_contract_rejects_invalid_evidence(self) -> None:
        attestations: dict[int, dict[str, object]] = {
            1: {
                "roadmap_gate": {
                    "satisfied": False,
                    "status": "invalidated_by_later_campaign_input_changes",
                },
                "superseded_by_version": 2,
            },
            2: {
                "campaign_commit": "a" * 40,
                "campaign_inputs": {
                    "file_count": 3,
                    "record_sha256": "b" * 64,
                    "changed_from_campaign_commit": 0,
                    "missing_from_campaign_commit": 0,
                },
                "campaign_timing": {"exit_code": 0},
                "result": {
                    "generated": 11,
                    "killed": 8,
                    "survived": 2,
                    "total": 10,
                    "score_percent": "80.00",
                    "required_percent": "80.00",
                    "other_outcomes": 0,
                    "stats_sha256": "c" * 64,
                },
                "campaign_log_sha256": "d" * 64,
                "artifact_inventory_sha256": "e" * 64,
                "roadmap_gate": {
                    "statement_at_campaign_commit": "test fixture",
                    "satisfied": True,
                    "status": "satisfied_by_exact_head_campaign",
                },
            },
        }

        def verify(chain: dict[int, dict[str, object]]) -> None:
            assert_m20b_mutation_attestations(
                chain, current_input_count=3, current_input_sha256="b" * 64
            )

        previous, current = attestations[1], attestations[2]
        verify(attestations)  # Exactly 80% must pass.
        pending = {**previous, "next_campaign_pending": True}
        verify({1: pending})
        invalid_chains = (
            ("empty", {}, "must not be empty"),
            ("missing first", {2: current}, "contiguous"),
            (
                "gap",
                {1: {**previous, "superseded_by_version": 3}, 3: current},
                "contiguous",
            ),
            (
                "broken link",
                {1: {**previous, "superseded_by_version": 3}, 2: current},
                "chain is broken",
            ),
            (
                "noninteger link",
                {1: {**previous, "superseded_by_version": 2.0}, 2: current},
                "chain is broken",
            ),
            ("missing latest", {1: previous}, "must name its next version"),
            ("pending predecessor", {1: pending, 2: current}, "only the latest"),
            (
                "wrong successor",
                {1: {**pending, "superseded_by_version": 3}},
                "must name its next version",
            ),
            (
                "still satisfied",
                {1: {**pending, "roadmap_gate": current["roadmap_gate"]}},
                "must name its next version",
            ),
            (
                "two satisfied",
                {1: {**current, "superseded_by_version": 2}, 2: current},
                "must be current",
            ),
            (
                "missing invalidation",
                {1: {**previous, "roadmap_gate": {"satisfied": False}}, 2: current},
                "must name invalidation",
            ),
        )
        for name, chain, reason in invalid_chains:
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(AssertionError, reason),
            ):
                verify(chain)

        # Keep the other counts and percentages consistent when probing a
        # single rule. A failure on an unrelated earlier check proves nothing.
        invalid_fields = (
            (None, {"campaign_commit": "g" * 40}, "exact commit"),
            (None, {"campaign_log_sha256": "g" * 64}, "invalid campaign_log"),
            (
                None,
                {"artifact_inventory_sha256": "e" * 63},
                "invalid artifact_inventory",
            ),
            (None, {"next_campaign_pending": True}, "must be current"),
            ("roadmap_gate", {"status": "pending"}, "exact-head gate"),
            ("roadmap_gate", {"status": "unexpected"}, "exact-head gate"),
            ("roadmap_gate", {"status": None}, "exact-head gate"),
            ("roadmap_gate", {"satisfied": 1}, "must state satisfaction"),
            ("campaign_inputs", {"file_count": 2}, "count is stale"),
            ("campaign_inputs", {"file_count": 4}, "count is stale"),
            ("campaign_inputs", {"file_count": 3.0}, "count is stale"),
            (
                "campaign_inputs",
                {"missing_from_campaign_commit": False},
                "missing inputs",
            ),
            (
                "campaign_inputs",
                {"changed_from_campaign_commit": False},
                "changed inputs",
            ),
            ("campaign_inputs", {"record_sha256": "0" * 64}, "digest is stale"),
            ("campaign_inputs", {"changed_from_campaign_commit": -1}, "changed inputs"),
            ("campaign_inputs", {"changed_from_campaign_commit": 1}, "changed inputs"),
            ("campaign_inputs", {"missing_from_campaign_commit": -1}, "missing inputs"),
            ("campaign_inputs", {"missing_from_campaign_commit": 1}, "missing inputs"),
            ("campaign_timing", {"exit_code": -1}, "exit successfully"),
            ("campaign_timing", {"exit_code": 1}, "exit successfully"),
            ("campaign_timing", {"exit_code": False}, "exit successfully"),
            ("result", {"stats_sha256": "x" * 64}, "statistics digest"),
            ("result", {"total": 9}, "totals are inconsistent"),
            ("result", {"total": 10.0}, "totals are inconsistent"),
            ("result", {"total": 11}, "totals are inconsistent"),
            ("result", {"generated": 9}, "generated count"),
            ("result", {"other_outcomes": False}, "outcome counts"),
            ("result", {"killed": -1, "survived": 11}, "outcome counts"),
            ("result", {"survived": 1, "other_outcomes": 1}, "incomplete outcomes"),
            ("result", {"score_percent": "99.00"}, "score is inconsistent"),
            ("result", {"required_percent": "60.00"}, "floor is invalid"),
            (
                "result",
                {"killed": 7, "survived": 3, "score_percent": "70.00"},
                "below its floor",
            ),
            (
                "result",
                {
                    "generated": 11896,
                    "total": 6194,
                    "killed": 4400,
                    "survived": 1794,
                    "score_percent": "71.04",
                    "required_percent": "60.00",
                },
                "floor is invalid",
            ),
            (
                "result",
                {
                    "generated": 100000,
                    "total": 100000,
                    "killed": 79999,
                    "survived": 20001,
                    "score_percent": "80.00",
                },
                "below its floor",
            ),
        )
        for section, change, reason in invalid_fields:
            with self.subTest(section=section, change=change):
                candidate = current.copy()
                if section is None:
                    candidate.update(change)
                else:
                    candidate[section] = {**current[section], **change}
                with self.assertRaisesRegex(AssertionError, reason):
                    verify({1: previous, 2: candidate})

    def test_missing_or_empty_mutation_directory_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            for path in (directory, directory / "absent"):
                with (
                    self.subTest(path=path),
                    self.assertRaisesRegex(AssertionError, "no tracked M20B"),
                ):
                    read_m20b_mutation_attestations(path)

    @unittest.skipIf(
        ROOT.name == "mutants"
        and not (ROOT / ".git").exists()
        and (
            (ROOT / "mgb-campaign-inputs.json").is_file()
            or (ROOT.parent / "tests" / "test_quality_gate.py").is_file()
        ),
        "Mutmut runs a copy of the tests outside the checkout evidence boundary",
    )
    def test_satisfied_mutation_attestation_must_match_current_inputs(self) -> None:
        parsed = read_m20b_mutation_attestations(M20B_MUTATION_ATTESTATIONS)
        inputs = tracked_mutation_campaign_inputs()
        self.assertIn("pyproject.toml", inputs)
        self.assertIn("uv.lock", inputs)
        assert_m20b_mutation_attestations(
            parsed,
            current_input_count=len(inputs),
            current_input_sha256=campaign_input_record_sha256(inputs),
        )

    def test_runtime_attestation_rejects_tampering_and_identifies_stale_inputs(self):
        original = ROOT / "attestations/mutation/m20-5-python-runtime-v1.json"
        if (
            not original.is_file()
            and ROOT.name == "mutants"
            and not (ROOT / ".git").exists()
        ):
            self.skipTest("Mutmut's generated copy omits historical attestations")
        record = json.loads(original.read_bytes())
        digest = record["campaign_inputs"]["record_sha256"]
        self.assertTrue(runtime_campaign_matches(record, digest))
        self.assertFalse(runtime_campaign_matches(record, "0" * 64))
        for key in ("stats_sha256", "groups_sha256", "killed", "total"):
            changed = record | {"result": record["result"] | {key: "altered"}}
            with self.subTest(key=key), self.assertRaises(AssertionError):
                runtime_campaign_matches(changed, "0" * 64)
        current = campaign_input_record_sha256(tracked_mutation_campaign_inputs())
        for path in sorted(original.parent.glob("m20-5-python-runtime-v*.json")):
            with self.subTest(record=path.name):
                if not runtime_campaign_matches(json.loads(path.read_bytes()), current):
                    print(
                        f"{path.stem} is historical. Inputs differ from this checkout.",
                        file=sys.stderr,
                    )

    def test_mutmut_runner_pins_pyjwt_crypto_before_entering_mutmut(self) -> None:
        spec = importlib.util.spec_from_file_location("mgb_run_mutmut", MUTMUT_RUNNER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        events: list[str] = []
        fake_main = types.ModuleType("mutmut.__main__")
        fake_main.cli = lambda: events.append("cli")

        with (
            mock.patch.object(
                runner,
                "_pin_pyjwt_crypto",
                side_effect=lambda: events.append("pin"),
            ),
            mock.patch.object(
                runner,
                "_apply_only_mutate_scope",
                side_effect=lambda: events.append("scope"),
            ),
            mock.patch.dict(sys.modules, {"mutmut.__main__": fake_main}),
            # Mutmut runs this suite in the campaign's own process, so the
            # process arguments are the campaign's and must not be read here.
            mock.patch.object(
                sys, "argv", [str(MUTMUT_RUNNER), "resume-scoped-run", "campaign.*"]
            ),
        ):
            runner.main(["run"])

        self.assertEqual(events, ["pin", "scope", "cli"])

    def test_mutmut_runner_applies_an_explicit_generation_scope(self) -> None:
        spec = importlib.util.spec_from_file_location("mgb_run_mutmut", MUTMUT_RUNNER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        configuration = types.SimpleNamespace(only_mutate=[])
        fake_configuration = types.ModuleType("mutmut.configuration")
        fake_configuration.config = lambda: configuration
        scope = os.pathsep.join(
            (
                "src/magic_glass_box/work_planning.py",
                "src/magic_glass_box/storage/work_planning.py",
            )
        )

        with (
            mock.patch.dict(
                os.environ,
                {"MGB_MUTMUT_ONLY": scope},
            ),
            mock.patch.dict(
                sys.modules,
                {"mutmut.configuration": fake_configuration},
            ),
        ):
            runner._apply_only_mutate_scope()

        self.assertEqual(
            configuration.only_mutate,
            [
                "src/magic_glass_box/work_planning.py",
                "src/magic_glass_box/storage/work_planning.py",
            ],
        )

    def test_mutmut_runner_summarizes_only_selected_mutant_outcomes(self) -> None:
        spec = importlib.util.spec_from_file_location("mgb_run_mutmut", MUTMUT_RUNNER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)

        result = runner._summarize_mutant_exit_codes(
            [1, 3, 0, None, 5, 34, 35, 36, 37, 2, -11]
        )

        self.assertEqual(
            result,
            {
                "check_was_interrupted_by_user": 1,
                "caught_by_type_check": 1,
                "killed": 2,
                "no_tests": 1,
                "not_checked": 1,
                "segfault": 1,
                "skipped": 1,
                "suspicious": 1,
                "survived": 1,
                "timeout": 1,
                "total": 11,
            },
        )

    def test_mutation_score_accepts_complete_scoped_stats(self) -> None:
        payload = {
            **self.complete_stats(killed=8, survived=1),
            "caught_by_type_check": 1,
            "not_checked": 0,
            "total": 10,
        }

        result = self.run_checker(payload)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("80.00%", result.stdout)

    def test_unchecked_mutants_count_against_the_kill_rate(self) -> None:
        # Eight kills are 100% of the mutants that ran, but only 72.73% of the
        # eleven selected: the three that never ran stay in the denominator.
        result = self.run_checker(scoped_stats(killed=8, not_checked=3))

        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stderr,
            "mutation kill rate: 72.73% (8/11); below required 80.00%\n",
        )

    def test_floor_is_a_lower_bound_that_counts_unchecked_mutants_as_not_killed(
        self,
    ) -> None:
        # The checker judges the floor only: a mutant that never ran counts as
        # not killed, like any other outcome that is not a kill. Whether the
        # M20B campaign finished is the resume command's question; it fails
        # while any selected mutant has no result.
        result = self.run_checker(scoped_stats(killed=9, not_checked=1))

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout, "mutation kill rate: 90.00% (9/10); required 80.00%\n"
        )

    def test_mutmut_runner_rejects_an_empty_or_escaping_generation_scope(
        self,
    ) -> None:
        spec = importlib.util.spec_from_file_location("mgb_run_mutmut", MUTMUT_RUNNER)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)

        for scope in ("", "/outside.py", "src/../outside.py", "README.md"):
            with (
                self.subTest(scope=scope),
                mock.patch.dict(
                    os.environ,
                    {"MGB_MUTMUT_ONLY": scope},
                ),
                self.assertRaisesRegex(RuntimeError, "MGB_MUTMUT_ONLY"),
            ):
                runner._apply_only_mutate_scope()

    def test_development_toolchain_excludes_the_vulnerable_pytest_range(
        self,
    ) -> None:
        pyproject = PYPROJECT.read_text(encoding="utf-8")

        self.assertIn('"pytest>=9.0.3,<10"', pyproject)
        self.assertIn('"mutmut==3.8.1"', pyproject)
        self.assertIn('"pip-audit==2.10.1"', pyproject)

    def test_mutation_exclusions_do_not_hide_sql_or_raised_exceptions(self) -> None:
        configuration = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
        patterns = configuration["tool"]["mutmut"]["do_not_mutate_patterns"]

        self.assertEqual(
            patterns,
            [r"^\s*(?:field|subject|help|description|prog)\s*="],
        )
        copied = configuration["tool"]["mutmut"]["also_copy"]
        self.assertIn(".github/", copied)
        self.assertIn(".dockerignore", copied)
        self.assertIn("docs/", copied)

    def test_package_license_uses_spdx_with_a_supported_build_toolchain(self) -> None:
        configuration = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))

        with self.subTest(field="project.license"):
            self.assertEqual(configuration["project"]["license"], "MIT")
        with self.subTest(field="build-system.requires"):
            self.assertEqual(
                configuration["build-system"]["requires"], ["setuptools>=77"]
            )

    def test_package_and_development_tools_use_the_same_python_floor(self) -> None:
        config = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
        lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
        self.assertEqual(config["project"]["requires-python"], ">=3.13")
        self.assertEqual(lock["requires-python"], ">=3.13")
        self.assertEqual(config["tool"]["ruff"]["target-version"], "py313")
        self.assertIn("$(UV) lock --python 3.13", MAKEFILE.read_text(encoding="utf-8"))

    def test_python_image_bases_are_digest_pinned_at_the_support_floor(self) -> None:
        for name in ("m15-remote-proof", "m20-proof", "remote-runner-appliance"):
            with self.subTest(image=name):
                path = ROOT / "docker" / f"{name}.Dockerfile"
                bases = [
                    line
                    for line in path.read_text().splitlines()
                    if line.startswith("FROM ")
                ]
                self.assertEqual(len(bases), 1)
                self.assertRegex(
                    bases[0], r"^FROM python:3[.]13(-[a-z-]+)?@sha256:[a-f0-9]{64}$"
                )

    def test_derived_images_check_the_interpreter_they_inherit(self) -> None:
        for name in ("runtime-proof", "m18-worker", "m18-validation"):
            with self.subTest(image=name):
                path = ROOT / "docker" / f"{name}.Dockerfile"
                dockerfile = path.read_text(encoding="utf-8")
                self.assertIn("sys.version_info[:2] == (3, 13)", dockerfile)
                if name == "runtime-proof":
                    self.assertRegex(
                        dockerfile, r"(?m)^FROM node:[^@ ]+@sha256:[a-f0-9]{64}$"
                    )

    def test_development_lock_is_hashed_and_auditable(self) -> None:
        lock = DEVELOPMENT_LOCK.read_text(encoding="utf-8")

        self.assertRegex(lock, r"(?m)^pytest==9\.[0-9.]+")
        self.assertIn("--hash=sha256:", lock)
        makefile = MAKEFILE.read_text(encoding="utf-8")
        self.assertIn("dependency-audit:", makefile)
        self.assertIn(
            '"$(PYTHON)" -m pip_audit -r requirements-development.lock',
            makefile,
        )

    def test_panopticon_has_a_final_runtime_and_test_catch_all(self) -> None:
        configuration = PANOPTICON.read_text(encoding="utf-8")

        self.assertIn("- src/magic_glass_box/**", configuration)
        self.assertIn("- tests/**", configuration)

    def test_official_code_gates_fail_when_git_is_unavailable(self) -> None:
        makefile = MAKEFILE.read_text(encoding="utf-8")

        self.assertIn(".PHONY: require-git", makefile)
        self.assertIn("test: require-git", makefile)
        self.assertIn("coverage: require-git", makefile)
        self.assertIn("candidate-test: require-git", makefile)
        self.assertIn("gate-test: require-git", makefile)
        self.assertIn("integration-test: require-git", makefile)

    def test_runtime_proof_image_contains_basic_repository_tools(self) -> None:
        dockerfile = RUNTIME_DOCKERFILE.read_text(encoding="utf-8")

        for package in ("git", "make", "patch"):
            with self.subTest(package=package):
                self.assertRegex(dockerfile, rf"(?m)^\s*{package}\s+\\$")
        self.assertIn("/usr/local/bin/apply_patch", dockerfile)

    def test_runtime_proof_image_packages_the_declared_schemas(self) -> None:
        dockerfile = RUNTIME_DOCKERFILE.read_text(encoding="utf-8")
        dockerignore = DOCKERIGNORE.read_text(encoding="utf-8")

        self.assertIn("COPY schemas ./schemas", dockerfile)
        self.assertIn("!schemas/", dockerignore.splitlines())
        self.assertIn("!schemas/*.json", dockerignore.splitlines())

    def test_inference_guide_retains_completed_output_overrun_accounting(self) -> None:
        guide = INFERENCE_CONNECTORS.read_text(encoding="utf-8")

        self.assertNotIn("usage is absent or exceeds the pinned output bound", guide)
        self.assertIn(
            "Provider-reported output-token overruns remain successful",
            guide,
        )
        self.assertIn("honestly accounted paid work", guide)


class MutmutExitCodeTableTests(unittest.TestCase):
    def test_each_recorded_exit_code_is_exported_as_its_own_outcome(self) -> None:
        runner = load_mutmut_runner()

        self.assertEqual(runner._STATUS_BY_EXIT_CODE, MUTMUT_OUTCOME_BY_EXIT_CODE)
        for exit_code, outcome in MUTMUT_OUTCOME_BY_EXIT_CODE.items():
            with self.subTest(exit_code=exit_code):
                self.assertEqual(
                    runner._summarize_mutant_exit_codes([exit_code]),
                    scoped_stats(**{outcome: 1}),
                )

    def test_an_unrecognised_exit_code_is_suspicious_and_never_a_kill(self) -> None:
        runner = load_mutmut_runner()

        for exit_code in (4, 6, 32, 38, 137, 256, -1, -15):
            with self.subTest(exit_code=exit_code):
                self.assertEqual(
                    runner._summarize_mutant_exit_codes([exit_code]),
                    scoped_stats(suspicious=1),
                )

    def test_exit_code_table_is_the_pinned_mutmut_release_table(self) -> None:
        # Mutmut's own table is the source of the exporter's copy. Reading it here
        # makes a change of the pinned release show up as a failure instead of a
        # silent drift. Importing mutmut.stats has no side effects.
        from mutmut.stats import status_by_exit_code

        runner = load_mutmut_runner()

        self.assertEqual(
            {
                exit_code: status.replace(" ", "_")
                for exit_code, status in status_by_exit_code.items()
            },
            runner._STATUS_BY_EXIT_CODE,
        )
        self.assertEqual(status_by_exit_code.default_factory(), "suspicious")


class MutationGateDefinitionTests(unittest.TestCase):
    def test_m20b_gate_selects_exactly_the_reviewed_targets(self) -> None:
        targets = shlex.split(
            makefile_variable("WORK_PLANNING_EXECUTION_MUTATION_TARGETS")
        )

        self.assertEqual(tuple(targets), WORK_PLANNING_EXECUTION_MUTATION_TARGETS)

    def test_m20b_gate_generates_mutants_for_exactly_the_reviewed_files(self) -> None:
        scope = makefile_variable("WORK_PLANNING_EXECUTION_MUTATION_SCOPE").split(":")

        self.assertEqual(tuple(scope), WORK_PLANNING_EXECUTION_MUTATION_SCOPE)

    def test_every_m20b_target_names_a_function_inside_the_generated_files(
        self,
    ) -> None:
        # Mutmut only fails a selection that matches nothing at all, so a target
        # whose function was renamed would otherwise leave the gate silently.
        shape = re.compile(
            r"(?P<module>[a-z_.]+)\."
            r"(?:\*|xǁ(?P<owner>\w+)ǁ(?P<function>\w+)__mutmut_\*)"
        )
        methods = {
            source: [
                (node.name, member.name)
                for node in ast.parse((ROOT / source).read_text(encoding="utf-8")).body
                if isinstance(node, ast.ClassDef)
                for member in node.body
                if isinstance(member, ast.FunctionDef | ast.AsyncFunctionDef)
            ]
            for source in WORK_PLANNING_EXECUTION_MUTATION_SCOPE
        }
        for target in WORK_PLANNING_EXECUTION_MUTATION_TARGETS:
            with self.subTest(target=target):
                match = shape.fullmatch(target)
                self.assertIsNotNone(match)
                source = "src/" + match["module"].replace(".", "/") + ".py"
                self.assertIn(source, methods)
                if match["owner"] is not None:
                    method = (match["owner"], match["function"])
                    self.assertEqual(methods[source].count(method), 1)

    def test_m20b_resume_target_runs_exports_and_checks_one_selection_at_the_floor(
        self,
    ) -> None:
        prerequisites, commands = makefile_recipe(
            "mutation-work-planning-execution-resume"
        )

        self.assertEqual(prerequisites, "require-git")
        self.assertEqual(
            commands,
            (
                "PYTHONDONTWRITEBYTECODE=1 "
                'MGB_MUTMUT_ONLY="$(WORK_PLANNING_EXECUTION_MUTATION_SCOPE)" '
                "$(MUTMUT) resume-scoped-run "
                "--max-children $(WORK_PLANNING_EXECUTION_MUTATION_WORKERS) "
                "$(WORK_PLANNING_EXECUTION_MUTATION_TARGETS)",
                'MGB_MUTMUT_ONLY="$(WORK_PLANNING_EXECUTION_MUTATION_SCOPE)" '
                "$(MUTMUT) export-scoped-cicd-stats "
                "--output mutants/mutmut-cicd-stats.json "
                "$(WORK_PLANNING_EXECUTION_MUTATION_TARGETS)",
                '"$(PYTHON)" scripts/check_mutation_score.py '
                "--stats mutants/mutmut-cicd-stats.json --minimum 80",
            ),
        )

    def test_m20b_clean_target_discards_the_cache_then_runs_the_resume_target(
        self,
    ) -> None:
        prerequisites, commands = makefile_recipe("mutation-work-planning-execution")

        self.assertEqual(prerequisites, "require-git")
        self.assertEqual(
            commands,
            (
                "@if [ -d mutants ]; then find mutants -depth -delete; fi",
                "@find src tests -depth \\( -type d -name __pycache__ "
                "-o -path '*/__pycache__/*' \\) -delete",
                '$(MAKE) PYTHON="$(PYTHON)" mutation-work-planning-execution-resume',
            ),
        )


SCRATCH_ADD = "demo.calc.x_add__mutmut_1"
SCRATCH_SUB = "demo.calc.x_sub__mutmut_1"
SCRATCH_DOUBLE = ("demo.calc.x_double__mutmut_1", "demo.calc.x_double__mutmut_2")
SELECT_ADD = "demo.calc.x_add__mutmut_*"
SELECT_SUB = "demo.calc.x_sub__mutmut_*"
SELECT_DOUBLE = "demo.calc.x_double__mutmut_*"
SCRATCH_FILES = {
    "pyproject.toml": '[tool.mutmut]\nsource_paths = ["src/demo"]\n',
    "src/demo/__init__.py": "",
    # Mutmut 3.8.1 generates one mutant for add, one for sub and two for double.
    "src/demo/calc.py": (
        "def add(left, right):\n"
        "    return left + right\n"
        "\n\n"
        "def sub(left, right):\n"
        "    return left - right\n"
        "\n\n"
        "def double(value):\n"
        "    return value * 2\n"
    ),
    # Each test appends the mutant it is run for, so the log lists exactly the
    # mutants Mutmut executed. Both mutants of double survive double(0) == 0.
    # SCRATCH_CHANGE_INPUT names a project file for a mutant's test to append
    # to: an input that changes while the campaign runs, without timing.
    "tests/test_calc.py": (
        "import os\n"
        "\n"
        "from demo.calc import add, double, sub\n"
        "\n\n"
        "def _record_mutant_execution():\n"
        '    name = os.environ.get("MUTANT_UNDER_TEST", "")\n'
        '    if "__mutmut_" in name:\n'
        '        with open(os.environ["SCRATCH_EXECUTION_LOG"], "a") as log:\n'
        '            log.write(name + "\\n")\n'
        '        changed = os.environ.get("SCRATCH_CHANGE_INPUT")\n'
        "        if changed:\n"
        '            with open(changed, "a") as target:\n'
        '                target.write("# changed while the campaign ran\\n")\n'
        "\n\n"
        "def test_add():\n"
        "    _record_mutant_execution()\n"
        "    assert add(2, 3) == 5\n"
        "\n\n"
        "def test_sub():\n"
        "    _record_mutant_execution()\n"
        "    assert sub(5, 3) == 2\n"
        "\n\n"
        "def test_double_of_zero():\n"
        "    _record_mutant_execution()\n"
        "    assert double(0) == 0\n"
    ),
}
# Variables an enclosing Mutmut campaign or test command exports. The scratch
# campaign must not inherit them.
OUTER_CAMPAIGN_ENVIRONMENT = (
    "MGB_MUTMUT_ONLY",
    "MUTANT_UNDER_TEST",
    "MUTMUT_DEPENDENCY_DEPTH",
    "PY_IGNORE_IMPORTMISMATCH",
    "PYTHONPATH",
)


def write_scratch_project(project: Path) -> None:
    for name, content in SCRATCH_FILES.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def run_mutmut_runner(
    project: Path,
    *arguments: str,
    execution_log: Path,
    change_input: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    environment = {
        name: value
        for name, value in os.environ.items()
        if name not in OUTER_CAMPAIGN_ENVIRONMENT
    }
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONUTF8"] = "1"
    environment["SCRATCH_EXECUTION_LOG"] = str(execution_log)
    if change_input is not None:
        environment["SCRATCH_CHANGE_INPUT"] = str(change_input)
    return subprocess.run(  # noqa: S603 - fixed interpreter and local script
        [sys.executable, str(MUTMUT_RUNNER), *arguments],
        cwd=project,
        env=environment,
        check=False,
        capture_output=True,
        encoding="utf-8",
        timeout=300,
    )


def recorded_exit_codes(project: Path) -> dict[str, int | None]:
    """The exit codes Mutmut has stored for the scratch module's mutants."""
    meta = project / "mutants" / "src" / "demo" / "calc.py.meta"
    return json.loads(meta.read_text(encoding="utf-8"))["exit_code_by_key"]


def campaign_inputs_record(project: Path) -> Path:
    return project / "mutants" / "mgb-campaign-inputs.json"


RESULTS_DO_NOT_DESCRIBE_THE_FILES = (
    "The recorded results do not describe the files on disk; start a clean campaign.\n"
)


class ScopedMutmutCampaignTests(unittest.TestCase):
    """The scoped exporter and the resume command against real Mutmut.

    Both commands lean on Mutmut internals (its selection function, its stored
    exit codes, and its rule that a named mutant is always rerun), so they are
    exercised in a scratch project that Mutmut itself mutates, in a subprocess
    because importing Mutmut's entry module changes the interpreter's
    multiprocessing start method.
    """

    interrupted: Path

    @classmethod
    def setUpClass(cls) -> None:
        shared = tempfile.TemporaryDirectory()
        cls.addClassCleanup(shared.cleanup)
        # An interrupted campaign leaves the finished mutants with their exit
        # codes and every other mutant with null. A new campaign that selects
        # only add produces that state without depending on signal timing.
        cls.interrupted = Path(shared.name) / "interrupted"
        write_scratch_project(cls.interrupted)
        first = run_mutmut_runner(
            cls.interrupted,
            "resume-scoped-run",
            "--max-children",
            "1",
            SELECT_ADD,
            execution_log=Path(shared.name) / "first-run.log",
        )
        if first.returncode != 0:
            raise AssertionError(first.stdout + first.stderr)
        expected = {SCRATCH_ADD: 1, SCRATCH_SUB: None, **dict.fromkeys(SCRATCH_DOUBLE)}
        if recorded_exit_codes(cls.interrupted) != expected:
            raise AssertionError(recorded_exit_codes(cls.interrupted))

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.execution_log = self.directory / "executions.log"

    def interrupted_campaign(self, name: str = "project") -> Path:
        """A private copy of the interrupted campaign, file times preserved."""
        project = self.directory / name
        shutil.copytree(self.interrupted, project)
        return project

    def run_runner(
        self, project: Path, *arguments: str, change_input: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        return run_mutmut_runner(
            project,
            *arguments,
            execution_log=self.execution_log,
            change_input=change_input,
        )

    def executed_mutants(self) -> list[str]:
        if not self.execution_log.exists():
            return []
        return sorted(self.execution_log.read_text(encoding="utf-8").splitlines())

    def test_scoped_export_takes_total_and_outcomes_from_the_same_selection(
        self,
    ) -> None:
        # File-wide, the campaign holds four mutants: one killed, three not run.
        cases = (
            ((SELECT_ADD,), scoped_stats(killed=1)),
            ((SELECT_DOUBLE,), scoped_stats(not_checked=2)),
            ((SELECT_ADD, SELECT_DOUBLE), scoped_stats(killed=1, not_checked=2)),
        )
        for index, (selection, expected) in enumerate(cases):
            with self.subTest(selection=selection):
                output = self.directory / f"export-{index}" / "stats.json"

                result = self.run_runner(
                    self.interrupted,
                    "export-scoped-cicd-stats",
                    "--output",
                    str(output),
                    *selection,
                )

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    json.loads(output.read_text(encoding="utf-8")), expected
                )
                self.assertEqual(
                    result.stdout,
                    f"Saved {expected['total']} selected mutant outcomes to {output}\n",
                )

    def test_scoped_export_replaces_the_previous_stats_file_in_one_step(
        self,
    ) -> None:
        stats = self.directory / "stats"
        stats.mkdir()
        output = stats / "mutmut-cicd-stats.json"
        output.write_text("previous campaign\n", encoding="utf-8")
        # A second name for the previous file stands in for a reader that still
        # has it open: rewriting the file in place would change what it sees.
        previous = stats / "previous.json"
        os.link(output, previous)

        result = self.run_runner(
            self.interrupted,
            "export-scoped-cicd-stats",
            "--output",
            str(output),
            SELECT_ADD,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(previous.read_text(encoding="utf-8"), "previous campaign\n")
        self.assertEqual(
            json.loads(output.read_text(encoding="utf-8")), scoped_stats(killed=1)
        )
        self.assertEqual(
            sorted(path.name for path in stats.iterdir()),
            ["mutmut-cicd-stats.json", "previous.json"],
        )

    def test_resume_runs_only_the_selected_mutants_that_have_no_result(self) -> None:
        project = self.interrupted_campaign()

        result = self.run_runner(
            project,
            "resume-scoped-run",
            "--max-children",
            "1",
            SELECT_ADD,
            SELECT_SUB,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(
            result.stdout.startswith(
                "Resuming the selected campaign: 1 of 2 mutants have no result yet.\n"
            ),
            result.stdout,
        )
        # add keeps the result of the interrupted run and is not executed again;
        # double is outside the selection and is neither run nor given a result.
        self.assertEqual(self.executed_mutants(), [SCRATCH_SUB])
        self.assertEqual(
            recorded_exit_codes(project),
            {SCRATCH_ADD: 1, SCRATCH_SUB: 1, **dict.fromkeys(SCRATCH_DOUBLE)},
        )

    def test_resume_runs_nothing_when_every_selected_mutant_has_a_result(
        self,
    ) -> None:
        project = self.interrupted_campaign()
        meta = project / "mutants" / "src" / "demo" / "calc.py.meta"
        before = meta.read_bytes()

        result = self.run_runner(
            project, "resume-scoped-run", "--max-children", "1", SELECT_ADD
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # Nothing else on standard output: Mutmut was not started at all.
        self.assertEqual(
            result.stdout,
            "All 1 selected mutants already have a result; nothing to run.\n",
        )
        self.assertEqual(self.executed_mutants(), [])
        self.assertEqual(meta.read_bytes(), before)

    def test_resume_starts_an_ordinary_selected_run_when_nothing_was_generated(
        self,
    ) -> None:
        project = self.directory / "project"
        write_scratch_project(project)

        result = self.run_runner(
            project,
            "resume-scoped-run",
            "--max-children",
            "1",
            SELECT_ADD,
            SELECT_DOUBLE,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(
            result.stdout.startswith(
                "No generated mutants match the selection; "
                "starting an ordinary selected run.\n"
            ),
            result.stdout,
        )
        self.assertEqual(
            self.executed_mutants(), sorted([SCRATCH_ADD, *SCRATCH_DOUBLE])
        )
        self.assertEqual(
            recorded_exit_codes(project),
            {SCRATCH_ADD: 1, SCRATCH_SUB: None, **dict.fromkeys(SCRATCH_DOUBLE, 0)},
        )

    def test_a_new_campaign_records_every_file_mutmut_copies_into_it(self) -> None:
        record = json.loads(
            campaign_inputs_record(self.interrupted).read_text(encoding="utf-8")
        )

        # source_paths, and the tests and pyproject.toml Mutmut always copies.
        self.assertEqual(
            record,
            {
                "files": {
                    name: hashlib.sha256(content.encode("utf-8")).hexdigest()
                    for name, content in SCRATCH_FILES.items()
                }
            },
        )

    def test_resume_refuses_results_recorded_before_an_input_changed(self) -> None:
        def edit_selected_function(project: Path) -> None:
            source = project / "src" / "demo" / "calc.py"
            source.write_text(
                SCRATCH_FILES["src/demo/calc.py"].replace(
                    "left + right", "right + left"
                ),
                encoding="utf-8",
            )

        def weaken_a_test(project: Path) -> None:
            test = project / "tests" / "test_calc.py"
            test.write_text(
                SCRATCH_FILES["tests/test_calc.py"].replace(
                    "assert add(2, 3) == 5", "assert add(0, 0) == 0"
                ),
                encoding="utf-8",
            )

        def add_a_test_file(project: Path) -> None:
            (project / "tests" / "test_more.py").write_text(
                "def test_more():\n    assert True\n", encoding="utf-8"
            )

        def remove_a_source_file(project: Path) -> None:
            (project / "src" / "demo" / "__init__.py").unlink()

        cases = (
            (edit_selected_function, "src/demo/calc.py"),
            (weaken_a_test, "tests/test_calc.py"),
            (add_a_test_file, "tests/test_more.py"),
            (remove_a_source_file, "src/demo/__init__.py"),
        )
        for change, changed_path in cases:
            with self.subTest(change=change.__name__):
                project = self.interrupted_campaign(change.__name__)
                change(project)
                meta = project / "mutants" / "src" / "demo" / "calc.py.meta"
                before = meta.read_bytes()

                # Every selected mutant already has a result, recorded for the
                # files as they were before the change.
                result = self.run_runner(
                    project, "resume-scoped-run", "--max-children", "1", SELECT_ADD
                )

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(
                    result.stderr,
                    "Campaign inputs changed since the campaign began: "
                    f"{changed_path}\n" + RESULTS_DO_NOT_DESCRIBE_THE_FILES,
                )
                self.assertEqual(result.stdout, "")
                self.assertEqual(self.executed_mutants(), [])
                self.assertEqual(meta.read_bytes(), before)

    def test_resume_continues_once_a_changed_input_is_put_back(self) -> None:
        project = self.interrupted_campaign()
        test = project / "tests" / "test_calc.py"
        test.write_text("def test_nothing():\n    assert True\n", encoding="utf-8")
        refused = self.run_runner(
            project, "resume-scoped-run", "--max-children", "1", SELECT_ADD, SELECT_SUB
        )
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)

        # The record holds content digests, not file times.
        test.write_text(SCRATCH_FILES["tests/test_calc.py"], encoding="utf-8")
        result = self.run_runner(
            project, "resume-scoped-run", "--max-children", "1", SELECT_ADD, SELECT_SUB
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.executed_mutants(), [SCRATCH_SUB])
        self.assertEqual(
            recorded_exit_codes(project),
            {SCRATCH_ADD: 1, SCRATCH_SUB: 1, **dict.fromkeys(SCRATCH_DOUBLE)},
        )

    def test_resume_names_at_most_five_changed_inputs(self) -> None:
        project = self.interrupted_campaign()
        for index in range(7):
            (project / "tests" / f"extra_{index}.txt").write_text(
                "new\n", encoding="utf-8"
            )

        result = self.run_runner(
            project, "resume-scoped-run", "--max-children", "1", SELECT_ADD
        )

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(
            result.stderr,
            "Campaign inputs changed since the campaign began: "
            "tests/extra_0.txt, tests/extra_1.txt, tests/extra_2.txt, "
            "tests/extra_3.txt, tests/extra_4.txt and 2 more\n"
            + RESULTS_DO_NOT_DESCRIBE_THE_FILES,
        )

    def test_resume_ignores_bytecode_caches_and_finder_metadata(self) -> None:
        project = self.interrupted_campaign()
        cache = project / "tests" / "__pycache__"
        cache.mkdir()
        (cache / "test_calc.cpython-311.pyc").write_bytes(b"cache")
        (project / "src" / "demo" / ".DS_Store").write_bytes(b"finder")

        result = self.run_runner(
            project, "resume-scoped-run", "--max-children", "1", SELECT_ADD
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            result.stdout,
            "All 1 selected mutants already have a result; nothing to run.\n",
        )

    def test_resume_refuses_a_campaign_without_a_usable_record_of_its_inputs(
        self,
    ) -> None:
        def remove(record: Path) -> None:
            record.unlink()

        def truncate(record: Path) -> None:
            record.write_text("{", encoding="utf-8")

        def drop_the_files(record: Path) -> None:
            record.write_text("{}\n", encoding="utf-8")

        def record_a_list(record: Path) -> None:
            record.write_text('{"files": []}\n', encoding="utf-8")

        for damage in (remove, truncate, drop_the_files, record_a_list):
            with self.subTest(damage=damage.__name__):
                project = self.interrupted_campaign(damage.__name__)
                damage(campaign_inputs_record(project))

                result = self.run_runner(
                    project,
                    "resume-scoped-run",
                    "--max-children",
                    "1",
                    SELECT_ADD,
                    SELECT_SUB,
                )

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(
                    result.stderr,
                    "This campaign has no usable record of the files it began with.\n"
                    + RESULTS_DO_NOT_DESCRIBE_THE_FILES,
                )
                self.assertEqual(result.stdout, "")
                self.assertEqual(self.executed_mutants(), [])
                self.assertEqual(
                    recorded_exit_codes(project),
                    {
                        SCRATCH_ADD: 1,
                        SCRATCH_SUB: None,
                        **dict.fromkeys(SCRATCH_DOUBLE),
                    },
                )

    def test_resume_fails_when_an_input_changes_while_the_campaign_runs(
        self,
    ) -> None:
        project = self.interrupted_campaign()
        notes = project / "tests" / "test_calc.py"

        # sub's mutant appends to the project's own test file while it runs.
        result = self.run_runner(
            project,
            "resume-scoped-run",
            "--max-children",
            "1",
            SELECT_ADD,
            SELECT_SUB,
            change_input=notes,
        )

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(
            result.stderr,
            "Campaign inputs changed while the campaign ran: tests/test_calc.py\n"
            + RESULTS_DO_NOT_DESCRIBE_THE_FILES,
        )
        self.assertEqual(self.executed_mutants(), [SCRATCH_SUB])


class MutmutResumeCommandLineTests(unittest.TestCase):
    """The two resume facts a scratch campaign cannot show without timing.

    These tests substitute Mutmut's entry module, and the campaign-input check
    with it; the scratch campaigns above exercise both for real.
    """

    def test_resume_fails_when_a_selected_mutant_is_left_without_a_result(
        self,
    ) -> None:
        # Mutmut returns normally when it is interrupted, leaving the mutants it
        # did not finish without a result.
        runner = load_mutmut_runner()
        exit_codes: dict[str, int | None] = {
            "scratch.x_first__mutmut_1": None,
            "scratch.x_second__mutmut_1": None,
            "scratch.x_third__mutmut_1": 1,
        }

        def collect(
            *, mutant_names: list[str]
        ) -> tuple[list[tuple[None, str, int | None]], dict[str, object]]:
            return [(None, name, code) for name, code in exit_codes.items()], {}

        def interrupted_run(*, args: list[str], standalone_mode: bool) -> None:
            exit_codes["scratch.x_first__mutmut_1"] = 0

        fake_main = types.ModuleType("mutmut.__main__")
        fake_main.collect_source_file_mutation_data = collect
        fake_main.cli = types.SimpleNamespace(main=interrupted_run)
        standard_error = io.StringIO()

        with (
            mock.patch.object(runner, "_pin_pyjwt_crypto"),
            mock.patch.object(runner, "_apply_only_mutate_scope"),
            mock.patch.object(runner, "_require_unchanged_campaign_inputs"),
            mock.patch.dict(sys.modules, {"mutmut.__main__": fake_main}),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(standard_error),
            self.assertRaises(SystemExit) as raised,
        ):
            runner.main(["resume-scoped-run", "--max-children", "1", "scratch.*"])

        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(
            standard_error.getvalue(),
            "1 of 3 selected mutants still have no result; "
            "the campaign is incomplete.\n",
        )

    def test_resume_hands_mutmut_the_requested_worker_bound(self) -> None:
        # How many workers Mutmut forks cannot be read off a scratch campaign
        # without timing, so this test substitutes Mutmut's entry module and
        # reads the command line the runner hands to it.
        runner = load_mutmut_runner()
        exit_codes: dict[str, int | None] = {
            "scratch.x_first__mutmut_1": 1,
            "scratch.x_second__mutmut_1": None,
        }
        command_lines: list[list[str]] = []

        def collect(
            *, mutant_names: list[str]
        ) -> tuple[list[tuple[None, str, int | None]], dict[str, object]]:
            return [(None, name, code) for name, code in exit_codes.items()], {}

        def run_mutmut(*, args: list[str], standalone_mode: bool) -> None:
            command_lines.append(list(args))
            exit_codes["scratch.x_second__mutmut_1"] = 0

        fake_main = types.ModuleType("mutmut.__main__")
        fake_main.collect_source_file_mutation_data = collect
        fake_main.cli = types.SimpleNamespace(main=run_mutmut)

        with (
            mock.patch.object(runner, "_pin_pyjwt_crypto"),
            mock.patch.object(runner, "_apply_only_mutate_scope"),
            mock.patch.object(runner, "_require_unchanged_campaign_inputs"),
            mock.patch.dict(sys.modules, {"mutmut.__main__": fake_main}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            runner.main(["resume-scoped-run", "--max-children", "3", "scratch.*"])

        self.assertEqual(
            command_lines,
            [["run", "--max-children", "3", "scratch.x_second__mutmut_1"]],
        )


if __name__ == "__main__":
    unittest.main()
