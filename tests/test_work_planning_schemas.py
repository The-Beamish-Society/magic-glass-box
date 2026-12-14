"""Conformance of the published planning schemas with their runtime types.

``schemas/work-readiness-v1.schema.json`` and ``schemas/work-plan-v1.schema.json``
are the planner's wire contract; ``WorkReadinessAssessment`` and ``WorkPlan`` are
the runtime acceptance types. Each structural rule is put to both validators and
the exact reason each one gives is asserted. The rules portable JSON Schema
cannot express have their own tests, which state that the published schema
accepts the document and only the runtime refuses it.
"""

from __future__ import annotations

import copy
import json
import re
import sys
import unittest
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from magic_glass_box.domain import ValidationError, canonical_json
from magic_glass_box.work_planning import (
    MAX_WORK_PLAN_BYTES,
    MAX_WORK_READINESS_BYTES,
    WorkPlan,
    WorkReadinessAssessment,
    WorkReadinessVerdict,
)

REPOSITORY = Path(__file__).resolve().parents[1]
# The names the runtime gives the two documents in its refusals.
READINESS = "work-readiness assessment"
PLAN = "work plan"
READINESS_FIELDS = ("schema_version", "verdict", "rationale", "missing_information")
PLAN_REQUIRED_LISTS = (
    "scope",
    "intended_changes",
    "affected_components",
    "red_tests",
    "happy_path_checks",
    "sad_path_checks",
    "required_evidence",
    "sequencing",
)
PLAN_OPTIONAL_LISTS = (
    "exclusions",
    "dependencies",
    "risks",
    "assumptions",
    "unresolved_questions",
    "external_effects",
)
PLAN_LISTS = PLAN_REQUIRED_LISTS + PLAN_OPTIONAL_LISTS
PLAN_FIELDS = ("schema_version", *PLAN_LISTS)
# Every place the two documents carry text, as the path a schema error reports.
TEXT_PATHS = (
    "rationale",
    "missing_information/0",
    *(f"{field}/0" for field in PLAN_LISTS),
)
# Blank text is text str.strip() empties. The schemas name those code points
# one by one, because the shorthand does not travel: in ECMA-262, the dialect
# JSON Schema names for `pattern`, \s leaves out U+0085 and U+001C to U+001F
# and takes in U+FEFF.
NOT_BLANK_PATTERN = (
    "[^\\u0009-\\u000D\\u001C-\\u0020\\u0085\\u00A0\\u1680"
    "\\u2000-\\u200A\\u2028\\u2029\\u202F\\u205F\\u3000]"
)
PYTHON_WHITESPACE = tuple(
    chr(code_point)
    for code_point in range(sys.maxunicode + 1)
    if chr(code_point).isspace()
)
BLANK_TEXTS = (*PYTHON_WHITESPACE, " \r\n\t ", "\u0085\u001c\u2028\u3000")
# Invisible, and whitespace to some regular-expression dialects, but not text
# the runtime treats as blank.
INVISIBLE_TEXTS = ("\ufeff", "\u200b", "\u180e", "\u2060")
BYTE_LIMIT = "x-max-utf8-bytes"


def read_json(*parts: str) -> Any:
    return json.loads(REPOSITORY.joinpath(*parts).read_text(encoding="utf-8"))


def annotated_byte_limits(node: object, pointer: str = "") -> dict[str, int]:
    """Every UTF-8 byte-limit annotation in a schema, keyed by JSON pointer."""
    found: dict[str, int] = {}
    if isinstance(node, dict):
        if BYTE_LIMIT in node:
            found[pointer] = node[BYTE_LIMIT]
        for key, child in node.items():
            found.update(annotated_byte_limits(child, f"{pointer}/{key}"))
    elif isinstance(node, list):
        for index, child in enumerate(node):
            found.update(annotated_byte_limits(child, f"{pointer}/{index}"))
    return found


def keyword_values(node: object, keyword: str, pointer: str = "") -> dict[str, Any]:
    """Every use of one schema keyword, keyed by JSON pointer."""
    found: dict[str, Any] = {}
    if isinstance(node, dict):
        if keyword in node:
            found[pointer] = node[keyword]
        for key, value in node.items():
            found.update(keyword_values(value, keyword, f"{pointer}/{key}"))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found.update(keyword_values(value, keyword, f"{pointer}/{index}"))
    return found


def canonical_size(document: object) -> int:
    return len(canonical_json(document).encode("utf-8"))


class WorkPlanningSchemaConformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.schemas = {
            READINESS: read_json("schemas", "work-readiness-v1.schema.json"),
            PLAN: read_json("schemas", "work-plan-v1.schema.json"),
        }
        for schema in cls.schemas.values():
            Draft202012Validator.check_schema(schema)
        cls.validators = {
            kind: Draft202012Validator(schema) for kind, schema in cls.schemas.items()
        }
        cls.factories = {
            READINESS: WorkReadinessAssessment.from_mapping,
            PLAN: WorkPlan.from_mapping,
        }

    def setUp(self) -> None:
        self.ready = read_json("examples", "work-readiness.json")
        self.needs = read_json("examples", "work-readiness-needs-refinement.json")
        self.plan = read_json("examples", "work-plan.json")

    def changed(self, document: dict[str, Any], **changes: object) -> dict[str, Any]:
        return {**copy.deepcopy(document), **changes}

    def with_text(self, path: str, text: object) -> tuple[str, dict[str, Any], str]:
        """A document holding ``text`` at one of TEXT_PATHS.

        Returns the document kind, the document, and the runtime's name for the
        field in its refusals.
        """
        if path == "rationale":
            return READINESS, self.changed(self.ready, rationale=text), "rationale"
        field = path.removesuffix("/0")
        if field == "missing_information":
            kind, example = READINESS, self.needs
        else:
            kind, example = PLAN, self.plan
        return kind, self.changed(example, **{field: [text]}), f"{field} entry"

    def refusals(
        self, kind: str, document: object
    ) -> tuple[set[tuple[str, str]], str | None]:
        """Where and why the schema refuses a document, and why the runtime does."""
        schema_errors = {
            ("/".join(str(part) for part in error.absolute_path), str(error.validator))
            for error in self.validators[kind].iter_errors(document)
        }
        try:
            self.factories[kind](document)
        except ValidationError as error:
            return schema_errors, str(error)
        return schema_errors, None

    def assert_accepted_by_both(self, kind: str, document: object) -> None:
        self.assertEqual(self.refusals(kind, document), (set(), None))

    def assert_rejected_by_both(
        self,
        kind: str,
        document: object,
        *,
        schema: set[tuple[str, str]],
        runtime: str,
    ) -> None:
        self.assertEqual(self.refusals(kind, document), (schema, runtime))

    def assert_rejected_by_runtime_only(
        self, kind: str, document: object, *, runtime: str
    ) -> None:
        self.assertEqual(self.refusals(kind, document), (set(), runtime))

    def test_examples_are_valid_under_schema_and_runtime_contract(self) -> None:
        self.assertEqual(self.ready["verdict"], "work_ready")
        self.assertEqual(self.needs["verdict"], "needs_refinement")
        for name, kind, example in (
            ("work-readiness", READINESS, self.ready),
            ("work-readiness-needs-refinement", READINESS, self.needs),
            ("work-plan", PLAN, self.plan),
        ):
            with self.subTest(example=name):
                self.assert_accepted_by_both(kind, example)
                self.assertEqual(self.factories[kind](example).to_dict(), example)

    def test_every_field_is_required_by_schema_and_runtime(self) -> None:
        for kind, example, fields in (
            (READINESS, self.ready, READINESS_FIELDS),
            (PLAN, self.plan, PLAN_FIELDS),
        ):
            self.assertEqual(sorted(example), sorted(fields))
            for field in fields:
                document = copy.deepcopy(example)
                del document[field]
                with self.subTest(kind=kind, missing=field):
                    schema_errors, runtime_error = self.refusals(kind, document)
                    # Not the only schema error for an absent verdict: both
                    # verdict conditionals then apply vacuously as well.
                    self.assertIn(("", "required"), schema_errors)
                    self.assertEqual(
                        runtime_error, f"{kind} is missing fields: {field}"
                    )

    def test_unknown_fields_are_rejected_by_schema_and_runtime(self) -> None:
        for kind, example in ((READINESS, self.ready), (PLAN, self.plan)):
            with self.subTest(kind=kind):
                self.assert_rejected_by_both(
                    kind,
                    self.changed(example, unexpected=[]),
                    schema={("", "additionalProperties")},
                    runtime=f"{kind} contains unknown fields: unexpected",
                )

    def test_a_document_that_is_not_an_object_is_rejected_by_schema_and_runtime(
        self,
    ) -> None:
        for kind in (READINESS, PLAN):
            for document in ([], "text", None):
                with self.subTest(kind=kind, document=document):
                    self.assert_rejected_by_both(
                        kind,
                        document,
                        schema={("", "type")},
                        runtime=f"{kind} must be an object",
                    )

    def test_schema_version_must_be_the_number_one(self) -> None:
        for kind, example in ((READINESS, self.ready), (PLAN, self.plan)):
            for version in (True, 0, 2, "1", None, [1]):
                with self.subTest(kind=kind, schema_version=version):
                    self.assert_rejected_by_both(
                        kind,
                        self.changed(example, schema_version=version),
                        schema={("schema_version", "const")},
                        runtime="schema_version must be 1",
                    )
            # JSON has one number type: 1.0 is the number one to both validators.
            with self.subTest(kind=kind, schema_version=1.0):
                self.assert_accepted_by_both(
                    kind, self.changed(example, schema_version=1.0)
                )

    def test_published_verdicts_are_exactly_the_runtime_verdicts(self) -> None:
        self.assertEqual(
            sorted(self.schemas[READINESS]["properties"]["verdict"]["enum"]),
            sorted(verdict.value for verdict in WorkReadinessVerdict),
        )
        for verdict in ("ready", "blocked", "WORK_READY", "", None, 1):
            with self.subTest(verdict=verdict):
                self.assert_rejected_by_both(
                    READINESS,
                    self.changed(self.ready, verdict=verdict),
                    schema={("verdict", "enum")},
                    runtime="readiness verdict is invalid",
                )

    def test_missing_information_must_agree_with_the_verdict(self) -> None:
        with self.subTest(verdict="work_ready"):
            self.assert_rejected_by_both(
                READINESS,
                self.changed(self.ready, missing_information=["One open decision."]),
                schema={("missing_information", "maxItems")},
                runtime="work_ready assessment cannot list missing information",
            )
        with self.subTest(verdict="needs_refinement"):
            self.assert_rejected_by_both(
                READINESS,
                self.changed(self.needs, missing_information=[]),
                schema={("missing_information", "minItems")},
                runtime="needs_refinement assessment requires missing information",
            )

    def test_missing_information_holds_at_most_thirty_two_entries(self) -> None:
        entries = [f"Open decision {index}." for index in range(33)]

        self.assert_accepted_by_both(
            READINESS, self.changed(self.needs, missing_information=entries[:32])
        )
        self.assert_rejected_by_both(
            READINESS,
            self.changed(self.needs, missing_information=entries),
            schema={("missing_information", "maxItems")},
            runtime="missing_information must be a list of at most 32 entries",
        )

    def test_every_plan_list_holds_at_most_sixty_four_entries(self) -> None:
        entries = [f"Entry {index}." for index in range(65)]
        for field in PLAN_LISTS:
            with self.subTest(field=field):
                self.assert_accepted_by_both(
                    PLAN, self.changed(self.plan, **{field: entries[:64]})
                )
                self.assert_rejected_by_both(
                    PLAN,
                    self.changed(self.plan, **{field: entries}),
                    schema={(field, "maxItems")},
                    runtime=f"{field} must be a list of at most 64 entries",
                )

    def test_only_the_required_plan_lists_need_an_entry(self) -> None:
        for field in PLAN_REQUIRED_LISTS:
            with self.subTest(field=field):
                self.assert_rejected_by_both(
                    PLAN,
                    self.changed(self.plan, **{field: []}),
                    schema={(field, "minItems")},
                    runtime=f"{field} must contain at least one entry",
                )
        for field in PLAN_OPTIONAL_LISTS:
            with self.subTest(field=field):
                self.assert_accepted_by_both(
                    PLAN, self.changed(self.plan, **{field: []})
                )

    def test_list_entries_must_be_unique(self) -> None:
        repeated = ["The same entry.", "Another entry.", "The same entry."]
        cases = [(READINESS, self.needs, "missing_information")]
        cases.extend((PLAN, self.plan, field) for field in PLAN_LISTS)
        for kind, example, field in cases:
            with self.subTest(field=field):
                self.assert_rejected_by_both(
                    kind,
                    self.changed(example, **{field: repeated}),
                    schema={(field, "uniqueItems")},
                    runtime=f"{field} entries must be unique",
                )

    def test_lists_must_be_json_arrays(self) -> None:
        cases = [(READINESS, self.ready, "missing_information", 32)]
        cases.extend((PLAN, self.plan, field, 64) for field in PLAN_LISTS)
        for kind, example, field, maximum in cases:
            for value in (None, "text", {"0": "text"}):
                with self.subTest(field=field, value=value):
                    self.assert_rejected_by_both(
                        kind,
                        self.changed(example, **{field: value}),
                        schema={(field, "type")},
                        runtime=f"{field} must be a list of at most {maximum} entries",
                    )

    def test_text_must_be_a_json_string(self) -> None:
        for path in TEXT_PATHS:
            for value in (5, None, ["text"]):
                kind, document, label = self.with_text(path, value)
                with self.subTest(path=path, value=value):
                    self.assert_rejected_by_both(
                        kind,
                        document,
                        schema={(path, "type")},
                        runtime=f"{label} must be text",
                    )

    def test_text_must_not_be_empty(self) -> None:
        for path in TEXT_PATHS:
            kind, document, label = self.with_text(path, "")
            with self.subTest(path=path):
                self.assert_rejected_by_both(
                    kind,
                    document,
                    schema={(path, "minLength"), (path, "pattern")},
                    runtime=f"{label} must not be empty",
                )

    def test_text_must_not_be_blank(self) -> None:
        for path in TEXT_PATHS:
            for blank in BLANK_TEXTS:
                kind, document, label = self.with_text(path, blank)
                with self.subTest(path=path, blank=ascii(blank)):
                    self.assert_rejected_by_both(
                        kind,
                        document,
                        schema={(path, "pattern")},
                        runtime=f"{label} must not be blank",
                    )

    def test_invisible_text_that_is_not_whitespace_is_accepted(self) -> None:
        for path in TEXT_PATHS:
            for text in INVISIBLE_TEXTS:
                kind, document, _label = self.with_text(path, text)
                with self.subTest(path=path, text=ascii(text)):
                    self.assert_accepted_by_both(kind, document)

    def test_blank_text_pattern_names_its_whitespace_by_code_point(self) -> None:
        for kind, schema in self.schemas.items():
            with self.subTest(kind=kind):
                # One pattern on every text position and nowhere else.
                self.assertEqual(
                    keyword_values(schema, "pattern"),
                    dict.fromkeys(annotated_byte_limits(schema), NOT_BLANK_PATTERN),
                )
        # Nothing but \uXXXX escapes, which every dialect reads alike.
        self.assertNotIn("\\", re.sub(r"\\u[0-9A-F]{4}", "", NOT_BLANK_PATTERN))

    def test_blank_text_pattern_agrees_with_strip_on_every_code_point(self) -> None:
        not_blank = re.compile(NOT_BLANK_PATTERN)

        disagreements = [
            f"U+{code_point:04X}"
            for code_point in range(sys.maxunicode + 1)
            if (not_blank.search(chr(code_point)) is None)
            != (chr(code_point).strip() == "")
        ]

        self.assertEqual(disagreements, [])
        self.assertEqual(len(PYTHON_WHITESPACE), 29)

    def test_text_may_have_surrounding_whitespace(self) -> None:
        for path in TEXT_PATHS:
            kind, document, _label = self.with_text(path, "\n  padded text\t ")
            with self.subTest(path=path):
                self.assert_accepted_by_both(kind, document)

    def test_byte_limit_annotations_sit_on_exactly_the_text_positions(self) -> None:
        # The byte-limit test reads its limits from these annotations, so an
        # annotation on a new position has to be added to TEXT_PATHS first.
        self.assertEqual(
            sorted(annotated_byte_limits(self.schemas[READINESS])),
            ["/properties/missing_information/items", "/properties/rationale"],
        )
        plan = self.schemas[PLAN]
        self.assertEqual(sorted(annotated_byte_limits(plan)), ["/$defs/entry"])
        for name in ("entries", "requiredEntries"):
            self.assertEqual(plan["$defs"][name]["items"], {"$ref": "#/$defs/entry"})
        for field in PLAN_LISTS:
            name = "requiredEntries" if field in PLAN_REQUIRED_LISTS else "entries"
            with self.subTest(field=field):
                self.assertEqual(plan["properties"][field], {"$ref": f"#/$defs/{name}"})

    def test_utf8_byte_limits_are_runtime_only_and_equal_the_annotation(self) -> None:
        readiness = annotated_byte_limits(self.schemas[READINESS])
        limits = {
            "rationale": readiness["/properties/rationale"],
            "missing_information/0": readiness["/properties/missing_information/items"],
            **dict.fromkeys(
                (f"{field}/0" for field in PLAN_LISTS),
                annotated_byte_limits(self.schemas[PLAN])["/$defs/entry"],
            ),
        }
        self.assertEqual(sorted(limits), sorted(TEXT_PATHS))
        for path, limit in limits.items():
            # "é" is two bytes, so the second refused text is over the limit in
            # bytes while holding only about half that many characters.
            at_limit = ("a" * limit, "é" * (limit // 2))
            over_limit = ("a" * (limit + 1), "é" * (limit // 2) + "a")
            for text in at_limit:
                kind, document, _label = self.with_text(path, text)
                with self.subTest(path=path, text=text[:1], bytes=limit):
                    self.assertEqual(len(text.encode("utf-8")), limit)
                    self.assert_accepted_by_both(kind, document)
            for text in over_limit:
                kind, document, label = self.with_text(path, text)
                with self.subTest(path=path, text=text[:1], bytes=limit + 1):
                    self.assertEqual(len(text.encode("utf-8")), limit + 1)
                    self.assert_rejected_by_runtime_only(
                        kind, document, runtime=f"{label} exceeds {limit} UTF-8 bytes"
                    )

    def test_nul_is_rejected_by_the_runtime_only(self) -> None:
        for path in TEXT_PATHS:
            kind, document, label = self.with_text(path, "before\x00after")
            with self.subTest(path=path):
                self.assert_rejected_by_runtime_only(
                    kind, document, runtime=f"{label} must not contain NUL"
                )

    def test_readiness_document_limit_is_runtime_only(self) -> None:
        # Every field stays inside its own published limit in both documents;
        # they differ by one byte of canonical JSON.
        self.assertEqual(MAX_WORK_READINESS_BYTES, 24_576)
        entries = [f"{index:02d}" + "a" * 2046 for index in range(11)]
        document = self.changed(self.needs, missing_information=entries, rationale="")
        fill = MAX_WORK_READINESS_BYTES - canonical_size(document)
        at_limit = self.changed(document, rationale="a" * fill)
        over_limit = self.changed(document, rationale="a" * (fill + 1))

        self.assertEqual(canonical_size(at_limit), 24_576)
        self.assert_accepted_by_both(READINESS, at_limit)
        self.assertEqual(canonical_size(over_limit), 24_577)
        self.assert_rejected_by_runtime_only(
            READINESS,
            over_limit,
            runtime="work-readiness assessment exceeds 24576 UTF-8 bytes",
        )

    def test_plan_document_limit_is_runtime_only(self) -> None:
        # As above: per-field limits are respected, the whole document is not.
        self.assertEqual(MAX_WORK_PLAN_BYTES, 65_536)
        entries = [f"{index:02d}" + "a" * 4094 for index in range(15)]
        document = self.changed(self.plan, risks=entries, assumptions=[""])
        fill = MAX_WORK_PLAN_BYTES - canonical_size(document)
        at_limit = self.changed(document, assumptions=["a" * fill])
        over_limit = self.changed(document, assumptions=["a" * (fill + 1)])

        self.assertEqual(canonical_size(at_limit), 65_536)
        self.assert_accepted_by_both(PLAN, at_limit)
        self.assertEqual(canonical_size(over_limit), 65_537)
        self.assert_rejected_by_runtime_only(
            PLAN, over_limit, runtime="work plan exceeds 65536 UTF-8 bytes"
        )

    def test_schema_contract_document_states_the_runtime_only_limits(self) -> None:
        document = " ".join(
            (REPOSITORY / "docs" / "schema-contracts.md")
            .read_text(encoding="utf-8")
            .split()
        )

        for statement in (
            "`work-readiness-v1.schema.json`",
            "`work-plan-v1.schema.json`",
            f"{MAX_WORK_READINESS_BYTES:,} UTF-8 bytes",
            f"{MAX_WORK_PLAN_BYTES:,} UTF-8 bytes",
            "`x-max-utf8-bytes`",
        ):
            with self.subTest(statement=statement):
                self.assertIn(statement, document)


if __name__ == "__main__":
    unittest.main()
