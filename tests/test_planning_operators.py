from __future__ import annotations

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import TestCase

from jsonschema import Draft202012Validator

from magic_glass_box.cli import build_parser, main
from magic_glass_box.domain import ValidationError, canonical_json
from magic_glass_box.planning_director import PlanningDirector
from magic_glass_box.service import ControlPlane
from magic_glass_box.work_planning import WorkPlanDisposition
from tests.planning_execution_helpers import (
    PlanningExecutionFixture,
    plan_value,
    readiness_value,
)
from tests.test_work_planning_rulings import PlanningWriterFixture


class PlanningOperatorTests(PlanningExecutionFixture):
    def cli(self, *args: str, error: str | None = None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--db", str(self.database_path), "planning", *args])
        if error:
            self.assertEqual(code, 2, out.getvalue())
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(json.loads(err.getvalue())["error"]["type"], error)
            return
        self.assertEqual((code, err.getvalue()), (0, ""))
        return json.loads(out.getvalue())

    def select_args(self, actor="operator"):
        return [
            "select",
            "default",
            "--project",
            "planning-execution",
            "--work-item",
            self.work_item["id"],
            "--planner",
            "Planner",
            "--source-revision",
            self.SOURCE_REVISION,
            "--expected-configuration-version",
            "1",
            "--expected-context-version",
            self.project["context_version_id"],
            "--expected-work-item-version",
            self.work_item["work_item_version_id"],
            "--expected-thread-generation",
            "1",
            "--expected-thread-version",
            "1",
            "--idempotency-key",
            "select-operator-1",
            "--selected-by",
            actor,
        ]

    def test_selection_requires_authority_and_exact_pins_then_reopens(self):
        self.cli(*self.select_args("other"), error="ConflictError")
        for flag in (
            "--expected-configuration-version",
            "--expected-thread-version",
            "--expected-thread-generation",
            "--expected-context-version",
            "--expected-work-item-version",
        ):
            with self.subTest(flag=flag):
                args = self.select_args()
                args[args.index(flag) + 1] = "2"
                self.cli(*args, error="ConcurrentUpdateError")
        self.assertEqual(self.cli("list", "--project", "planning-execution"), [])
        selected = self.cli(*self.select_args())
        self.assertEqual(self.cli(*self.select_args()), selected)
        stored = self.database.get_work_planning_selection(selected["id"])
        for field in (
            "id",
            "project_key",
            "work_item_id",
            "work_item_version_id",
            "work_item_version",
            "work_thread_id",
            "thread_generation",
            "thread_version",
            "context_version_id",
            "context_version",
            "planner_profile_name",
            "planner_profile_version_id",
            "planner_profile_version",
            "configuration_name",
            "configuration_version_id",
            "configuration_version",
            "source_revision",
            "environment_sha256",
            "content_sha256",
            "created_at",
            "updated_at",
        ):
            self.assertEqual(selected[field], stored[field], field)
        self.assertIsNone(selected["planner_run_id"])
        self.assertIsNone(selected["open_ruling_id"])
        self.assertFalse(selected["can_extend"])
        self.assertEqual(selected["state"], "selected")
        self.assertEqual(selected["selected_by"], "operator")
        self.assertEqual(selected["source_revision"], self.SOURCE_REVISION)
        self.assertEqual(selected["work_item_id"], self.work_item["id"])
        self.assertEqual(
            selected["responsibility"]["next_action"], "submit_work_readiness"
        )
        self.assertEqual(list(self.database.iter_active_runs()), [])
        self.assertEqual(self.cli("show", selected["id"])["version"], 1)
        self.cli("show", "missing", error="NotFoundError")

    def disposition_args(self, selection):
        plan = selection["current_plan"]
        return [
            "disposition",
            selection["id"],
            "--plan",
            plan["id"],
            "--plan-sha256",
            plan["content_sha256"],
            "--expected-version",
            str(selection["version"]),
            "--recorded-by",
            "operator",
            "--spec",
            str(self.root / "decision.json"),
        ]

    def test_show_escapes_terminal_controls_without_changing_the_reviewed_text(self):
        selected = self.select()
        _, run, _ = self.start_planner_attempt(selected)
        controls = (
            "".join(map(chr, range(0x7F, 0xA0)))
            + "\u061c\u200e\u200f\u2028\u2029\u202a\u202b\u202c\u202d\u202e"
            + "\u2066\u2067\u2068\u2069"
        )
        prose = "café 東京 " + controls + r" literal \u202e"
        self.gateway(run).handle(
            {
                "version": 1,
                "request_id": "request-visible-controls",
                "operation": "planning.readiness.submit",
                "payload": {
                    "assessment": readiness_value(rationale=prose),
                    "idempotency_key": "visible-controls",
                },
            }
        )
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(
                ["--db", str(self.database_path), "planning", "show", selected["id"]]
            )
        self.assertEqual(code, 0)
        raw = out.getvalue()
        self.assertEqual(json.loads(raw)["readiness"]["assessment"]["rationale"], prose)
        self.assertIn("café 東京", raw)
        self.assertFalse(set(controls).intersection(raw))
        self.assertIn(r"\u202e", raw)
        self.assertIn(r"\u009b", raw)
        self.assertIn(r"literal \\u202e", raw)

    def test_cli_accepts_a_valid_decision_larger_than_the_encoded_browser_form(self):
        _, selection = self.drive_to_planned()
        decision = dict(
            schema_version=1,
            decision="changes_requested",
            summary="é" * 3600,
            details=["First\u2028second"],
        )
        (self.root / "decision.json").write_text(
            json.dumps(decision, ensure_ascii=False)
        )
        self.assertEqual(
            self.cli(*self.disposition_args(selection))["disposition"], decision
        )

    def test_examine_one_plan_but_keep_the_project_list_redacted_and_bounded(self):
        _, selection = self.drive_to_planned()
        full = self.cli("show", selection["id"])
        self.assertEqual(full["current_plan"], selection["current_plan"])
        self.assertEqual(full["plans"][0]["plan"], plan_value())
        self.assertEqual(full["readiness"], selection["readiness"])
        self.assertEqual(full["events"], selection["events"])
        self.assertEqual(full["runs"], selection["runs"])
        self.assertEqual(full["rulings"], [])
        for key in ("environment", "request", "idempotency_key"):
            self.assertNotIn(key, full)
        other = self.select_other_work_item("second")
        args = ["list", "--project", "planning-execution"]
        self.assertEqual(
            [x["id"] for x in self.cli(*args, "--limit", "1")], [other["id"]]
        )
        rows = self.cli(*args, "--state", "planned")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], selection["id"])
        self.assertEqual(
            rows[0]["plan_sha256"], selection["current_plan"]["content_sha256"]
        )
        self.assertEqual(rows[0]["plan_id"], selection["current_plan"]["id"])
        self.assertEqual(rows[0]["responsibility"], selection["responsibility"])
        self.assertEqual(rows[0]["readiness_verdict"], "work_ready")
        self.assertNotIn(plan_value()["scope"][0], json.dumps(rows))
        self.assertFalse(
            {
                "plans",
                "environment",
                "events",
                "request",
                "current_plan",
                "readiness",
                "idempotency_key",
            }
            & rows[0].keys()
        )
        self.cli(*args, "--state", "invented", error="ValidationError")
        self.cli(*args, "--limit", "101", error="ValidationError")
        self.cli(*args, "--limit", "0", error="ValidationError")

    def test_review_requires_the_authorized_human_exact_plan_and_current_version(self):
        _, selection = self.drive_to_planned()
        self.database.set_work_planning_authority(
            project_key="planning-execution",
            user_handle="planner-user",
            can_select=False,
            can_disposition=True,
            expected_version=0,
            changed_by=self.operator["id"],
        )
        path = self.root / "decision.json"
        decision = dict(
            schema_version=1, decision="approved", summary="Ready.", details=[]
        )
        path.write_text(json.dumps(decision))
        args = self.disposition_args(selection)
        for flag, value, error in (
            ("--plan", "wrong", "ConflictError"),
            ("--plan-sha256", "a" * 64, "ConflictError"),
            ("--expected-version", "1", "ConcurrentUpdateError"),
            ("--recorded-by", "other", "ConflictError"),
            ("--recorded-by", "planner-user", "ConflictError"),
        ):
            with self.subTest(flag=flag, value=value):
                changed = list(args)
                changed[changed.index(flag) + 1] = value
                self.cli(*changed, error=error)
        self.assertEqual(self.current(selection), selection)
        self.assertEqual(self.cli(*args)["disposition"], decision)
        approved = self.cli("show", selection["id"])
        self.assertTrue(approved["approval_effective"])
        self.assertEqual(approved["current_disposition"]["recorded_by"], "operator")
        (summary,) = self.cli("list", "--project", "planning-execution")
        self.assertEqual(
            summary["disposition_id"], approved["current_disposition"]["id"]
        )
        self.assertEqual(summary["decision"], "approved")
        self.assertEqual(summary["plan_sequence"], 1)
        self.assertEqual(summary["planner_run_id"], selection["runs"][-1]["run_id"])
        self.assertIsNone(summary["open_ruling_id"])
        self.assertNotIn("Ready.", json.dumps(summary))
        self.assertEqual(approved["responsibility"]["next_action"], "admit_producer")
        self.cli(*args, error="ConcurrentUpdateError")
        self.change_project_context()
        stale = self.cli("show", selection["id"])
        self.assertFalse(stale["approval_effective"])
        self.assertTrue(stale["stale_reasons"])
        self.assertEqual(
            stale["responsibility"]["next_action"],
            "create_materially_revised_selection",
        )

    def test_changes_requested_need_actionable_feedback(self):
        _, selection = self.drive_to_planned()
        path = self.root / "decision.json"
        path.write_text('{"decision":"approved","decision":"changes_requested"}')
        args = self.disposition_args(selection)
        self.cli(*args, error="InputError")
        decision = dict(
            schema_version=1,
            decision="changes_requested",
            summary="Missing cases.",
            details=[],
        )
        path.write_text(json.dumps(decision))
        self.cli(*args, error="ValidationError")
        self.assertEqual(self.current(selection), selection)
        decision["details"] = ["Specify the error code for invalid inputs."]
        path.write_text(json.dumps(decision))
        self.assertEqual(self.cli(*args)["disposition"], decision)
        changed = self.cli("show", selection["id"])
        self.assertEqual(
            changed["responsibility"]["next_action"], "submit_corrected_work_plan"
        )
        self.assertFalse(changed["approval_effective"])

    def test_ruling_checks_owner_and_version_before_extending_once(self):
        _, _, selection = self.drive_to_first_ruling()
        args = [
            "resolve-ruling",
            selection["id"],
            "--decision",
            "continue",
            "--reason",
            "One final correction.",
            "--expected-version",
            str(selection["version"]),
            "--resolved-by",
        ]
        self.cli(*args, "other", error="ConflictError")
        self.assertEqual(self.current(selection), selection)
        opened = self.cli("show", selection["id"])
        self.assertTrue(opened["can_extend"])
        self.assertEqual(opened["open_ruling_id"], selection["rulings"][0]["id"])
        resolved = self.cli(*args, "operator")
        self.assertFalse(resolved["can_extend"])
        self.assertIsNone(resolved["open_ruling_id"])
        self.assertEqual(resolved["state"], "changes_requested")
        self.cli(*args, "operator", error="ConcurrentUpdateError")
        history = self.cli("show", selection["id"])["rulings"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["decision"], "continue")
        self.assertEqual(history[0]["reason"], "One final correction.")
        self.assertEqual(history[0]["resolved_by"], "operator")


class ExtensionProjectionTests(PlanningWriterFixture):
    def test_exhausted_extension_is_never_offered_again(self):
        control = ControlPlane(self.database)
        third = self.past_extension()
        PlanningDirector(control).advance(
            third["id"], expected_version=third["version"]
        )
        opened = control.get_work_planning_selection(third["id"])
        self.assertEqual(opened["state"], "ruling_required")
        self.assertEqual(opened["open_ruling_id"], opened["rulings"][1]["id"])
        self.assertFalse(opened["can_extend"])


class DispositionContractTests(TestCase):
    def setUp(self):
        repo = Path(__file__).resolve().parents[1]
        self.schema = json.loads(
            (repo / "schemas/work-plan-disposition-v1.schema.json").read_text()
        )
        self.example = json.loads(
            (repo / "examples/work-plan-disposition.json").read_text()
        )

    def test_list_defaults_to_a_bounded_project_query(self):
        args = build_parser().parse_args(["planning", "list", "--project", "labels"])
        self.assertEqual(args.limit, 100)
        self.assertIsNone(args.state)

    def test_published_disposition_and_runtime_agree_on_structural_boundaries(self):
        Draft202012Validator.check_schema(self.schema)
        validator = Draft202012Validator(self.schema)
        example = self.example
        self.assertEqual(example["decision"], "changes_requested")
        for valid in (example, example | {"decision": "approved", "details": []}):
            validator.validate(valid)
            WorkPlanDisposition.from_mapping(valid)
        for change in (
            {"decision": "land"},
            {"summary": "  "},
            {"schema_version": 2},
            {"details": []},
            {"details": ["a", "a"]},
            {"details": ["  "]},
            {"details": [str(i) for i in range(33)]},
            {"unknown": True},
        ):
            with self.subTest(change=change):
                invalid = example | change
                self.assertFalse(validator.is_valid(invalid))
                with self.assertRaises(ValidationError):
                    WorkPlanDisposition.from_mapping(invalid)
        for key in example:
            with self.subTest(omitted=key):
                invalid = dict(example)
                del invalid[key]
                self.assertFalse(validator.is_valid(invalid))
                with self.assertRaises(ValidationError):
                    WorkPlanDisposition.from_mapping(invalid)

    def test_disposition_utf8_annotations_match_multibyte_field_limits(self):
        fields = self.schema["properties"]
        for name, field, limit in (
            ("summary", fields["summary"], 8192),
            ("details", fields["details"]["items"], 2048),
        ):
            with self.subTest(field=name):
                self.assertEqual(field["x-max-utf8-bytes"], limit)
                text = "é" * (limit // 2)
                self.assertEqual(len(text.encode()), limit)
                valid = self.example | {name: text if name == "summary" else [text]}
                self.assertEqual(
                    WorkPlanDisposition.from_mapping(valid).to_dict(), valid
                )
                over = text + "x"
                invalid = self.example | {name: over if name == "summary" else [over]}
                with self.assertRaisesRegex(
                    ValidationError, f"exceeds {limit} UTF-8 bytes"
                ):
                    WorkPlanDisposition.from_mapping(invalid)

    def test_disposition_canonical_limit_includes_json_escaping_and_utf8(self):
        limit = self.schema["x-max-canonical-utf8-bytes"]
        self.assertEqual(limit, 24576)
        document = self.example | {
            "summary": "",
            "details": [f'Change "{i}"\n' + "é" * 990 for i in range(10)],
        }
        document["summary"] = "s" * (limit - len(canonical_json(document).encode()))
        self.assertEqual(len(canonical_json(document).encode()), limit)
        self.assertEqual(WorkPlanDisposition.from_mapping(document).to_dict(), document)
        document["summary"] += "x"
        self.assertEqual(len(canonical_json(document).encode()), limit + 1)
        with self.assertRaisesRegex(
            ValidationError, "disposition exceeds 24576 UTF-8 bytes"
        ):
            WorkPlanDisposition.from_mapping(document)
