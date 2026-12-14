from __future__ import annotations

import json

from magic_glass_box.domain import AgentProfileSpec
from magic_glass_box.workflows import WorkflowConfigurationSpec
from tests.planning_execution_helpers import PlanningExecutionFixture, plan_value

READINESS_STANDARD = {
    "required_inputs": [
        "identifiable_problem_or_outcome",
        "bounded_acceptance_evidence",
        "project_context_constraints_and_non_goals",
        "no_material_unresolved_ambiguity",
    ],
    "verdicts": ["work_ready", "needs_refinement"],
}


def changes_requested_document(round_number: int) -> dict[str, object]:
    """The exact disposition the fixture's operator records for one round."""

    return {
        "schema_version": 1,
        "decision": "changes_requested",
        "summary": "The plan needs one bounded correction.",
        "details": [f"Correction round {round_number} must preserve the boundary."],
    }


class PlanningAssignmentTests(PlanningExecutionFixture):
    """A bound planner run reads its whole assignment through `run.describe`."""

    def describe(self, run_id: str) -> dict[str, object]:
        response = self.gateway(run_id).handle(
            {
                "version": 1,
                "request_id": "describe-planning-assignment",
                "operation": "run.describe",
                "payload": {},
            }
        )
        self.assertTrue(response["ok"], response)
        return response

    def assignment(self, run_id: str) -> dict[str, object]:
        return self.describe(run_id)["result"]["planning_assignment"]

    def pinned_environment_view(self, selection: dict[str, object]) -> dict:
        pinned = selection["environment"]
        return {
            "schema_version": 1,
            "configuration_version_id": pinned["configuration_version_id"],
            "configuration_version": pinned["configuration_version"],
            "configuration_sha256": pinned["configuration_sha256"],
            "template_definition_id": pinned["template_definition_id"],
            "template_revision": pinned["template_revision"],
            "producer_profile_version_id": pinned["producer_profile_version_id"],
            "producer_profile_sha256": pinned["producer_profile_sha256"],
            "producer_profile": {
                "workspace_mode": "copy_on_write",
                "network_mode": "gateway_only",
                "gateway_capabilities": ["run.describe"],
            },
        }

    def drive_to_first_correction(
        self,
    ) -> tuple[dict[str, object], dict[str, object], dict[str, object], str]:
        """Bind a correction run after one plan and one `changes_requested`.

        Returns the selection as selected, the gateway's acknowledgement of
        the first plan, the selection as the operator's disposition left it,
        and the id of the running correction run.
        """

        selected = self.select()
        _director, initial_run_id, initial_attempt = self.start_planner_attempt(
            selected
        )
        initial_gateway = self.gateway(initial_run_id)
        self.assertTrue(
            self.submit_readiness(initial_gateway, key="readiness-initial")["ok"]
        )
        submitted = self.submit_plan(initial_gateway, key="plan-initial", revision=1)
        self.assertTrue(submitted["ok"])
        self.finish_attempt(initial_attempt, workspace_name="workspace-initial")
        changes = self.request_plan_changes(self.current(selected), round_number=1)
        _director, correction_run_id, _attempt = self.start_planner_attempt(changes)
        return selected, submitted["result"], changes, correction_run_id

    def test_initial_run_is_told_its_complete_pinned_assignment(self) -> None:
        selected = self.select()
        self.assertEqual(selected["version"], 1)
        self.assertNotEqual(selected["content_sha256"], selected["environment_sha256"])

        _director, run_id, _attempt = self.start_planner_attempt(selected)

        # Binding the run moved the selection on; the assignment keeps the
        # version the run was bound at.
        self.assertEqual(self.current(selected)["version"], 2)
        self.assertEqual(
            self.assignment(run_id),
            {
                "authority": "work_planning_prescription_v1",
                "selection_id": selected["id"],
                "selection_version": 1,
                "selection_sha256": selected["content_sha256"],
                "plan_sequence": 1,
                "environment": self.pinned_environment_view(selected),
                "environment_sha256": selected["environment_sha256"],
                "readiness_standard": READINESS_STANDARD,
                "feedback": None,
                "required_submissions": [
                    "planning.readiness.submit",
                    "planning.plan.submit",
                ],
            },
        )

    def test_correction_run_is_told_the_exact_prior_plan_and_its_disposition(
        self,
    ) -> None:
        selected, acknowledged, changes, run_id = self.drive_to_first_correction()
        prior_plan = changes["current_plan"]
        disposition = changes["current_disposition"]
        self.assertEqual(prior_plan["id"], acknowledged["plan_id"])
        self.assertEqual(prior_plan["content_sha256"], acknowledged["content_sha256"])
        self.assertEqual(disposition["plan_id"], prior_plan["id"])
        self.assertNotEqual(disposition["id"], prior_plan["id"])
        self.assertNotEqual(disposition["content_sha256"], prior_plan["content_sha256"])

        self.assertEqual(
            self.assignment(run_id),
            {
                "authority": "work_planning_prescription_v1",
                "selection_id": selected["id"],
                "selection_version": changes["version"],
                "selection_sha256": selected["content_sha256"],
                "plan_sequence": 2,
                "environment": self.pinned_environment_view(selected),
                "environment_sha256": selected["environment_sha256"],
                "readiness_standard": READINESS_STANDARD,
                "feedback": {
                    "plan_id": prior_plan["id"],
                    "plan_sha256": prior_plan["content_sha256"],
                    "plan": plan_value(revision=1),
                    "disposition_id": disposition["id"],
                    "disposition_sha256": disposition["content_sha256"],
                    "disposition": changes_requested_document(1),
                },
                "required_submissions": ["planning.plan.submit"],
            },
        )

    def test_second_correction_is_told_the_latest_plan_and_disposition_not_the_first(
        self,
    ) -> None:
        _director, selected, ruling_required = self.drive_to_first_ruling()
        continued = self.resolve_ruling(ruling_required, decision="continue")
        self.assertEqual(continued["state"], "changes_requested")
        first_plan, latest_plan = continued["plans"]
        latest_disposition = continued["current_disposition"]
        self.assertEqual((first_plan["sequence"], latest_plan["sequence"]), (1, 2))
        self.assertEqual(latest_disposition["plan_id"], latest_plan["id"])
        self.assertNotEqual(latest_disposition["id"], first_plan["disposition"]["id"])

        _director, run_id, _attempt = self.start_planner_attempt(continued)

        self.assertEqual(
            self.assignment(run_id),
            {
                "authority": "work_planning_prescription_v1",
                "selection_id": selected["id"],
                "selection_version": continued["version"],
                "selection_sha256": selected["content_sha256"],
                "plan_sequence": 3,
                "environment": self.pinned_environment_view(selected),
                "environment_sha256": selected["environment_sha256"],
                "readiness_standard": READINESS_STANDARD,
                "feedback": {
                    "plan_id": latest_plan["id"],
                    "plan_sha256": latest_plan["content_sha256"],
                    "plan": plan_value(revision=2),
                    "disposition_id": latest_disposition["id"],
                    "disposition_sha256": latest_disposition["content_sha256"],
                    "disposition": changes_requested_document(2),
                },
                "required_submissions": ["planning.plan.submit"],
            },
        )

    def test_assignment_carries_only_its_published_keys_at_every_level(self) -> None:
        _selected, _acknowledged, _changes, run_id = self.drive_to_first_correction()

        assignment = self.assignment(run_id)

        self.assertEqual(
            set(assignment),
            {
                "authority",
                "selection_id",
                "selection_version",
                "selection_sha256",
                "plan_sequence",
                "environment",
                "environment_sha256",
                "readiness_standard",
                "feedback",
                "required_submissions",
            },
        )
        # The environment view is an allow-list: a field the pinned producer
        # profile gains later must not reach the planner unnoticed.
        self.assertEqual(
            set(assignment["environment"]),
            {
                "schema_version",
                "configuration_version_id",
                "configuration_version",
                "configuration_sha256",
                "template_definition_id",
                "template_revision",
                "producer_profile_version_id",
                "producer_profile_sha256",
                "producer_profile",
            },
        )
        self.assertEqual(
            set(assignment["environment"]["producer_profile"]),
            {"workspace_mode", "network_mode", "gateway_capabilities"},
        )
        self.assertEqual(
            set(assignment["readiness_standard"]),
            {"required_inputs", "verdicts"},
        )
        self.assertEqual(
            set(assignment["feedback"]),
            {
                "plan_id",
                "plan_sha256",
                "plan",
                "disposition_id",
                "disposition_sha256",
                "disposition",
            },
        )

    def test_producer_launch_details_never_reach_the_planner(self) -> None:
        launch_identity = self._identity("launch-producer", "5")
        self.database.create_agent_profile(
            name="Launch Producer",
            spec=AgentProfileSpec.create(
                image="launch-detail-image@sha256:feed",
                command=["launch-detail-command", "--launch-detail-flag"],
                workspace_mode="copy_on_write",
                network_mode="gateway_only",
                credential_names=["krab"],
                gateway_capabilities=[
                    "run.describe",
                    "interaction.open",
                    "interaction.read",
                ],
            ),
            krab_identity_id=launch_identity["id"],
            created_by=self.operator["id"],
        )
        self.database.create_workflow_configuration(
            project_key="planning-execution",
            name="launch-details",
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
            producer_profile_name="Launch Producer",
            reviewer_profile_name="Reviewer",
            created_by=self.operator["id"],
        )
        selected = self.select(
            configuration_name="launch-details",
            idempotency_key="select-launch-details",
        )
        pinned_producer = selected["environment"]["producer_profile"]
        self.assertEqual(pinned_producer["image"], "launch-detail-image@sha256:feed")
        self.assertEqual(
            pinned_producer["command"],
            ["launch-detail-command", "--launch-detail-flag"],
        )
        self.assertEqual(pinned_producer["credential_names"], ["krab"])

        _director, run_id, _attempt = self.start_planner_attempt(selected)
        described = self.describe(run_id)

        self.assertEqual(
            described["result"]["planning_assignment"]["environment"][
                "producer_profile"
            ],
            {
                "workspace_mode": "copy_on_write",
                "network_mode": "gateway_only",
                "gateway_capabilities": [
                    "run.describe",
                    "interaction.open",
                    "interaction.read",
                ],
            },
        )
        whole_response = json.dumps(described, sort_keys=True)
        for launch_detail in ("launch-detail", "krab", '"image"', '"command"'):
            with self.subTest(launch_detail=launch_detail):
                self.assertNotIn(launch_detail, whole_response)
        # The planner's own authority lists its own (empty) credential names;
        # the assignment itself must not carry the key at all.
        self.assertEqual(described["result"]["authority"]["credential_names"], [])
        self.assertNotIn(
            "credential_names",
            json.dumps(described["result"]["planning_assignment"], sort_keys=True),
        )
