"""Deterministic fixture roles for the local M20 proof. Runs inside Docker."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from magic_glass_box.worker_transport import _gateway_from_environment

Exchange = Callable[[str, dict[str, Any]], dict[str, Any]]


def assess(item: dict[str, Any]) -> dict[str, Any]:
    specified = any(
        "ValueError" in rule and "blank" in rule for rule in item["acceptance_criteria"]
    )
    return {
        "schema_version": 1,
        "verdict": "work_ready" if specified else "needs_refinement",
        "rationale": "Blank labels have a defined outcome."
        if specified
        else "Blank label behavior is unspecified.",
        "missing_information": []
        if specified
        else ["Should a blank or whitespace-only label be accepted or rejected?"],
    }


def proposal(feedback: dict[str, Any] | None) -> dict[str, Any]:
    if feedback is not None:
        decision = feedback["disposition"]
        if decision["decision"] != "changes_requested" or not decision["details"]:
            raise ValueError("expected actionable changes")
        original = feedback["plan"]
        return {
            **original,
            "sad_path_checks": [*original["sad_path_checks"], *decision["details"]],
        }
    return {
        "schema_version": 1,
        "scope": ["Trim outer whitespace and reject blank labels."],
        "exclusions": [
            "No case folding, internal whitespace changes or new dependencies."
        ],
        "intended_changes": [
            "Update normalize in labels.py and add focused unit tests."
        ],
        "affected_components": ["labels.py", "test_labels.py"],
        "red_tests": [
            "Demonstrate the current function leaves padding and accepts empty input."
        ],
        "happy_path_checks": [
            "Keep case and internal spaces while trimming outer spaces."
        ],
        "sad_path_checks": ["Empty input raises ValueError."],
        "required_evidence": ["Passing unittest run on the exact candidate."],
        "sequencing": ["Write failing tests before changing the function."],
        "risks": ["Accidental changes to internal whitespace."],
        "assumptions": ["Labels are strings."],
        "dependencies": [],
        "unresolved_questions": [],
        "external_effects": [],
    }


def plan(description: dict[str, Any], exchange: Exchange) -> None:
    assigned = description["planning_assignment"]
    feedback = assigned["feedback"]
    if feedback is None:
        result = exchange(
            "planning.readiness.submit",
            {
                "assessment": assess(description["work_item"]),
                "idempotency_key": "labels-readiness",
            },
        )
        if result["agent_action"] == "exit":
            return
        if result["agent_action"] != "submit_plan":
            raise RuntimeError("unexpected readiness response")
    exchange(
        "planning.plan.submit",
        {
            "plan": proposal(feedback),
            "idempotency_key": "labels-plan",
        },
    )


TESTS = r"""import unittest
from labels import normalize


class LabelTests(unittest.TestCase):
    def test_trim(self):
        self.assertEqual(normalize("  A  b  "), "A  b")

    def test_blank(self):
        for label in ("", "   ", "\t", " \t "):
            with self.subTest(label=label), self.assertRaises(ValueError):
                normalize(label)
"""
IMPLEMENTATION = """def normalize(label):
    value = label.strip()
    if not value:
        raise ValueError("blank label")
    return value
"""


def run_tests(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "unittest", "test_labels"],
        cwd=root,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )


def produce(root: Path) -> None:
    target = root / "test_labels.py"
    if target.exists():
        raise RuntimeError("expected a fresh fixture")
    target.write_text(TESTS)
    red = run_tests(root)
    if (
        red.returncode != 1
        or "FAIL: test_trim" not in red.stderr
        or "FAIL: test_blank" not in red.stderr
    ):
        raise RuntimeError("the expected regressions did not fail")
    (root / "labels.py").write_text(IMPLEMENTATION)
    if run_tests(root).returncode:
        raise RuntimeError("implementation failed its regression tests")


def check_candidate(root: Path) -> None:
    if not (root / "test_labels.py").is_file() or run_tests(root).returncode:
        raise RuntimeError("missing or failing candidate tests")
    # The reviewer also checks behavior independently of the producer's tests.
    check = r"""from labels import normalize
if normalize("\t Camel  Case  ") != "Camel  Case":
    raise SystemExit(1)
try:
    normalize("\t")
except ValueError:
    pass
else:
    raise SystemExit(1)
"""
    if subprocess.run(  # noqa: S603 - fixed reviewer probe inside the fixture
        [sys.executable, "-B", "-c", check], cwd=root, timeout=10, check=False
    ).returncode:
        raise RuntimeError("independent behavior check failed")


def main(role: str) -> None:
    gateway = _gateway_from_environment()

    def exchange(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        response = gateway.exchange(operation, payload, timeout=30)
        if not response["ok"]:
            raise RuntimeError(f"gateway rejected {operation}")
        return response["result"]

    description = exchange("run.describe", {})
    if role == "planner":
        plan(description, exchange)
        return
    assignment = description["workflow_assignment"]
    if assignment["role"] != role or assignment["plan_binding"]["plan_sequence"] != 2:
        raise RuntimeError("expected the corrected workflow assignment")
    if role == "producer":
        produce(Path.cwd())
    elif role == "reviewer":
        review = description["review_assignment"]
        if (
            review["head_revision"] != description["source_revision"]
            or review["change_set"]["changed_paths"] != 2
        ):
            raise RuntimeError("unexpected review target")
        check_candidate(Path.cwd())
        exchange(
            "work.append",
            {
                "assignment_id": None,
                "idempotency_key": "label-review",
                "entry": {
                    "schema_version": 2,
                    "kind": "review",
                    "summary": "Label boundary checks passed.",
                    "details": [],
                    "artifacts": [],
                    "related_interaction_ids": [],
                    "candidate_revision": review["head_revision"],
                    "review_outcome": "approved",
                },
            },
        )
    else:
        raise ValueError("unknown role")


if __name__ == "__main__":
    main(sys.argv[1])
