"""Exact integration evidence must survive a round trip without losing authority."""

import unittest
from dataclasses import replace
from unittest.mock import Mock

from magic_glass_box.gates import (
    ExactGateInputs,
    GateError,
    GateOutcome,
    GatePolicyManifest,
    GatePolicySpec,
    ReviewEvidence,
    ReviewSeparation,
    RunProvenance,
    ValidationEvidence,
    ValidationGate,
    parse_gate_evidence,
    resolve_gate_policy_request,
)


class GateBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.gate = ValidationGate("unit", "sha256:" + "a" * 64, ("make", "test"))
        self.policy = GatePolicySpec(
            1, ReviewSeparation.DIFFERENT_PROFILE, (self.gate,)
        )
        self.candidate = {
            "id": "cnd_" + "1" * 32,
            "project_id": "boxp_" + "2" * 32,
            "context_version_id": "ctx_" + "3" * 32,
            "work_thread_id": "wth_" + "4" * 32,
            "object_format": "sha1",
            "base_revision": "5" * 40,
            "head_revision": "6" * 40,
            "tree_revision": "7" * 40,
        }
        self.manifest = GatePolicyManifest.bind(
            self.candidate, default_branch="main", policy=self.policy
        )
        self.inputs = ExactGateInputs.from_policy("gpl_" + "8" * 32, self.manifest)

    def assert_invalid_fields(self, record, **cases):
        for field, value in cases.items():
            with (
                self.subTest(record=type(record).__name__, field=field),
                self.assertRaises(GateError),
            ):
                replace(record, **{field: value})

    def test_requests_fail_before_resolution_on_ambiguous_authority(self):
        validation = {
            "name": "unit",
            "image": "python:3.11",
            "command": ["make", "test"],
        }
        request = {
            "schema_version": 1,
            "review_separation": "different_profile",
            "validations": [validation],
        }
        resolver = Mock()
        for raw in (
            [],
            {},
            dict(request, override=True),
            dict(request, schema_version=True),
            *(
                dict(request, validations=v)
                for v in (None, [None], [{}], [dict(validation, extra=True)])
            ),
        ):
            with self.subTest(raw=raw), self.assertRaises(GateError):
                resolve_gate_policy_request(raw, image_resolver=resolver)
        resolver.assert_not_called()
        resolver.return_value = object()
        with self.assertRaisesRegex(GateError, "resolver"):
            resolve_gate_policy_request(request, image_resolver=resolver)
        resolver.return_value = Mock(image_id=self.gate.image_id, declared_volumes=())
        self.assertEqual(
            resolve_gate_policy_request(request, image_resolver=resolver), self.policy
        )
        resolver.assert_called_with("python:3.11")

    def test_command_and_policy_are_immutable_and_canonical(self):
        self.assertEqual(self.policy.validation("unit"), self.gate)
        with self.assertRaisesRegex(GateError, "not required"):
            self.policy.validation("lint")
        for command in ((), ["make"], ("make", "\0test")):
            with self.subTest(command=command), self.assertRaises(GateError):
                replace(self.gate, command=command)
        self.assert_invalid_fields(self.gate, name="../lint")
        self.assert_invalid_fields(
            self.policy,
            review_separation="different_profile",
            maintainer_approval=1,
            validations=[self.gate],
        )
        for validations in (("unit",), (self.gate, replace(self.gate, name="lint"))):
            with self.assertRaises(GateError):
                replace(self.policy, validations=validations)
        with self.assertRaises(GateError):
            GatePolicySpec.from_mapping(dict(self.policy.to_dict(), validations={}))

    def test_revision_binding_pins_all_three_git_objects(self):
        revision = dict(
            candidate_id=self.candidate["id"],
            object_format="sha256",
            base_revision="a" * 64,
            head_revision="b" * 64,
            tree_revision="c" * 64,
        )
        options = dict(default_branch="main", policy=self.policy)
        bound = GatePolicyManifest.bind_revision(self.candidate, revision, **options)
        self.assertEqual(
            (bound.expected_base_revision, bound.head_revision, bound.tree_revision),
            ("a" * 64, "b" * 64, "c" * 64),
        )
        for bad in (None, {}):
            with self.assertRaises(GateError):
                GatePolicyManifest.bind(bad, **options)
            with self.assertRaises(GateError):
                GatePolicyManifest.bind_revision(self.candidate, bad, **options)
        with self.assertRaises(GateError):
            GatePolicyManifest.bind_revision(None, revision, **options)
        with self.assertRaises(GateError):
            GatePolicyManifest.bind(self.candidate, default_branch="main", policy={})
        with self.assertRaises(GateError):
            ExactGateInputs.from_policy(self.inputs.policy_id, {})
        with self.assertRaises(GateError):
            self.inputs.assert_matches({})
        self.assert_invalid_fields(
            self.manifest,
            schema_version=True,
            repository_identity="boxp_" + "9" * 32,
            integration_ref="main",
            object_format="md5",
            policy={},
        )
        self.assert_invalid_fields(
            self.inputs,
            policy_id="id",
            candidate_id="id",
            repository_identity="id",
            integration_ref="main",
            object_format="md5",
            expected_base_revision="a" * 64,
            tree_revision="b" * 64,
            head_revision="c" * 64,
            policy_revision="0" * 40,
        )

    def test_evidence_parsers_reject_wrong_shapes_and_cross_kind_payloads(self):
        for cls in (
            ValidationGate,
            GatePolicySpec,
            GatePolicyManifest,
            ExactGateInputs,
            ReviewEvidence,
            ValidationEvidence,
            RunProvenance,
        ):
            for invalid in ([], {"unknown": True}, {}):
                with (
                    self.subTest(cls=cls, invalid=invalid),
                    self.assertRaises(GateError),
                ):
                    cls.from_mapping(invalid)
        for raw in (None, {"kind": "approved"}):
            with self.assertRaises(GateError):
                parse_gate_evidence(raw)

    def test_review_provenance_must_bind_distinct_attempts(self):
        def participant(digit):
            return RunProvenance(
                *(
                    prefix + "_" + digit * 32
                    for prefix in ("run", "att", "agp", "apv", "kid", "boxu")
                )
            )

        producer = participant("a")
        reviewer = participant("b")
        review = ReviewEvidence(
            1,
            self.inputs,
            GateOutcome.PASSED,
            ReviewSeparation.DIFFERENT_PROFILE,
            producer,
            reviewer,
        )
        self.assertEqual(parse_gate_evidence(review.to_dict()), review)
        self.assert_invalid_fields(producer, attempt_id=producer.run_id)
        self.assert_invalid_fields(
            review,
            inputs={},
            outcome="passed",
            separation=None,
            producer=producer.to_dict(),
            reviewer=replace(reviewer, attempt_id=producer.attempt_id),
        )
        with self.assertRaisesRegex(GateError, "kind"):
            ReviewEvidence.from_mapping(dict(review.to_dict(), kind="local_validation"))

    def test_validation_rejects_inconsistent_execution_metadata(self):
        evidence = ValidationEvidence(
            1,
            self.inputs,
            GateOutcome.FAILED,
            "unit",
            self.gate.image_id,
            self.gate.command_sha256,
            "run_" + "f" * 32,
            255,
            0,
            "d" * 64,
            0,
        )
        self.assertEqual(parse_gate_evidence(evidence.to_dict()), evidence)
        self.assert_invalid_fields(
            evidence,
            schema_version=True,
            inputs={},
            outcome="failed",
            validation_name="!",
            image_id="python",
            command_sha256="a",
            sandbox_id="local",
            exit_code=256,
            duration_ms=-1,
            output_sha256="0",
            output_bytes=-1,
        )
        with self.assertRaisesRegex(GateError, "kind"):
            ValidationEvidence.from_mapping(
                dict(evidence.to_dict(), kind="independent_review")
            )
