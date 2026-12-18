"""Run the owned, offline M20 Docker proof across two explicit human decisions."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from magic_glass_box.cli import _build_run_coordinator, _build_workflow_director
from magic_glass_box.db import Database
from magic_glass_box.domain import AgentProfileSpec, ProjectContext
from magic_glass_box.executor import DockerCLI
from magic_glass_box.krab import KrabIdentity
from magic_glass_box.planning_director import PlanningDirector
from magic_glass_box.service import ControlPlane
from magic_glass_box.workflows import WorkflowConfigurationSpec

PROJECT = "m20-labels"
BASELINE = "def normalize(label):\n    return label\n"
CRITERIA = [
    "Trim leading and trailing whitespace without changing case or interior spaces.",
    "Raise ValueError on a blank label, including whitespace-only strings.",
]
POOL = "m20-workers"
DB = "control-plane.db"


def require(accepted: bool, message: str) -> None:
    if not accepted:
        raise RuntimeError(message)


def require_decision(selection: dict[str, Any], decision: str, sequence: int) -> None:
    current = selection["current_plan"]
    recorded = selection["current_disposition"]
    require(
        bool(
            current
            and recorded
            and selection["state"] == decision
            and not selection["stale_reasons"]
            and selection["approval_effective"] == (decision == "approved")
            and current["sequence"] == sequence
            and recorded["plan_id"] == current["id"]
            and recorded["decision"] == decision
            and recorded["recorded_by"] == "owner"
        ),
        f"requires the owner's {decision} decision on current plan {sequence}",
    )


def cli(root: Path, *args: str, refusal: str | None = None) -> Any:
    """Reopen the ledger in a new process for each operator command."""
    proc = subprocess.run(  # noqa: S603 - use this checkout's Python module
        [sys.executable, "-B", "-m", "magic_glass_box", "--db", str(root / DB), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if refusal is None:
        require(proc.returncode == 0, proc.stderr)
        return json.loads(proc.stdout)
    require(
        proc.returncode == 2 and refusal in proc.stderr and not proc.stdout,
        f"missing expected refusal {refusal!r}: {proc.stderr}",
    )
    return None


def initialize(root: Path, image: str) -> str:
    repo = root / "labels"
    repo.mkdir()
    git = shutil.which("git")
    if not git:
        raise RuntimeError("Git is required")

    def local_git(*args: str) -> str:
        return subprocess.run(  # noqa: S603 - fixed local fixture, no remote
            [
                git,
                "-c",
                "user.name=MGB fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgSign=false",
                "-c",
                "core.hooksPath=/dev/null",
                *args,
            ],
            cwd=repo,
            text=True,
            capture_output=True,
            timeout=30,
            check=True,
        ).stdout.strip()

    local_git("init", "-b", "main")
    (repo / "labels.py").write_text(BASELINE)
    local_git("add", "labels.py")
    local_git("commit", "-m", "Initial label normalizer")
    db = Database(root / DB)
    db.initialize()
    owner = db.create_user("owner", "Fixture owner")["id"]
    planner = db.create_user("planner", "Fixture planner")["id"]
    instance = db.create_krab_instance("Fixture", "http://127.0.0.1:8765")
    db.create_project(
        instance_id=instance["id"],
        krab_project_id="prj_" + "4" * 32,
        krab_project_key=PROJECT,
        display_name="Labels",
        context=ProjectContext.from_mapping(
            {
                "purpose": (
                    "Normalize user-provided display labels without losing information."
                ),
                "instructions": [
                    "Use the standard library and write failing tests first."
                ],
                "repository_path": str(repo),
                "default_branch": "main",
            }
        ),
        created_by=owner,
    )
    db.create_worker_storage_pool(
        POOL,
        backend="docker_tmpfs_v1",
        capacity_bytes=64 * 1024 * 1024,
        capacity_inodes=1024,
        created_by=owner,
    )
    for i, (role, operations) in enumerate(
        (
            ("planner", ["planning.readiness.submit", "planning.plan.submit"]),
            ("producer", []),
            ("reviewer", ["work.append"]),
        ),
        1,
    ):
        identity = db.store_krab_identity(
            instance["id"],
            KrabIdentity("usr_" + str(i) * 32, role, 1),
            f"file:/unused/{role}",
            user_id=planner if role == "planner" else None,
        )
        db.create_agent_profile(
            name=role,
            spec=AgentProfileSpec.create(
                image=image,
                command=["python3", "-B", "-P", "/opt/mgb/worker.py", role],
                workspace_mode="copy_on_write" if role == "producer" else "read_only",
                network_mode="gateway_only",
                gateway_capabilities=["run.describe", *operations],
                worker_storage={"max_bytes": 32 * 1024 * 1024, "max_inodes": 256},
            ),
            krab_identity_id=identity["id"],
            created_by=owner,
        )
    db.create_workflow_configuration(
        project_key=PROJECT,
        name="default",
        spec=WorkflowConfigurationSpec.from_mapping(
            {
                "schema_version": 1,
                "review_separation": "different_profile_and_identity",
                "maintainer_approval": True,
                "max_correction_rounds": 1,
                "landing_mode": "manual",
                "validations": [
                    {
                        "name": "labels",
                        "image_id": image,
                        "command": ["python3", "-B", "-m", "unittest", "test_labels"],
                    }
                ],
            }
        ),
        producer_profile_name="producer",
        reviewer_profile_name="reviewer",
        created_by=owner,
    )
    # Grant both users disposition authority so the negative probe reaches
    # the planner identity check, independently of membership.
    for handle in ("owner", "planner"):
        db.set_work_planning_authority(
            project_key=PROJECT,
            user_handle=handle,
            can_select=handle == "owner",
            can_disposition=True,
            expected_version=0,
            changed_by=owner,
        )
    return local_git("rev-parse", "HEAD")


def import_item(root: Path, *, refined: bool) -> dict[str, Any]:
    path = root / ("refined.json" if refined else "incomplete.json")
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "source": "manual",
                "external_id": "LABEL-1",
                "source_updated_at": "2026-12-01T10:00:00Z"
                if refined
                else "2026-12-01T09:00:00Z",
                "title": "Trim padding from labels",
                "brief": "Normalize labels in labels.py.",
                "acceptance_criteria": CRITERIA if refined else CRITERIA[:1],
            }
        )
    )
    return cli(
        root,
        "work-item",
        "import",
        str(path),
        "--project",
        PROJECT,
        "--imported-by",
        "owner",
    )


def pins(selection: dict[str, Any]) -> list[str]:
    # Replay exactly the admission request even if review advanced the work log.
    return [
        selection["configuration_name"],
        "--project",
        PROJECT,
        "--work-item",
        selection["work_item_id"],
        "--source-revision",
        selection["source_revision"],
        "--expected-configuration-version",
        str(selection["configuration_version"]),
        "--expected-context-version",
        selection["context_version_id"],
        "--expected-work-item-version",
        selection["work_item_version_id"],
        "--expected-thread-generation",
        str(selection["thread_generation"]),
        "--expected-thread-version",
        str(selection["thread_version"]),
    ]


def start(root: Path, selection: dict[str, Any], *, refuse: bool) -> Any:
    return cli(
        root,
        "workflow",
        "start",
        *pins(selection),
        "--requested-by",
        "owner",
        "--idempotency-key",
        "label-implementation",
        refusal="requires a current approved work plan" if refuse else None,
    )


def execute(root: Path, run_id: str) -> None:
    control = ControlPlane(Database(root / DB))
    coordinator = _build_run_coordinator(
        control, worker_storage_pool=POOL, run_timeout=90
    )
    finished = coordinator.execute(run_id)
    require(
        finished["state"] == "succeeded", f"worker {run_id} ended {finished['state']}"
    )


def author(root: Path, selection: dict[str, Any]) -> dict[str, Any]:
    db = Database(root / DB)
    PlanningDirector(ControlPlane(db)).advance(
        selection["id"], expected_version=selection["version"]
    )
    run = db.get_work_planning_selection(selection["id"])["runs"][-1]
    execute(root, run["run_id"])
    saved = cli(root, "planning", "show", selection["id"])
    snapshot = cli(root, "control-room", "show", "--history-limit", "0")
    visible = next(
        row for row in snapshot["planning_selections"] if row["id"] == saved["id"]
    )
    require(
        visible["responsibility"] == saved["responsibility"],
        "responsibility changed on restart",
    )
    return saved


def prepare(root: Path, image: str) -> dict[str, Any]:
    root.mkdir(mode=0o700)
    revision = initialize(root, DockerCLI().inspect_image(image).image_id)
    for refined in (False, True):
        item = import_item(root, refined=refined)
        selected = cli(
            root,
            "planning",
            "select",
            *pins(
                {
                    "configuration_name": "default",
                    "configuration_version": 1,
                    "work_item_id": item["id"],
                    "work_item_version_id": item["work_item_version_id"],
                    "context_version_id": Database(root / DB).get_project(PROJECT)[
                        "context_version_id"
                    ],
                    "source_revision": revision,
                    "thread_generation": item["work_thread"]["generation"],
                    "thread_version": item["work_thread"]["version"],
                }
            ),
            "--selected-by",
            "owner",
            "--planner",
            "planner",
            "--idempotency-key",
            f"select-label-{item['version']}",
        )
        start(root, selected, refuse=True)
        current = author(root, selected)
        start(root, current, refuse=True)
        if not refined:
            require(
                current["state"] == "needs_refinement"
                and not current["plans"]
                and current["responsibility"]["next_action"] == "refine_work_item"
                and current["readiness"]["assessment"]["missing_information"],
                "incomplete work did not return to its owner",
            )
        else:
            require(
                current["state"] == "planned" and current["work_item_version"] == 2,
                "the revised version needs its own readiness and plan",
            )
    check_refusal(
        root,
        current,
        current["current_plan"],
        "planner",
        "planner identity cannot disposition",
    )
    return current


def check_refusal(
    root: Path, selection: dict[str, Any], plan: dict[str, Any], actor: str, reason: str
) -> None:
    path = root / "refusal-probe.json"
    path.write_text(
        json.dumps(
            dict(
                schema_version=1,
                decision="approved",
                summary="Refusal probe",
                details=[],
            )
        )
    )
    cli(
        root,
        "planning",
        "disposition",
        selection["id"],
        "--plan",
        plan["id"],
        "--plan-sha256",
        plan["content_sha256"],
        "--expected-version",
        str(selection["version"]),
        "--recorded-by",
        actor,
        "--spec",
        str(path),
        refusal=reason,
    )
    require(
        cli(root, "planning", "show", selection["id"]) == selection,
        "refusal changed a selection",
    )


def revise(root: Path, selection: dict[str, Any]) -> dict[str, Any]:
    require_decision(selection, "changes_requested", 1)
    start(root, selection, refuse=True)
    revised = author(root, selection)
    original = selection["current_plan"]
    require(
        revised["state"] == "planned"
        and revised["current_plan"]["sequence"] == 2
        and revised["current_plan"]["content_sha256"] != original["content_sha256"]
        and revised["runs"][-1]["feedback_disposition_id"]
        == selection["current_disposition"]["id"],
        "planner did not consume the requested changes",
    )
    check_refusal(root, revised, original, "owner", "exact current plan")
    start(root, revised, refuse=True)
    return revised


def verify_evidence(
    binding: dict[str, Any],
    candidate: dict[str, Any],
    readiness: dict[str, Any],
    evidence: list[dict[str, Any]],
) -> None:
    require(candidate["plan_binding"] == binding, "candidate lost plan approval")
    require(
        len(evidence) == 2
        and {item["kind"] for item in evidence}
        == {"independent_review", "local_validation"},
        "expected one independent review and one validation",
    )
    for item in evidence:
        require(
            item["outcome"] == "passed"
            and item["plan_binding"] == binding
            and item["candidate_id"] == candidate["id"]
            and item["head_revision"] == candidate["head_revision"],
            "gate evidence is for a different input or did not pass",
        )
    require(
        not readiness["ready"]
        and {gate["kind"]: gate["state"] for gate in readiness["gates"]}
        == {
            "independent_review": "passed",
            "local_validation": "passed",
            "maintainer_review": "pending",
        },
        "maintainer review must remain pending",
    )


def finish(root: Path, selection: dict[str, Any]) -> dict[str, Any]:
    require_decision(selection, "approved", 2)
    execution = start(root, selection, refuse=False)
    wid = execution["id"]
    binding = execution["plan_binding"]
    require(
        binding["plan_sha256"] == selection["current_plan"]["content_sha256"]
        and binding["selection_id"] == selection["id"]
        and binding["disposition_id"] == selection["current_disposition"]["id"],
        "workflow did not bind the reviewed plan",
    )
    for _ in range(12):
        # Rebuild the director from saved state after every transition.
        control = ControlPlane(Database(root / DB))
        db = control.database
        execution = db.get_workflow_execution(wid)
        if execution["stage"] == "maintainer":
            break
        require(
            execution["stage"] in ("build", "review") and not execution["rulings"],
            f"unexpected stage or ruling for {wid}",
        )
        runs = db.list_workflow_runs(wid)
        queued = next((r for r in runs if r["state"] == "queued"), None)
        if queued:
            assigned = db.get_run_execution(queued["id"])["workflow_assignment"]
            require(
                assigned["plan_binding"] == binding
                and assigned["approved_plan"] == selection["current_plan"]["plan"],
                "worker did not receive the exact approved plan",
            )
            execute(root, queued["id"])
        else:
            coordinator = _build_run_coordinator(
                control, worker_storage_pool=POOL, run_timeout=90
            )
            director = _build_workflow_director(control, coordinator)
            director.advance(wid, expected_version=execution["version"])
    else:
        raise RuntimeError("workflow did not reach maintainer review")
    execution = cli(root, "workflow", "show", wid)
    require(
        execution["landing"] is None
        and execution["plan_binding"] == binding
        and execution["events"][0]["metadata"]["plan_binding"] == binding,
        "expected pinned audit history with no landing",
    )
    gate = db.get_workflow_gate(wid, 0)
    candidate = db.get_candidate(gate["candidate_id"])
    policy = db.get_gate_policy(gate["policy_id"])
    require(policy["plan_binding"] == binding, "policy lost the approved plan")
    evidence = db.list_gate_evidence(policy["id"])
    readiness = db.gate_readiness(policy["id"])
    verify_evidence(binding, candidate, readiness, evidence)
    return {
        "status": "pending_maintainer_approval",
        "workflow_id": wid,
        "plan_binding": binding,
        "candidate_id": candidate["id"],
        "head_revision": candidate["head_revision"],
        "tree_revision": candidate["tree_revision"],
        "policy_id": policy["id"],
        "gates": readiness["gates"],
        "audit_events": [event["kind"] for event in execution["events"]],
        "landing": execution["landing"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "revise", "finish"))
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--image", default="magic-glass-box/m20-proof:local")
    args = parser.parse_args()
    root = args.state.absolute()
    if args.phase == "prepare":
        result = prepare(root, args.image)
    else:
        rows = cli(root, "planning", "list", "--project", PROJECT)
        require(
            len(rows) == 2
            and rows[0]["work_item_version"] == 2
            and rows[1]["state"] == "needs_refinement",
            "wrong fixture state",
        )
        selection = cli(root, "planning", "show", rows[0]["id"])
        if args.phase == "revise":
            result = revise(root, selection)
        else:
            result = finish(root, selection)
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
