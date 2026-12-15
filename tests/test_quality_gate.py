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
from unittest import mock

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


def quality_workflow_jobs(workflow: str) -> dict[str, str]:
    jobs_document = workflow.split("\njobs:\n", maxsplit=1)
    if len(jobs_document) != 2:
        raise AssertionError("quality workflow must define jobs")
    matches = list(
        re.finditer(r"(?m)^  (?P<name>[A-Za-z0-9_-]+):\s*$", jobs_document[1])
    )
    return {
        match.group("name"): jobs_document[1][
            match.start() : (
                matches[index + 1].start()
                if index + 1 < len(matches)
                else len(jobs_document[1])
            )
        ]
        for index, match in enumerate(matches)
    }


def assert_required_quality_aggregator(workflow: str) -> None:
    """Require one fail-closed check that depends on every other CI job."""

    jobs = quality_workflow_jobs(workflow)
    if "quality" not in jobs or len(jobs) < 2:
        raise AssertionError("quality must be a dedicated aggregate job")
    aggregate = jobs["quality"]
    if "if: ${{ always() }}" not in aggregate:
        raise AssertionError("quality aggregate must run after every dependency result")
    needs_match = re.search(
        r"(?m)^    needs:\s*$\n(?P<items>(?:^      - [A-Za-z0-9_-]+\s*$\n?)+)",
        aggregate,
    )
    if needs_match is None:
        raise AssertionError("quality aggregate must list its required jobs")
    dependencies = set(
        re.findall(r"(?m)^      - ([A-Za-z0-9_-]+)\s*$", needs_match.group("items"))
    )
    if dependencies != set(jobs) - {"quality"}:
        raise AssertionError("quality aggregate must depend on every other job")
    for name, job in jobs.items():
        if re.search(r"(?im)^\s+continue-on-error:\s*true(?:\s+#.*)?\s*$", job):
            raise AssertionError(f"required job {name} must propagate every failure")
        if re.search(
            r"(?im)^\s+if:\s*(?:false|\$\{\{\s*false\s*\}\})"
            r"(?:\s+#.*)?\s*$",
            job,
        ):
            raise AssertionError(f"required job {name} must propagate every failure")
    if not re.search(
        r"(?m)^\s+run:\s*make quality PYTHON=python(?:\s+#.*)?$", jobs["checks"]
    ):
        raise AssertionError("required job checks must propagate every failure")
    for required in (
        "MGB_REQUIRED_JOB_RESULTS: ${{ toJSON(needs) }}",
        '!= "success"',
        "raise SystemExit(1)",
    ):
        if required not in aggregate:
            raise AssertionError(f"quality aggregate is missing {required}")


def quality_aggregator_script(workflow: str) -> str:
    aggregate = quality_workflow_jobs(workflow)["quality"]
    marker = "        run: |\n"
    if marker not in aggregate:
        raise AssertionError("quality aggregate must have an executable run step")
    script_lines: list[str] = []
    for line in aggregate.split(marker, maxsplit=1)[1].splitlines():
        if line.startswith("          "):
            script_lines.append(line[10:])
        elif not line:
            script_lines.append("")
        else:
            break
    if not script_lines:
        raise AssertionError("quality aggregate run step must not be empty")
    return "\n".join(script_lines) + "\n"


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
        if attestations[left].get("superseded_by_version") != right:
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
    pending = latest.get("next_campaign_pending") is True
    if successor is not None:
        if successor != latest_version + 1 or not pending or satisfied_versions:
            raise AssertionError("pending M20B evidence must name its next version")
        return
    if pending or satisfied_versions != [latest_version]:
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
    if inputs.get("file_count") != current_input_count:
        raise AssertionError("current M20B evidence input count is stale")
    if inputs.get("record_sha256") != current_input_sha256:
        raise AssertionError("current M20B evidence input digest is stale")
    if inputs.get("changed_from_campaign_commit") != 0:
        raise AssertionError("current M20B evidence has changed inputs")
    if inputs.get("missing_from_campaign_commit") != 0:
        raise AssertionError("current M20B evidence has missing inputs")

    timing = latest.get("campaign_timing")
    if not isinstance(timing, dict) or timing.get("exit_code") != 0:
        raise AssertionError("current M20B campaign must exit successfully")
    result = latest.get("result")
    if not isinstance(result, dict):
        raise AssertionError("current M20B evidence must contain results")
    counts = [result.get(name) for name in ("killed", "survived", "other_outcomes")]
    if not all(isinstance(value, int) and value >= 0 for value in counts):
        raise AssertionError("current M20B outcome counts must be non-negative")
    killed, survived, other = counts
    total = result.get("total")
    if not isinstance(total, int) or total <= 0 or total != killed + survived + other:
        raise AssertionError("current M20B outcome totals are inconsistent")
    generated = result.get("generated")
    if not isinstance(generated, int) or generated < total:
        raise AssertionError("current M20B generated count is inconsistent")
    if other != 0:
        raise AssertionError("current M20B campaign has incomplete outcomes")
    score = result.get("score_percent")
    required = result.get("required_percent")
    if score != f"{100 * killed / total:.2f}":
        raise AssertionError("current M20B mutation score is inconsistent")
    try:
        passes_floor = float(score) >= float(required)
    except (TypeError, ValueError) as error:
        raise AssertionError("current M20B mutation floor is invalid") from error
    if not passes_floor:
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

        self.assertIn("pull_request:", workflow)
        self.assertIn("branches:\n      - main", workflow)
        self.assertIn("permissions:\n  contents: read", workflow)
        self.assertIn("cache-dependency-path: requirements-development.lock", workflow)
        self.assertIn(
            "python -m pip install --require-hashes -r requirements-development.lock",
            workflow,
        )
        self.assertIn("make quality PYTHON=python", workflow)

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
        script = quality_aggregator_script(workflow)
        bash = shutil.which("bash")
        self.assertIsNotNone(bash)

        def run(results: dict[str, str]) -> subprocess.CompletedProcess[str]:
            environment = {
                **os.environ,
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

        self.assertEqual(run({"checks": "success"}).returncode, 0)
        for result in ("failure", "skipped", "cancelled"):
            with self.subTest(result=result):
                failed = run({"checks": result})
                self.assertEqual(failed.returncode, 1)
                self.assertIn("checks", failed.stdout)
                self.assertIn(result, failed.stdout)

    def test_github_required_jobs_cannot_mask_step_failures(self) -> None:
        workflow = QUALITY_WORKFLOW.read_text(encoding="utf-8")
        masked_workflows = {
            "aggregate continue-on-error": workflow.replace(
                "        shell: bash",
                "        continue-on-error: true\n        shell: bash",
            ),
            "commented continue-on-error": workflow.replace(
                "        run: make quality PYTHON=python",
                "        continue-on-error: true  # keep going\n"
                "        run: make quality PYTHON=python",
            ),
            "disabled aggregate step": workflow.replace(
                "        shell: bash",
                "        if: false\n        shell: bash",
            ),
            "masked make command": workflow.replace(
                "        run: make quality PYTHON=python",
                "        run: make quality PYTHON=python || true",
            ),
        }

        for name, masked in masked_workflows.items():
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(AssertionError, "must propagate every failure"),
            ):
                assert_required_quality_aggregator(masked)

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
        current = attestations[max(attestations)]
        current_count = current["campaign_inputs"]["file_count"]
        current_sha256 = current["campaign_inputs"]["record_sha256"]

        assert_m20b_mutation_attestations(
            attestations,
            current_input_count=current_count,
            current_input_sha256=current_sha256,
        )

        def changed(mutator: object) -> dict[int, dict[str, object]]:
            candidate = json.loads(json.dumps(attestations))
            mutator(candidate[max(candidate)])
            return {int(version): value for version, value in candidate.items()}

        invalid = {
            "input count": changed(
                lambda item: item["campaign_inputs"].__setitem__(
                    "file_count", current_count - 1
                )
            ),
            "input digest": changed(
                lambda item: item["campaign_inputs"].__setitem__(
                    "record_sha256", "0" * 64
                )
            ),
            "failed campaign": changed(
                lambda item: item["campaign_timing"].__setitem__("exit_code", 1)
            ),
            "inconsistent totals": changed(
                lambda item: item["result"].__setitem__("killed", 4529)
            ),
            "below floor": changed(
                lambda item: item["result"].update(
                    killed=4000,
                    survived=2194,
                    score_percent="64.58",
                )
            ),
            "missing current attestation": {
                version: value
                for version, value in attestations.items()
                if version != max(attestations)
            },
        }

        for name, candidate in invalid.items():
            with self.subTest(name=name), self.assertRaises(AssertionError):
                assert_m20b_mutation_attestations(
                    candidate,
                    current_input_count=current_count,
                    current_input_sha256=current_sha256,
                )

    def test_satisfied_mutation_attestation_must_match_current_inputs(self) -> None:
        attestations = sorted(
            M20B_MUTATION_ATTESTATIONS.glob("m20b-pinned-planner-execution-v*.json")
        )
        if not attestations:
            self.skipTest("tracked attestations are outside Mutmut campaign inputs")
        inputs = tracked_mutation_campaign_inputs()
        self.assertIn("pyproject.toml", inputs)
        self.assertIn("uv.lock", inputs)
        parsed: dict[int, dict[str, object]] = {}
        for path in attestations:
            match = re.fullmatch(
                r"m20b-pinned-planner-execution-v([1-9][0-9]*)\.json", path.name
            )
            self.assertIsNotNone(match)
            parsed[int(match.group(1))] = json.loads(path.read_text(encoding="utf-8"))
        assert_m20b_mutation_attestations(
            parsed,
            current_input_count=len(inputs),
            current_input_sha256=campaign_input_record_sha256(inputs),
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
