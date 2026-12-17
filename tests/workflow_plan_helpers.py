"""Real planner attempt and independent disposition for implementation fixtures."""

from __future__ import annotations

from typing import Any

from magic_glass_box.db import Database, NotFoundError
from magic_glass_box.domain import AgentProfileSpec
from magic_glass_box.krab import KrabIdentity
from magic_glass_box.planning_director import PlanningDirector
from magic_glass_box.results import ResultManifest
from magic_glass_box.service import ControlPlane
from magic_glass_box.work_planning import (
    WorkPlan,
    WorkPlanDisposition,
    WorkReadinessAssessment,
)
from tests.planning_execution_helpers import plan_value, readiness_value


def approve_implementation(
    database: Database,
    item: dict[str, Any],
    source: str,
    configuration: str = "default",
) -> dict[str, Any]:
    """Prepare only the plan, without creating or fast-forwarding a workflow."""
    key = item["project_key"]
    project = database.get_project(key)
    instance = project["krab_instance_id"]
    profile = f"Planner {instance}"
    handle = "plan-owner-" + project["id"][-12:]
    try:
        owner = database.get_user(handle)
    except NotFoundError:
        owner = database.create_user(handle, "Test plan owner")
        database.set_work_planning_authority(
            project_key=key,
            user_handle=handle,
            can_select=True,
            can_disposition=True,
            expected_version=0,
            changed_by=owner["id"],
        )
    try:
        database.get_agent_profile(profile)
    except NotFoundError:
        identity = database.store_krab_identity(
            instance,
            KrabIdentity("usr_" + instance[-32:], "test-planner", 1),
            "file:/private/test-planner",
        )
        database.create_agent_profile(
            name=profile,
            spec=AgentProfileSpec.create(
                image="planner@sha256:abc",
                command=["planner", "run"],
                workspace_mode="read_only",
                network_mode="gateway_only",
                gateway_capabilities=[
                    "run.describe",
                    "planning.readiness.submit",
                    "planning.plan.submit",
                ],
            ),
            krab_identity_id=identity["id"],
            created_by=owner["id"],
        )
    config = database.get_workflow_configuration(key, configuration)
    thread = database.get_work_item(item["id"])["work_thread"]
    selection = database.select_work_item_for_planning(
        project_key=key,
        work_item_id=item["id"],
        planner_profile_name=profile,
        configuration_name=configuration,
        source_revision=source,
        expected_context_version_id=project["context_version_id"],
        expected_work_item_version_id=item["work_item_version_id"],
        expected_thread_generation=thread["generation"],
        expected_thread_version=thread["version"],
        expected_configuration_version=config["version"],
        selected_by=owner["id"],
        idempotency_key=f"plan-{item['id']}",
    )
    if selection["approval_effective"]:
        return selection
    PlanningDirector(ControlPlane(database)).advance(
        selection["id"], expected_version=selection["version"]
    )
    bound = database.get_work_planning_selection(selection["id"])
    run_id = bound["runs"][0]["run_id"]
    preparing = database.begin_run_attempt(
        run_id, runtime_adapter="command", owner_id="planner", expected_run_version=1
    )
    attempt = database.start_run_attempt(
        preparing["id"],
        owner_id="planner",
        expected_attempt_version=preparing["version"],
        expected_run_version=preparing["run_version"],
        source_revision=source,
        container_id="planner",
        container_name="planner",
        image_id="planner@sha256:abc",
    )
    database.record_work_readiness(
        selection["id"],
        assessment=WorkReadinessAssessment.from_mapping(readiness_value()),
        author_run_id=run_id,
        author_attempt_id=attempt["id"],
        expected_selection_version=bound["version"],
    )
    plan = database.record_work_plan(
        selection["id"],
        plan=WorkPlan.from_mapping(plan_value()),
        author_run_id=run_id,
        author_attempt_id=attempt["id"],
        expected_selection_version=bound["version"] + 1,
    )
    database.record_attempt_result(
        attempt["id"], ResultManifest(1, attempt["id"], source, ())
    )
    database.complete_run_attempt(
        attempt["id"],
        owner_id="planner",
        expected_attempt_version=attempt["version"],
        exit_code=0,
        image_id="planner@sha256:abc",
    )
    database.record_work_plan_disposition(
        selection["id"],
        plan_id=plan["id"],
        plan_sha256=plan["content_sha256"],
        disposition=WorkPlanDisposition.from_mapping(
            {
                "schema_version": 1,
                "decision": "approved",
                "summary": "Proceed within this scope.",
                "details": [],
            }
        ),
        expected_selection_version=bound["version"] + 2,
        recorded_by=owner["id"],
    )
    return database.get_work_planning_selection(selection["id"])


class PlannedFixtureControlPlane(ControlPlane):
    """Supply the planning stage missing from historical live-proof fixtures."""

    def start_workflow_execution(self, **request: Any) -> dict[str, Any]:
        approve_implementation(
            self.database,
            self.database.get_work_item(request["work_item_id"]),
            request["source_revision"],
            request["configuration_name"],
        )
        return super().start_workflow_execution(**request)
