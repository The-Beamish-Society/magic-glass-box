from __future__ import annotations

import json
import unittest
from unittest import mock

from magic_glass_box.domain import GatewayCapability
from magic_glass_box.gateway_contracts import (
    GATEWAY_CATALOG_OPERATION,
    GATEWAY_CATALOG_VERSION,
    GATEWAY_OPERATION_CONTRACTS,
    MAX_GATEWAY_CATALOG_BYTES,
    FieldProvenance,
    GatewayContractError,
    OperationContract,
    TrustClass,
    build_gateway_catalog,
    response_field_provenance,
    validate_result_shape,
)
from tests.planning_execution_helpers import PlanningExecutionFixture

# What the catalogue tells a planner about each `planning_assignment` field of
# `run.describe`: path below `/result`, trust class, and source.
PLANNING_ASSIGNMENT_PROVENANCE = (
    ("planning_assignment", "control_metadata", "work_planning_prescription"),
    ("planning_assignment/authority", "authority", "work_planning_prescription"),
    ("planning_assignment/selection_id", "authority", "work_planning_selection"),
    ("planning_assignment/selection_version", "authority", "work_planning_selection"),
    ("planning_assignment/selection_sha256", "authority", "work_planning_selection"),
    ("planning_assignment/plan_sequence", "authority", "work_planning_run_binding"),
    ("planning_assignment/environment", "authority", "work_planning_selection"),
    ("planning_assignment/environment_sha256", "authority", "work_planning_selection"),
    (
        "planning_assignment/readiness_standard",
        "authority",
        "work_planning_prescription",
    ),
    (
        "planning_assignment/required_submissions",
        "authority",
        "work_planning_run_binding",
    ),
    ("planning_assignment/feedback", "untrusted_content", "human_plan_disposition"),
    (
        "planning_assignment/feedback/plan_id",
        "authority",
        "work_planning_run_binding",
    ),
    (
        "planning_assignment/feedback/plan_sha256",
        "authority",
        "work_planning_run_binding",
    ),
    (
        "planning_assignment/feedback/disposition_id",
        "authority",
        "work_planning_run_binding",
    ),
    (
        "planning_assignment/feedback/disposition_sha256",
        "authority",
        "work_planning_run_binding",
    ),
    (
        "planning_assignment/feedback/plan",
        "untrusted_content",
        "planner_authored_plan",
    ),
    (
        "planning_assignment/feedback/disposition",
        "untrusted_content",
        "human_plan_disposition",
    ),
)
PLANNING_IDEMPOTENCY_KEY_SCHEMA = {
    "minLength": 1,
    "pattern": "^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$",
    "type": "string",
    "x-max-utf8-bytes": 128,
}
CONTROL_ROOT_PROVENANCE = [
    {
        "path": "/result",
        "source": "gateway_control_plane",
        "trust_class": "control_metadata",
    }
]


def planning_assignment_labels(*, feedback: bool) -> dict[str, dict[str, str]]:
    return {
        f"/result/{path}": {
            "path": f"/result/{path}",
            "source": source,
            "trust_class": trust_class,
        }
        for path, trust_class, source in PLANNING_ASSIGNMENT_PROVENANCE
        if feedback or "/feedback/" not in path
    }


class GatewayContractTests(unittest.TestCase):
    def test_catalog_is_complete_bounded_and_scoped_to_granted_operations(self) -> None:
        granted = (
            GatewayCapability.RUN_DESCRIBE,
            GatewayCapability.INTERACTION_OPEN,
            GatewayCapability.INTERACTION_READ,
            GatewayCapability.HANDOFF_SUBMIT,
        )

        catalog = build_gateway_catalog(
            granted,
            requested_version=GATEWAY_CATALOG_VERSION,
        )

        self.assertEqual(set(GATEWAY_OPERATION_CONTRACTS), set(GatewayCapability))
        self.assertEqual(catalog["catalog_version"], GATEWAY_CATALOG_VERSION)
        self.assertEqual(catalog["meta_operation"], GATEWAY_CATALOG_OPERATION)
        self.assertEqual(
            [item["operation"] for item in catalog["operations"]],
            sorted(capability.value for capability in granted),
        )
        self.assertNotIn(
            GatewayCapability.PROVIDER_INVOKE.value,
            json.dumps(catalog, sort_keys=True),
        )
        self.assertLessEqual(
            len(json.dumps(catalog, separators=(",", ":"), sort_keys=True).encode()),
            MAX_GATEWAY_CATALOG_BYTES,
        )

        operations = {item["operation"]: item for item in catalog["operations"]}
        interaction = operations[GatewayCapability.INTERACTION_OPEN.value]
        self.assertFalse(interaction["request_schema"]["additionalProperties"])
        self.assertEqual(
            set(interaction["request_schema"]["required"]),
            {
                "body",
                "idempotency_key",
                "kind",
                "recipient_handle",
                "title",
            },
        )
        self.assertEqual(
            interaction["request_schema"]["properties"]["body"]["x-max-utf8-bytes"],
            16384,
        )
        handoff = operations[GatewayCapability.HANDOFF_SUBMIT.value]
        self.assertEqual(
            handoff["request_schema"],
            {"$ref": "schemas/handoff-v1.schema.json"},
        )
        self.assertEqual(
            catalog["schema_documents"]["schemas/handoff-v1.schema.json"]["$id"],
            "urn:magic-glass-box:schema:handoff:v1",
        )
        self.assertNotIn(
            "schemas/inference-invocation-request-v1.schema.json",
            catalog["schema_documents"],
        )
        self.assertEqual(
            handoff["follow_up_actions"],
            ["exit"],
        )

    def test_catalog_rejects_unknown_versions_and_oversized_output(self) -> None:
        with self.assertRaisesRegex(GatewayContractError, "catalog version"):
            build_gateway_catalog(
                (GatewayCapability.RUN_DESCRIBE,),
                requested_version=GATEWAY_CATALOG_VERSION + 1,
            )

        with (
            mock.patch(
                "magic_glass_box.gateway_contracts.MAX_GATEWAY_CATALOG_BYTES", 8
            ),
            self.assertRaisesRegex(GatewayContractError, "size limit"),
        ):
            build_gateway_catalog(
                (GatewayCapability.RUN_DESCRIBE,),
                requested_version=GATEWAY_CATALOG_VERSION,
            )

        with self.assertRaises(GatewayContractError):
            build_gateway_catalog(
                ("not-a-capability",),  # type: ignore[arg-type]
                requested_version=GATEWAY_CATALOG_VERSION,
            )

        with self.assertRaisesRegex(GatewayContractError, "unique"):
            build_gateway_catalog(
                (
                    GatewayCapability.RUN_DESCRIBE,
                    GatewayCapability.RUN_DESCRIBE,
                ),
                requested_version=GATEWAY_CATALOG_VERSION,
            )

    def test_catalog_accepts_its_exact_byte_limit_and_finds_nested_references(
        self,
    ) -> None:
        contract = OperationContract(
            capability=GatewayCapability.RUN_DESCRIBE,
            handler_name="_describe",
            request_fields=frozenset(),
            request_schema={"allOf": [{"$ref": "schemas/handoff-v1.schema.json"}]},
            result_schema={
                "properties": {
                    "nested": {
                        "oneOf": [{"$ref": "schemas/work-log-entry-v1.schema.json"}]
                    }
                }
            },
            follow_up_actions=(),
            response_provenance=(
                FieldProvenance(
                    "/result",
                    TrustClass.CONTROL_METADATA,
                    "control_plane",
                ),
            ),
        )
        with (
            mock.patch(
                "magic_glass_box.gateway_contracts.operation_contract",
                return_value=contract,
            ),
            mock.patch(
                "magic_glass_box.gateway_contracts._load_schema_document",
                side_effect=lambda reference: {"reference": reference},
            ) as load,
            mock.patch(
                "magic_glass_box.gateway_contracts.MAX_GATEWAY_CATALOG_BYTES", 8
            ),
            mock.patch(
                "magic_glass_box.gateway_contracts.canonical_json",
                return_value="12345678",
            ),
        ):
            catalog = build_gateway_catalog(
                (GatewayCapability.RUN_DESCRIBE,),
                requested_version=GATEWAY_CATALOG_VERSION,
            )

        self.assertEqual(
            catalog["schema_documents"],
            {
                "schemas/handoff-v1.schema.json": {
                    "reference": "schemas/handoff-v1.schema.json"
                },
                "schemas/work-log-entry-v1.schema.json": {
                    "reference": "schemas/work-log-entry-v1.schema.json"
                },
            },
        )
        self.assertEqual(
            [call.args[0] for call in load.call_args_list],
            [
                "schemas/handoff-v1.schema.json",
                "schemas/work-log-entry-v1.schema.json",
            ],
        )

    def test_response_provenance_labels_only_returned_content(self) -> None:
        result = {
            "run_id": "run_" + "1" * 32,
            "authority": {"gateway_capabilities": ["run.describe"]},
            "context": {"purpose": "Untrusted project purpose"},
            "work_item": None,
            "handoff": None,
            "review_assignment": {
                "change_set": {"candidate_id": "cnd_" + "2" * 32},
                "validation_plan": {
                    "execution_order": "after_independent_review_approval"
                },
            },
        }

        labels = response_field_provenance(
            GatewayCapability.RUN_DESCRIBE,
            result,
        )

        by_path = {item["path"]: item for item in labels}
        self.assertEqual(
            by_path["/result/authority"]["trust_class"],
            TrustClass.AUTHORITY.value,
        )
        self.assertEqual(
            by_path["/result/context"],
            {
                "path": "/result/context",
                "source": "project_context",
                "trust_class": TrustClass.UNTRUSTED_CONTENT.value,
            },
        )
        self.assertNotIn("/result/changes_requested", by_path)
        self.assertEqual(
            by_path["/result/review_assignment/change_set"],
            {
                "path": "/result/review_assignment/change_set",
                "source": "candidate_result_capture",
                "trust_class": TrustClass.CONTROL_METADATA.value,
            },
        )
        self.assertEqual(
            by_path["/result/review_assignment/validation_plan"],
            {
                "path": "/result/review_assignment/validation_plan",
                "source": "gate_policy",
                "trust_class": TrustClass.AUTHORITY.value,
            },
        )

    def test_result_shape_validation_uses_the_published_contract(self) -> None:
        validate_result_shape(
            GatewayCapability.WORK_APPEND,
            {
                "content_sha256": "a" * 64,
                "entry_id": "wle_" + "1" * 32,
                "sequence": 1,
            },
        )

        with self.assertRaisesRegex(GatewayContractError, "result shape"):
            validate_result_shape(
                GatewayCapability.WORK_APPEND,
                {
                    "content_sha256": "a" * 64,
                    "entry_id": "wle_" + "1" * 32,
                },
            )

        with self.assertRaises(GatewayContractError):
            validate_result_shape(
                GatewayCapability.WORK_APPEND,
                ["content_sha256", "entry_id", "sequence"],
            )

    def test_catalog_publishes_exact_provenance_for_every_planning_assignment_field(
        self,
    ) -> None:
        catalog = build_gateway_catalog(
            (GatewayCapability.RUN_DESCRIBE,),
            requested_version=GATEWAY_CATALOG_VERSION,
        )

        (describe,) = catalog["operations"]
        published = [
            item
            for item in describe["response_provenance"]
            if item["path"].startswith("/result/planning_assignment")
        ]
        self.assertEqual(len(published), len(PLANNING_ASSIGNMENT_PROVENANCE))
        self.assertEqual(
            {item["path"]: item for item in published},
            planning_assignment_labels(feedback=True),
        )

    def test_response_provenance_labels_planning_feedback_fields_only_with_feedback(
        self,
    ) -> None:
        initial = {
            "authority": "work_planning_prescription_v1",
            "selection_id": "wps_" + "1" * 32,
            "selection_version": 1,
            "selection_sha256": "a" * 64,
            "plan_sequence": 1,
            "environment": {"schema_version": 1},
            "environment_sha256": "b" * 64,
            "readiness_standard": {"required_inputs": [], "verdicts": []},
            "feedback": None,
            "required_submissions": [
                "planning.readiness.submit",
                "planning.plan.submit",
            ],
        }
        correction = {
            **initial,
            "plan_sequence": 2,
            "required_submissions": ["planning.plan.submit"],
            "feedback": {
                "plan_id": "wpl_" + "2" * 32,
                "plan_sha256": "c" * 64,
                "plan": {"schema_version": 1},
                "disposition_id": "wpd_" + "3" * 32,
                "disposition_sha256": "d" * 64,
                "disposition": {"schema_version": 1},
            },
        }

        for name, assignment, expected in (
            ("initial", initial, planning_assignment_labels(feedback=False)),
            ("correction", correction, planning_assignment_labels(feedback=True)),
            (
                "not a planning run",
                None,
                {
                    "/result/planning_assignment": {
                        "path": "/result/planning_assignment",
                        "source": "work_planning_prescription",
                        "trust_class": TrustClass.CONTROL_METADATA.value,
                    }
                },
            ),
        ):
            with self.subTest(run=name):
                labels = response_field_provenance(
                    GatewayCapability.RUN_DESCRIBE,
                    {"planning_assignment": assignment},
                )

                self.assertEqual(
                    {
                        item["path"]: item
                        for item in labels
                        if item["path"].startswith("/result/planning_assignment")
                    },
                    expected,
                )

    def test_catalog_publishes_the_exact_readiness_submission_contract(self) -> None:
        catalog = build_gateway_catalog(
            (GatewayCapability.PLANNING_READINESS_SUBMIT,),
            requested_version=GATEWAY_CATALOG_VERSION,
        )

        self.assertEqual(
            catalog["operations"],
            [
                {
                    "operation": "planning.readiness.submit",
                    "follow_up_actions": ["submit_plan", "exit"],
                    "request_schema": {
                        "additionalProperties": False,
                        "properties": {
                            "assessment": {
                                "$ref": "schemas/work-readiness-v1.schema.json"
                            },
                            "idempotency_key": PLANNING_IDEMPOTENCY_KEY_SCHEMA,
                        },
                        "required": ["assessment", "idempotency_key"],
                        "type": "object",
                    },
                    "response_provenance": CONTROL_ROOT_PROVENANCE,
                    "result_schema": {
                        "additionalProperties": False,
                        "properties": {
                            "agent_action": {},
                            "assessment_id": {},
                            "content_sha256": {},
                            "selection_state": {},
                            "selection_version": {},
                        },
                        "required": [
                            "agent_action",
                            "assessment_id",
                            "content_sha256",
                            "selection_state",
                            "selection_version",
                        ],
                        "type": "object",
                    },
                }
            ],
        )
        self.assertEqual(
            list(catalog["schema_documents"]),
            ["schemas/work-readiness-v1.schema.json"],
        )

    def test_catalog_publishes_the_exact_plan_submission_contract(self) -> None:
        catalog = build_gateway_catalog(
            (GatewayCapability.PLANNING_PLAN_SUBMIT,),
            requested_version=GATEWAY_CATALOG_VERSION,
        )

        self.assertEqual(
            catalog["operations"],
            [
                {
                    "operation": "planning.plan.submit",
                    "follow_up_actions": ["exit"],
                    "request_schema": {
                        "additionalProperties": False,
                        "properties": {
                            "idempotency_key": PLANNING_IDEMPOTENCY_KEY_SCHEMA,
                            "plan": {"$ref": "schemas/work-plan-v1.schema.json"},
                        },
                        "required": ["idempotency_key", "plan"],
                        "type": "object",
                    },
                    "response_provenance": CONTROL_ROOT_PROVENANCE,
                    "result_schema": {
                        "additionalProperties": False,
                        "properties": {
                            "agent_action": {},
                            "content_sha256": {},
                            "plan_id": {},
                            "plan_sequence": {},
                            "selection_state": {},
                            "selection_version": {},
                        },
                        "required": [
                            "agent_action",
                            "content_sha256",
                            "plan_id",
                            "plan_sequence",
                            "selection_state",
                            "selection_version",
                        ],
                        "type": "object",
                    },
                }
            ],
        )
        self.assertEqual(
            list(catalog["schema_documents"]),
            ["schemas/work-plan-v1.schema.json"],
        )


class PlanningSubmissionContractTests(PlanningExecutionFixture):
    """A bound planner run meets the gateway exactly as the catalogue says."""

    NON_OBJECTS = (None, True, 7, "not an object", ["not", "an", "object"])

    def advertised_follow_ups(self, capability: GatewayCapability) -> set[str]:
        catalog = build_gateway_catalog(
            (capability,), requested_version=GATEWAY_CATALOG_VERSION
        )
        (entry,) = catalog["operations"]
        return set(entry["follow_up_actions"])

    def test_non_object_assessment_is_refused_by_name_and_records_nothing(
        self,
    ) -> None:
        selected = self.select()
        _director, run_id, _attempt = self.start_planner_attempt(selected)
        gateway = self.gateway(run_id)
        before = self.current(selected)

        for index, value in enumerate(self.NON_OBJECTS):
            with self.subTest(assessment=value):
                response = gateway.handle(
                    {
                        "version": 1,
                        "request_id": f"non-object-assessment-{index}",
                        "operation": "planning.readiness.submit",
                        "payload": {
                            "assessment": value,
                            "idempotency_key": f"non-object-assessment-{index}",
                        },
                    }
                )

                self.assertFalse(response["ok"])
                self.assertEqual(
                    response["error"],
                    {
                        "code": "invalid_request",
                        "message": "assessment must be an object",
                    },
                )
                self.assertEqual(self.current(selected), before)

    def test_non_object_plan_is_refused_by_name_and_records_nothing(self) -> None:
        selected = self.select()
        _director, run_id, _attempt = self.start_planner_attempt(selected)
        gateway = self.gateway(run_id)
        self.assertTrue(self.submit_readiness(gateway, key="readiness-ready")["ok"])
        before = self.current(selected)
        self.assertEqual(before["state"], "ready")

        for index, value in enumerate(self.NON_OBJECTS):
            with self.subTest(plan=value):
                response = gateway.handle(
                    {
                        "version": 1,
                        "request_id": f"non-object-plan-{index}",
                        "operation": "planning.plan.submit",
                        "payload": {
                            "plan": value,
                            "idempotency_key": f"non-object-plan-{index}",
                        },
                    }
                )

                self.assertFalse(response["ok"])
                self.assertEqual(
                    response["error"],
                    {"code": "invalid_request", "message": "plan must be an object"},
                )
                self.assertEqual(self.current(selected), before)

    def test_planning_submissions_lead_to_exactly_the_advertised_follow_ups(
        self,
    ) -> None:
        selected = self.select()
        _director, run_id, _attempt = self.start_planner_attempt(selected)
        gateway = self.gateway(run_id)
        work_ready = self.submit_readiness(gateway, key="readiness-work-ready")
        planned = self.submit_plan(gateway, key="plan-after-ready", revision=1)
        other = self.select_other_work_item("PLAN-EXEC-2")
        _director, other_run_id, _attempt = self.start_planner_attempt(other)
        needs_refinement = self.submit_needs_refinement(
            self.gateway(other_run_id), key="readiness-needs-refinement"
        )

        self.assertEqual(work_ready["result"]["agent_action"], "submit_plan")
        self.assertEqual(needs_refinement["result"]["agent_action"], "exit")
        self.assertEqual(planned["result"]["agent_action"], "exit")
        self.assertEqual(
            self.advertised_follow_ups(GatewayCapability.PLANNING_READINESS_SUBMIT),
            {
                work_ready["result"]["agent_action"],
                needs_refinement["result"]["agent_action"],
            },
        )
        self.assertEqual(
            self.advertised_follow_ups(GatewayCapability.PLANNING_PLAN_SUBMIT),
            {planned["result"]["agent_action"]},
        )


if __name__ == "__main__":
    unittest.main()
