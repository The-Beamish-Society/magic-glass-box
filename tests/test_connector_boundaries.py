"""Authority, wire shape and accounting checks at the two connector boundaries."""

import unittest
from dataclasses import replace
from pathlib import Path

from magic_glass_box import inference as ai
from magic_glass_box import service_sidecar as service
from magic_glass_box.domain import ValidationError
from tests.test_inference_connectors import (
    budget_mapping,
    connector_mapping,
    grant_mapping,
    request_mapping,
    response_for,
)
from tests.test_service_sidecars import (
    operation_spec,
    resource_operation_spec,
    sidecar_spec,
)

SOCKET = Path("/var/run/mgb-test.sock")


class ConnectorBoundaryTests(unittest.TestCase):
    def reject_fields(self, cls, valid, **bad_values):
        # Verify the original at the same boundary as each one-field change.
        cls.from_mapping(valid)
        for key, value in bad_values.items():
            with (
                self.subTest(record=cls.__name__, field=key),
                self.assertRaises(ValidationError),
            ):
                cls.from_mapping({**valid, key: value})

    def test_wire_records_require_objects_and_typed_clients(self):
        for cls in (
            ai.InferenceConnectorSpec,
            ai.InferenceConnectorTransport,
            ai.InferenceConnectorRoute,
            ai.InferenceGrantSpec,
            ai.InferenceUsage,
            ai.InferenceBudgetPolicy,
            ai.InferenceInvocationBudget,
            ai.InferenceInvocationRequest,
            ai.InferenceInvocationResponse,
            service.ServiceSidecarSpec,
            service.ServiceSidecarTransport,
            service.ServiceMapping,
            service.ServiceResource,
            service.ServiceCapability,
            service.ServiceOperationTarget,
            service.ServiceOperationSpec,
            service.ServiceOperationRequest,
            service.ServiceOperationReceipt,
            service.ServiceOperationResponse,
        ):
            with (
                self.subTest(cls=cls),
                self.assertRaisesRegex(ValidationError, "object"),
            ):
                cls.from_mapping([])
        for module in (ai, service):
            with (
                self.subTest(module=module),
                self.assertRaisesRegex(ValidationError, "object"),
            ):
                module._strict_json_object(b'["not an object"]')
        with self.assertRaisesRegex(service.ServiceSidecarError, "request"):
            service.UnixServiceSidecarClient(SOCKET).invoke({})
        with self.assertRaisesRegex(ai.InferenceConnectorError, "request"):
            ai.UnixInferenceConnectorClient(SOCKET).invoke({})

    def test_unix_transport_has_no_fallback_to_other_destinations(self):
        transport = {"kind": "unix", "socket_path": str(SOCKET)}
        for cls in (ai.InferenceConnectorTransport, service.ServiceSidecarTransport):
            self.reject_fields(
                cls, transport, kind="http", socket_path="/run/\x7f.sock"
            )
        with self.assertRaisesRegex(ValidationError, "absolute"):
            service.ServiceSidecarTransport.from_mapping(
                dict(transport, socket_path="local.sock")
            )

    def test_inference_grant_must_match_each_registered_route_dimension(self):
        spec = connector_mapping(SOCKET)
        connector = ai.InferenceConnectorSpec.from_mapping(spec)
        grant = ai.InferenceGrantSpec.from_mapping(grant_mapping())
        connector.validate_grant(grant.connector_name, grant)
        for field, value in (
            ("connector_name", "other"),
            ("provider", "other"),
            ("protocol", "another-protocol"),
            ("credential_scope_sha256", "c" * 64),
        ):
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(
                    ValidationError,
                    field.replace("_sha256", "").replace(
                        "credential_scope", "credential scope"
                    ),
                ),
            ):
                connector.validate_grant(
                    grant.connector_name, replace(grant, **{field: value})
                )
        with self.assertRaises(ValidationError):
            connector.validate_grant(grant.connector_name, grant.to_dict())
        self.reject_fields(
            ai.InferenceGrantSpec, grant_mapping(), budget=[], schema_version=True
        )
        with self.assertRaisesRegex(ValidationError, "missing"):
            ai.InferenceGrantSpec.from_mapping({})
        route = spec["routes"][0]
        for models in ([], ["duplicate", "duplicate"]):
            with self.assertRaisesRegex(ValidationError, "models"):
                ai.InferenceConnectorRoute.from_mapping(dict(route, models=models))
        models = [str(i) + "x" * 240 for i in range(64)]
        routes = [dict(route, name=f"route-{n}", models=models) for n in range(5)]
        with self.assertRaisesRegex(ValidationError, "65536"):
            ai.InferenceConnectorSpec.from_mapping(dict(spec, routes=routes))

    def test_budget_admission_and_metering_have_the_same_currency_and_rate_rules(self):
        policy = ai.InferenceBudgetPolicy.from_mapping(budget_mapping())
        authority = policy.invocation_authority()
        for record in (policy, authority):
            self.reject_fields(
                type(record),
                record.to_dict(),
                currency="EUR",
                cached_input_microusd_per_million_tokens=record.input_microusd_per_million_tokens
                + 1,
            )
        prices = {
            key: 0 for key in budget_mapping() if key.endswith("_per_million_tokens")
        }
        with self.assertRaisesRegex(ValidationError, "price provider usage"):
            ai.InferenceBudgetPolicy.from_mapping({**budget_mapping(), **prices})
        usage = dict(
            input_tokens=1,
            output_tokens=1,
            cached_input_tokens=0,
            reasoning_output_tokens=1,
        )
        self.reject_fields(ai.InferenceUsage, usage, reasoning_output_tokens=2)
        self.assertEqual(
            authority.estimate_microusd(ai.InferenceUsage.from_mapping(usage)), 12
        )
        with self.assertRaisesRegex(ValidationError, "InferenceUsage"):
            authority.estimate_microusd(usage)

    def test_inference_reply_cannot_substitute_a_new_envelope_or_fake_usage(self):
        budget = ai.InferenceBudgetPolicy.from_mapping(budget_mapping())
        req = dict(
            request_mapping(),
            connector_protocol_version=2,
            budget=budget.invocation_authority().to_dict(),
        )
        self.reject_fields(
            ai.InferenceInvocationRequest, req, request=[], invocation_id="x", budget=[]
        )
        request = ai.InferenceInvocationRequest.from_mapping(req)
        reply = dict(
            response_for(request),
            usage=dict(
                input_tokens=5,
                output_tokens=2,
                cached_input_tokens=0,
                reasoning_output_tokens=1,
            ),
        )
        self.reject_fields(
            ai.InferenceInvocationResponse,
            reply,
            outcome="success",
            provider_status=600,
            response=[],
            usage=[],
        )
        with self.assertRaisesRegex(ValidationError, "oversized"):
            ai.InferenceInvocationResponse.from_mapping(
                dict(reply, response={"text": "x" * 300000})
            )
        parsed = ai.InferenceInvocationResponse.from_mapping(reply)
        parsed.validate_correlation(request)
        with self.assertRaisesRegex(ValidationError, "request"):
            parsed.validate_correlation(req)

    def test_operations_must_fit_capability_and_registered_limits(self):
        spec = sidecar_spec(SOCKET)
        operation = operation_spec()
        name = operation.connector_name
        spec.validate_operation(name, operation)
        invalid = (
            (None, "ServiceOperationSpec"),
            (resource_operation_spec(), "schema"),
            (
                replace(operation, mapping=replace(operation.mapping, name="other")),
                "mapping",
            ),
            (
                replace(
                    operation, capability=replace(operation.capability, mode="read")
                ),
                "capability",
            ),
            (replace(operation, response_bytes=spec.response_bytes + 1), "response"),
            (replace(operation, timeout_ms=spec.timeout_ms + 1), "timeout"),
        )
        for candidate, reason in invalid:
            with (
                self.subTest(reason=reason),
                self.assertRaisesRegex(ValidationError, reason),
            ):
                spec.validate_operation(name, candidate)
        self.reject_fields(
            service.ServiceSidecarSpec,
            spec.to_dict(),
            capabilities=[],
            mappings=[],
            deployment_sha256="x",
        )
        self.reject_fields(
            service.ServiceCapability, operation.capability.to_dict(), mode="write"
        )
        with self.assertRaisesRegex(ValidationError, "missing"):
            service.ServiceCapability.from_mapping({})

    def test_git_and_ticket_targets_cannot_exchange_types(self):
        git = operation_spec()
        ticket = resource_operation_spec()
        for item in (ticket.mapping, ticket.target):
            with self.assertRaisesRegex(ValidationError, "repository-backed"):
                _ = item.repository
        self.assertEqual(git.target.repository, git.mapping.repository)
        mapping = git.mapping.to_dict()
        target = git.target.to_dict()
        resource = ticket.mapping.resource.to_dict()
        self.reject_fields(
            service.ServiceMapping,
            mapping,
            host="https://host",
            resource=resource,
            account=" ",
        )
        self.assertEqual(
            service.ServiceMapping.from_mapping(dict(mapping, host="[::1]:443")).host,
            "[::1]:443",
        )
        self.reject_fields(
            service.ServiceOperationTarget,
            target,
            resource=resource,
            object_format="md5",
        )
        with self.assertRaisesRegex(ValidationError, "object format"):
            service.ServiceOperationTarget.from_mapping(
                dict(target, object_format=None)
            )

    def test_parameters_and_targets_are_bound_before_the_request_is_sent(self):
        operation = operation_spec()
        self.reject_fields(
            service.ServiceOperationSpec,
            operation.to_dict(),
            parameters=[],
            schema_version=2,
            idempotency_key="",
            request_bytes=1,
        )
        for params in ({1: "non-string key"}, {"body": "x" * (256 * 1024)}):
            with self.assertRaises(ValidationError):
                operation_spec(parameters=params)
        options = dict(
            operation_id="sop_" + "1" * 32,
            connector_id="ssc_" + "2" * 32,
            connector_protocol_version=1,
            phase="invoke",
            deadline=request_mapping()["deadline"],
        )
        with self.assertRaisesRegex(ValidationError, "operation"):
            service.ServiceOperationRequest.create(operation={}, **options)
        req = service.ServiceOperationRequest.create(operation=operation, **options)
        document = req.to_dict()
        ticket = resource_operation_spec()
        self.reject_fields(
            service.ServiceOperationRequest,
            document,
            phase="retry",
            operation_id="invalid",
            mapping=ticket.mapping.to_dict(),
            target=ticket.target.to_dict(),
            parameters=[],
            request_limit_bytes=1,
            input_sha256="a" * 64,
        )
        with self.assertRaisesRegex(ValidationError, "resource"):
            service.ServiceOperationRequest.from_mapping(
                dict(document, target=dict(document["target"], repository="other/repo"))
            )
        with self.assertRaisesRegex(ValidationError, "digest"):
            service.ServiceOperationRequest.from_mapping(
                dict(document, parameters={"title": "edited"})
            )

    def test_receipt_and_status_must_describe_the_same_operation(self):
        receipt = dict(
            remote_identity="change-42",
            observed_revision="a" * 40,
            evidence_sha256="e" * 64,
            closed_references=["1"],
        )
        self.reject_fields(
            service.ServiceOperationReceipt,
            receipt,
            observed_revision="short",
            closed_references=["1", "1"],
            result=["x" * (4 * 1024 * 1024)],
        )
        with self.assertRaisesRegex(ValidationError, "64"):
            service.ServiceOperationReceipt.from_mapping(
                dict(receipt, closed_references=list(map(str, range(65))))
            )
        req = service.ServiceOperationRequest.create(
            operation=operation_spec(),
            operation_id="sop_" + "1" * 32,
            connector_id="ssc_" + "2" * 32,
            connector_protocol_version=1,
            phase="invoke",
            deadline=request_mapping()["deadline"],
        )
        value = dict(
            req.correlation_dict(),
            outcome="succeeded",
            provider_status=201,
            request_bytes=512,
            response_bytes=128,
            error_code=None,
            retry_after_seconds=None,
            receipt=receipt,
        )
        response = service.ServiceOperationResponse.from_mapping(value)
        response.validate_correlation(req)
        with self.assertRaisesRegex(ValidationError, "request"):
            response.validate_correlation(req.to_dict())
        with self.assertRaisesRegex(ValidationError, "revision"):
            service.ServiceOperationResponse.from_mapping(
                dict(value, receipt=dict(receipt, observed_revision="a" * 64))
            ).validate_correlation(req)
        self.reject_fields(
            service.ServiceOperationResponse,
            value,
            outcome="unknown",
            provider_status=99,
        )
        with self.assertRaisesRegex(ValidationError, "reconcil"):
            service.ServiceOperationResponse.from_mapping(
                dict(value, outcome="not_found")
            )
