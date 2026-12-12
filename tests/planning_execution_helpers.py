from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from magic_glass_box.db import Database
from magic_glass_box.domain import (
    AgentProfileSpec,
    GatewayCapability,
    ProjectContext,
    WorkItemEnvelope,
)
from magic_glass_box.gateway import RunGateway
from magic_glass_box.krab import KrabIdentity
from magic_glass_box.planning_director import PlanningDirector
from magic_glass_box.results import WorkspaceResultStore
from magic_glass_box.service import ControlPlane
from magic_glass_box.supervision import Supervisor
from magic_glass_box.work_planning import WorkPlanDisposition
from magic_glass_box.workflows import WorkflowConfigurationSpec


def readiness_value(*, rationale: str = "The work is sufficiently bounded.") -> dict:
    return {
        "schema_version": 1,
        "verdict": "work_ready",
        "rationale": rationale,
        "missing_information": [],
    }


def plan_value(*, revision: int = 1) -> dict:
    return {
        "schema_version": 1,
        "scope": [f"Implement the bounded planning behavior, revision {revision}."],
        "exclusions": ["Do not add forge synchronization."],
        "intended_changes": ["Add the smallest typed planning primitive."],
        "affected_components": ["Planning storage and director."],
        "red_tests": ["Prove the missing behavior first."],
        "happy_path_checks": ["Submit a work-ready plan."],
        "sad_path_checks": ["Reject changed idempotent payloads."],
        "required_evidence": ["Focused tests."],
        "dependencies": [],
        "sequencing": ["Record readiness before the plan."],
        "risks": ["A transcript could be mistaken for authority."],
        "assumptions": ["The pinned source remains current."],
        "unresolved_questions": [],
        "external_effects": [],
    }


class UnusedCoordinator:
    def execute(self, run_id: str) -> dict[str, object]:
        raise AssertionError(f"unexpected run execution: {run_id}")

    def reconcile(self, run_id: str | None = None) -> list[dict[str, object]]:
        raise AssertionError(f"unexpected run reconciliation: {run_id}")


class RecordingCoordinator:
    """Accept run execution requests without launching a container."""

    def __init__(self) -> None:
        self.executed: list[str] = []
        self.reconciled: list[str | None] = []

    def execute(self, run_id: str) -> dict[str, object]:
        self.executed.append(run_id)
        return {"id": run_id}

    def reconcile(self, run_id: str | None = None) -> list[dict[str, object]]:
        self.reconciled.append(run_id)
        return []


class UnusedEscalationTransport:
    def remind_interaction(
        self,
        interaction_id: str,
        *,
        idempotency_key: str,
        timeout: float,
    ) -> int:
        raise AssertionError(f"unexpected escalation: {interaction_id}")


class PlanningExecutionFixture(unittest.TestCase):
    """Shared control-plane fixture for pinned planner execution tests."""

    SOURCE_REVISION = "a" * 40

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.database_path = self.root / "control-plane.db"
        self.database = Database(self.database_path)
        self.database.initialize()
        self.started_at = datetime.fromisoformat(self.database.now())
        self.results = WorkspaceResultStore(self.root / "results")
        self.operator = self.database.create_user("operator", "Operator")
        self.other = self.database.create_user("other", "Other")
        self.planner_user = self.database.create_user("planner-user", "Planner User")
        self.instance = self.database.create_krab_instance(
            "Local Krab", "http://127.0.0.1:8765"
        )
        self.planner_identity = self._identity(
            "planner", "1", user_id=self.planner_user["id"]
        )
        producer_identity = self._identity("producer", "2")
        reviewer_identity = self._identity("reviewer", "3")
        self.project = self.database.create_project(
            instance_id=self.instance["id"],
            krab_project_id="prj_" + "4" * 32,
            krab_project_key="planning-execution",
            display_name="Planning Execution",
            context=ProjectContext.from_mapping(
                {
                    "purpose": "Prove the pinned planning prescription.",
                    "instructions": ["Use RED-first tests."],
                    "test_commands": [["python", "-m", "unittest"]],
                }
            ),
            created_by=self.operator["id"],
        )
        self.work_item = self.database.import_work_item(
            project_key="planning-execution",
            envelope=WorkItemEnvelope.from_mapping(
                {
                    "schema_version": 1,
                    "source": "manual",
                    "external_id": "PLAN-EXEC-1",
                    "source_updated_at": "2026-12-11T12:00:00Z",
                    "title": "Execute a pinned planner",
                    "brief": "Produce a bounded plan before implementation.",
                    "acceptance_criteria": [
                        "The planner is read-only and restart-safe.",
                        "Only typed gateway artifacts carry authority.",
                    ],
                    "constraints": ["Do not infer authority from transcripts."],
                }
            ),
            imported_by=self.operator["id"],
        )
        self.planner = self._profile(
            "Planner",
            self.planner_identity["id"],
            workspace_mode="read_only",
            capabilities=[
                "run.describe",
                "planning.readiness.submit",
                "planning.plan.submit",
            ],
        )
        self._profile(
            "Producer",
            producer_identity["id"],
            workspace_mode="copy_on_write",
            capabilities=["run.describe"],
        )
        self._profile(
            "Reviewer",
            reviewer_identity["id"],
            workspace_mode="read_only",
            capabilities=["run.describe"],
        )
        self.configuration = self.database.create_workflow_configuration(
            project_key="planning-execution",
            name="default",
            spec=WorkflowConfigurationSpec.from_mapping(
                {
                    "schema_version": 1,
                    "review_separation": "different_profile_and_identity",
                    "maintainer_approval": True,
                    "validations": [],
                    "max_correction_rounds": 1,
                    "landing_mode": "manual",
                }
            ),
            producer_profile_name="Producer",
            reviewer_profile_name="Reviewer",
            created_by=self.operator["id"],
        )
        self.database.set_work_planning_authority(
            project_key="planning-execution",
            user_handle="operator",
            can_select=True,
            can_disposition=True,
            expected_version=0,
            changed_by=self.operator["id"],
        )

    def _identity(
        self, handle: str, fill: str, *, user_id: str | None = None
    ) -> dict[str, object]:
        return self.database.store_krab_identity(
            self.instance["id"],
            KrabIdentity("usr_" + fill * 32, handle, 1),
            f"file:/private/{handle}",
            user_id=user_id,
        )

    def _profile(
        self,
        name: str,
        identity_id: str,
        *,
        workspace_mode: str,
        capabilities: list[str],
    ) -> dict[str, object]:
        return self.database.create_agent_profile(
            name=name,
            spec=AgentProfileSpec.create(
                image=f"{name.lower()}@sha256:abc",
                command=[name.lower(), "run"],
                workspace_mode=workspace_mode,
                network_mode="gateway_only",
                gateway_capabilities=capabilities,
            ),
            krab_identity_id=identity_id,
            created_by=self.operator["id"],
        )

    def select(self, **overrides: object) -> dict[str, object]:
        values: dict[str, object] = {
            "project_key": "planning-execution",
            "work_item_id": self.work_item["id"],
            "planner_profile_name": "Planner",
            "configuration_name": "default",
            "source_revision": self.SOURCE_REVISION,
            "expected_context_version_id": self.project["context_version_id"],
            "expected_work_item_version_id": self.work_item["work_item_version_id"],
            "expected_thread_generation": 1,
            "expected_thread_version": 1,
            "expected_configuration_version": 1,
            "selected_by": self.operator["id"],
            "idempotency_key": "select-planning-execution",
        }
        values.update(overrides)
        return self.database.select_work_item_for_planning(**values)

    def start_planner_attempt(
        self, selection: dict[str, object]
    ) -> tuple[PlanningDirector, str, dict[str, object]]:
        director = PlanningDirector(ControlPlane(self.database))
        director.advance(selection["id"], expected_version=selection["version"])
        current = self.database.get_work_planning_selection(selection["id"])
        run_id = current["runs"][-1]["run_id"]
        preparing = self.database.begin_run_attempt(
            run_id,
            runtime_adapter="command",
            owner_id="planning-director",
            expected_run_version=1,
        )
        attempt = self.database.start_run_attempt(
            preparing["id"],
            owner_id="planning-director",
            expected_attempt_version=preparing["version"],
            expected_run_version=preparing["run_version"],
            source_revision=self.SOURCE_REVISION,
            container_id="planner-container",
            container_name="planner",
            image_id="planner@sha256:abc",
        )
        return director, run_id, attempt

    def gateway(self, run_id: str) -> RunGateway:
        return RunGateway(
            ControlPlane(self.database),
            run_id,
            capabilities=(
                GatewayCapability.RUN_DESCRIBE,
                GatewayCapability.PLANNING_READINESS_SUBMIT,
                GatewayCapability.PLANNING_PLAN_SUBMIT,
            ),
            credential_names=(),
        )

    def finish_attempt(
        self,
        attempt: dict[str, object],
        *,
        workspace_name: str,
        exit_code: int = 0,
    ) -> None:
        workspace = self.root / workspace_name
        workspace.mkdir()
        (workspace / "README.md").write_text("unchanged\n", encoding="utf-8")
        self.results.stage(attempt["id"], workspace, self.SOURCE_REVISION)
        captured = self.results.capture(attempt["id"], workspace)
        self.database.record_attempt_result(attempt["id"], captured.manifest)
        self.database.complete_run_attempt(
            attempt["id"],
            owner_id="planning-director",
            expected_attempt_version=attempt["version"],
            exit_code=exit_code,
            image_id="planner@sha256:abc",
        )

    def submit_readiness(self, gateway: RunGateway, *, key: str) -> dict:
        return gateway.handle(
            {
                "version": 1,
                "request_id": f"request-{key}",
                "operation": "planning.readiness.submit",
                "payload": {
                    "assessment": readiness_value(),
                    "idempotency_key": key,
                },
            }
        )

    def submit_needs_refinement(self, gateway: RunGateway, *, key: str) -> dict:
        return gateway.handle(
            {
                "version": 1,
                "request_id": f"request-{key}",
                "operation": "planning.readiness.submit",
                "payload": {
                    "assessment": {
                        "schema_version": 1,
                        "verdict": "needs_refinement",
                        "rationale": "A product decision is still missing.",
                        "missing_information": [
                            "Define the observable failure behavior."
                        ],
                    },
                    "idempotency_key": key,
                },
            }
        )

    def submit_plan(self, gateway: RunGateway, *, key: str, revision: int) -> dict:
        return gateway.handle(
            {
                "version": 1,
                "request_id": f"request-{key}",
                "operation": "planning.plan.submit",
                "payload": {
                    "plan": plan_value(revision=revision),
                    "idempotency_key": key,
                },
            }
        )

    def request_plan_changes(
        self, selection: dict[str, object], *, round_number: int
    ) -> dict[str, object]:
        current_plan = selection["current_plan"]
        self.database.record_work_plan_disposition(
            selection["id"],
            plan_id=current_plan["id"],
            plan_sha256=current_plan["content_sha256"],
            disposition=WorkPlanDisposition.from_mapping(
                {
                    "schema_version": 1,
                    "decision": "changes_requested",
                    "summary": "The plan needs one bounded correction.",
                    "details": [
                        f"Correction round {round_number} must preserve the boundary."
                    ],
                }
            ),
            expected_selection_version=selection["version"],
            recorded_by=self.operator["id"],
        )
        return self.database.get_work_planning_selection(selection["id"])

    def drive_to_first_ruling(
        self,
    ) -> tuple[PlanningDirector, dict[str, object], dict[str, object]]:
        selected = self.select()
        director, initial_run_id, initial_attempt = self.start_planner_attempt(selected)
        initial_gateway = self.gateway(initial_run_id)
        self.submit_readiness(initial_gateway, key="readiness-for-ruling")
        self.submit_plan(initial_gateway, key="initial-plan-for-ruling", revision=1)
        self.finish_attempt(initial_attempt, workspace_name="workspace-before-ruling")
        changes = self.request_plan_changes(
            self.database.get_work_planning_selection(selected["id"]),
            round_number=1,
        )
        director.advance(changes["id"], expected_version=changes["version"])
        correction = self.database.get_work_planning_selection(selected["id"])
        correction_run_id = correction["runs"][-1]["run_id"]
        preparing = self.database.begin_run_attempt(
            correction_run_id,
            runtime_adapter="command",
            owner_id="planning-director",
            expected_run_version=1,
        )
        correction_attempt = self.database.start_run_attempt(
            preparing["id"],
            owner_id="planning-director",
            expected_attempt_version=preparing["version"],
            expected_run_version=preparing["run_version"],
            source_revision=self.SOURCE_REVISION,
            container_id="planner-ruling-container",
            container_name="planner-ruling",
            image_id="planner@sha256:abc",
        )
        self.submit_plan(
            self.gateway(correction_run_id),
            key="corrected-plan-for-ruling",
            revision=2,
        )
        self.finish_attempt(correction_attempt, workspace_name="workspace-at-ruling")
        second_changes = self.request_plan_changes(
            self.database.get_work_planning_selection(selected["id"]),
            round_number=2,
        )
        director.advance(
            second_changes["id"], expected_version=second_changes["version"]
        )
        ruling_required = self.database.get_work_planning_selection(selected["id"])
        self.assertEqual(ruling_required["state"], "ruling_required")
        return director, selected, ruling_required

    def supervisor(
        self,
        *,
        coordinator: object | None = None,
        with_planning_director: bool = True,
        supervisor_id: str = "planning-supervisor",
        action_lease_seconds: int = 60,
        poll_interval: float = 2.0,
    ) -> Supervisor:
        supervisor = Supervisor(
            self.database,
            UnusedCoordinator() if coordinator is None else coordinator,
            UnusedEscalationTransport(),
            planning_director=(
                PlanningDirector(ControlPlane(self.database))
                if with_planning_director
                else None
            ),
            supervisor_id=supervisor_id,
            max_workers=1,
            action_lease_seconds=action_lease_seconds,
            poll_interval=poll_interval,
        )
        self.addCleanup(supervisor.close)
        return supervisor

    def planning_actions(self, selection_id: str) -> list[dict[str, object]]:
        return sorted(
            (
                action
                for action in self.database.list_supervisor_actions()
                if action["kind"] == "planning.advance"
                and action["planning_selection_id"] == selection_id
            ),
            key=lambda action: action["subject_version"],
        )

    def current(self, selection: dict[str, object]) -> dict[str, object]:
        return self.database.get_work_planning_selection(selection["id"])

    def change_project_context(self) -> dict[str, object]:
        return self.database.add_project_context(
            "planning-execution",
            ProjectContext.from_mapping(
                {
                    "purpose": "Prove the pinned planning prescription again.",
                    "instructions": ["Use RED-first tests.", "Pin every input."],
                    "test_commands": [["python", "-m", "unittest"]],
                }
            ),
            self.operator["id"],
        )

    def drive_to_planned(
        self, *, key: str = "planned"
    ) -> tuple[PlanningDirector, dict[str, object]]:
        selected = self.select()
        director, run_id, attempt = self.start_planner_attempt(selected)
        gateway = self.gateway(run_id)
        self.submit_readiness(gateway, key=f"readiness-{key}")
        self.submit_plan(gateway, key=f"plan-{key}", revision=1)
        self.finish_attempt(attempt, workspace_name=f"workspace-{key}")
        return director, self.current(selected)

    def approve(self, selection: dict[str, object]) -> dict[str, object]:
        current_plan = selection["current_plan"]
        self.database.record_work_plan_disposition(
            selection["id"],
            plan_id=current_plan["id"],
            plan_sha256=current_plan["content_sha256"],
            disposition=WorkPlanDisposition.from_mapping(
                {
                    "schema_version": 1,
                    "decision": "approved",
                    "summary": "The plan is bounded and verifiable.",
                    "details": [],
                }
            ),
            expected_selection_version=selection["version"],
            recorded_by=self.operator["id"],
        )
        return self.current(selection)

    def resolve_ruling(
        self, selection: dict[str, object], *, decision: str
    ) -> dict[str, object]:
        return self.database.resolve_work_planning_ruling(
            selection["id"],
            decision=decision,
            reason=f"The owner chose to {decision} at the correction ceiling.",
            expected_selection_version=selection["version"],
            resolved_by=self.operator["id"],
        )

    def import_other_work_item(self, external_id: str) -> dict[str, object]:
        return self.database.import_work_item(
            project_key="planning-execution",
            envelope=WorkItemEnvelope.from_mapping(
                {
                    "schema_version": 1,
                    "source": "manual",
                    "external_id": external_id,
                    "source_updated_at": "2026-12-11T12:00:00Z",
                    "title": f"Another pinned planning item {external_id}",
                    "brief": "Produce a second bounded plan.",
                    "acceptance_criteria": ["The planner stays read-only."],
                }
            ),
            imported_by=self.operator["id"],
        )

    def select_other_work_item(self, external_id: str) -> dict[str, object]:
        item = self.import_other_work_item(external_id)
        return self.select(
            work_item_id=item["id"],
            expected_work_item_version_id=item["work_item_version_id"],
            idempotency_key=f"select-{external_id}",
        )

    def clock(self, seconds: float) -> str:
        """Return a control-plane timestamp `seconds` after the fixture started."""

        return (self.started_at + timedelta(seconds=seconds)).isoformat(
            timespec="microseconds"
        )
