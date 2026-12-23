from __future__ import annotations

import unittest
from collections.abc import Callable
from contextlib import closing
from unittest import mock

from magic_glass_box.control_room import ControlRoom
from magic_glass_box.db import (
    ConcurrentUpdateError,
    ConflictError,
    Database,
    NotFoundError,
    StorageError,
)
from magic_glass_box.domain import ValidationError
from magic_glass_box.planning_director import PlanningDirector
from tests.planning_execution_helpers import (
    PlanningExecutionFixture,
    RecordingCoordinator,
    fail_after_statement,
)

# Every durable row a planning writer can touch, for proving a refusal or an
# interrupted write left nothing behind.
STORED_ROWS = (
    ("selections", "SELECT * FROM work_planning_selections ORDER BY id"),
    ("events", "SELECT * FROM work_planning_events ORDER BY id"),
    ("bindings", "SELECT * FROM work_planning_run_bindings ORDER BY run_id"),
    ("rulings", "SELECT * FROM work_planning_rulings ORDER BY id"),
    (
        "extensions",
        "SELECT * FROM work_planning_correction_extensions ORDER BY selection_id",
    ),
    ("assessments", "SELECT * FROM work_readiness_assessments ORDER BY id"),
    ("plans", "SELECT * FROM work_plans ORDER BY id"),
    ("dispositions", "SELECT * FROM work_plan_dispositions ORDER BY id"),
    ("runs", "SELECT * FROM runs ORDER BY id"),
    ("attempts", "SELECT * FROM run_attempts ORDER BY id"),
)

IN_FLIGHT_STATES = (
    "selected",
    "needs_refinement",
    "ready",
    "planned",
    "changes_requested",
)
SETTLED_STATES = (
    "ruling_required",
    "replan_required",
    "approved",
    "failed",
    "cancelled",
)
ALL_STATES = IN_FLIGHT_STATES + SETTLED_STATES

VERSION_CHANGED = "work-planning selection version changed"
MALFORMED_VERSION = "expected_selection_version must be a positive integer"
MALFORMED_VERSIONS = (0, -1, True, "9", 9.0)
MISSING_SELECTION_ID = "wps_" + "0" * 32
MISSING_SELECTION = f"work-planning selection not found: {MISSING_SELECTION_ID}"
REASON_LIMIT_BYTES = 8192
MALFORMED_REASONS = (
    ("blank", " \t\n", "reason must not be blank"),
    ("empty", "", "reason must not be empty"),
    ("not text", None, "reason must be text"),
    ("NUL", "stop\x00here", "reason must not contain NUL"),
    (
        "one byte too long",
        "r" * (REASON_LIMIT_BYTES + 1),
        "reason exceeds 8192 UTF-8 bytes",
    ),
    (
        "too many bytes in fewer characters",
        "é" * (REASON_LIMIT_BYTES // 2 + 1),
        "reason exceeds 8192 UTF-8 bytes",
    ),
)

RULING_REASON = "One explicit final correction is proportionate."
RULING_OUTCOMES = (
    (
        "continue",
        "changes_requested",
        {
            "kind": "planner",
            "subject": "Planner",
            "next_action": "submit_corrected_work_plan",
        },
    ),
    (
        "replan",
        "replan_required",
        {
            "kind": "selector",
            "subject": "operator",
            "next_action": "create_materially_revised_selection",
        },
    ),
    (
        "cancel",
        "cancelled",
        {"kind": "selector", "subject": "operator", "next_action": "none"},
    ),
)
NOT_AWAITING_RULING = "work-planning selection is not awaiting an owner ruling"
NOT_AWAITING_CORRECTION = "work-planning selection is not awaiting correction"
LACKS_DISPOSITION_AUTHORITY = "user lacks project-local plan disposition authority"

FAILURE_REASON = "The planner run ended without the artifact it owed."
CANNOT_FAIL = "work-planning selection cannot fail from its current state"
FAILURE_RUN_NOT_BOUND = "failure run is not bound to this planning selection"


def without(record: dict[str, object], *keys: str) -> dict[str, object]:
    return {key: value for key, value in record.items() if key not in keys}


class PlanningWriterFixture(PlanningExecutionFixture):
    """Reach each selection state and compare every stored planning row."""

    def stored(self) -> dict[str, list[tuple[object, ...]]]:
        with closing(self.database.connect()) as connection:
            return {
                name: [tuple(row) for row in connection.execute(query)]
                for name, query in STORED_ROWS
            }

    def assert_refused(
        self,
        error: type[Exception],
        message: str,
        call: Callable[..., object],
        *args: object,
        **kwargs: object,
    ) -> None:
        """The call raises exactly this error and writes nothing."""

        before = self.stored()
        with self.assertRaises(error) as refusal:
            call(*args, **kwargs)
        self.assertIs(type(refusal.exception), error)
        self.assertEqual(str(refusal.exception), message)
        self.assertEqual(self.stored(), before)

    def assert_rolled_back_after(
        self,
        fragment: str,
        call: Callable[..., object],
        *args: object,
        **kwargs: object,
    ) -> None:
        """Interrupt the call right after `fragment` runs; nothing may remain."""

        before = self.stored()
        with (
            mock.patch.object(
                self.database,
                "_connection",
                new=lambda connection=None: fail_after_statement(
                    self.database, fragment
                ),
            ),
            self.assertRaises(RuntimeError) as interrupted,
        ):
            call(*args, **kwargs)
        self.assertEqual(
            str(interrupted.exception), f"injected failure after {fragment}"
        )
        self.assertEqual(self.stored(), before)

    def assert_written_between(self, earliest: str, written_at: str) -> None:
        self.assertLessEqual(earliest, written_at)
        self.assertLessEqual(written_at, self.database.now())

    def grant_authority(
        self,
        handle: str,
        *,
        can_select: bool = False,
        can_disposition: bool = True,
        expected_version: int = 0,
    ) -> None:
        self.database.set_work_planning_authority(
            project_key="planning-execution",
            user_handle=handle,
            can_select=can_select,
            can_disposition=can_disposition,
            expected_version=expected_version,
            changed_by=self.operator["id"],
        )

    def second_owner(self) -> dict[str, object]:
        """A plan-disposition owner who did not select the work item."""

        self.grant_authority("other")
        return self.other

    def author_correction(
        self,
        director: PlanningDirector,
        changes: dict[str, object],
        *,
        revision: int,
    ) -> dict[str, object]:
        """Let the bound correction planner answer, then send that plan back."""

        director.advance(changes["id"], expected_version=changes["version"])
        run_id = self.current(changes)["runs"][-1]["run_id"]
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
            container_id=f"planner-correction-{revision}-container",
            container_name=f"planner-correction-{revision}",
            image_id="planner@sha256:abc",
        )
        self.submit_plan(
            self.gateway(run_id), key=f"corrected-plan-{revision}", revision=revision
        )
        self.finish_attempt(attempt, workspace_name=f"workspace-correction-{revision}")
        return self.request_plan_changes(self.current(changes), round_number=revision)

    def at_ceiling(self) -> tuple[PlanningDirector, dict[str, object]]:
        """Two plans, both sent back; no ruling has been opened yet."""

        director, planned = self.drive_to_planned()
        changes = self.request_plan_changes(planned, round_number=1)
        return director, self.author_correction(director, changes, revision=2)

    def past_extension(self) -> dict[str, object]:
        """Three plans, all sent back, the one extension authorised and used."""

        director, at_ceiling = self.at_ceiling()
        director.advance(at_ceiling["id"], expected_version=at_ceiling["version"])
        continued = self.resolve_ruling(self.current(at_ceiling), decision="continue")
        return self.author_correction(director, continued, revision=3)

    def in_state(self, state: str) -> dict[str, object]:
        """Drive a fresh selection to `state`; `runs[0]` is its first bound run."""

        selection = {
            "selected": self._selected,
            "needs_refinement": self._needs_refinement,
            "ready": self._ready,
            "planned": self._planned,
            "changes_requested": self._changes_requested,
            "ruling_required": self._ruling_required,
            "replan_required": self._replan_required,
            "approved": self._approved,
            "failed": self._failed,
            "cancelled": self._cancelled,
        }[state]()
        self.assertEqual(selection["state"], state)
        return selection

    def _selected(self) -> dict[str, object]:
        selected = self.select()
        self.start_planner_attempt(selected)
        return self.current(selected)

    def _needs_refinement(self) -> dict[str, object]:
        selected = self.select()
        _director, run_id, _attempt = self.start_planner_attempt(selected)
        self.submit_needs_refinement(self.gateway(run_id), key="needs-refinement")
        return self.current(selected)

    def _ready(self) -> dict[str, object]:
        selected = self.select()
        _director, run_id, _attempt = self.start_planner_attempt(selected)
        self.submit_readiness(self.gateway(run_id), key="ready-only")
        return self.current(selected)

    def _planned(self) -> dict[str, object]:
        return self.drive_to_planned()[1]

    def _changes_requested(self) -> dict[str, object]:
        return self.request_plan_changes(self._planned(), round_number=1)

    def _ruling_required(self) -> dict[str, object]:
        return self.drive_to_first_ruling()[2]

    def _replan_required(self) -> dict[str, object]:
        return self.resolve_ruling(self._ruling_required(), decision="replan")

    def _approved(self) -> dict[str, object]:
        return self.approve(self._planned())

    def _failed(self) -> dict[str, object]:
        selected = self._selected()
        return self.database.fail_work_planning_selection(
            selected["id"],
            expected_selection_version=selected["version"],
            reason="The planner run was lost.",
            run_id=selected["runs"][0]["run_id"],
        )

    def _cancelled(self) -> dict[str, object]:
        return self.resolve_ruling(self._ruling_required(), decision="cancel")


class RulingOpeningTests(PlanningWriterFixture):
    """A ruling opens once, and only when the next plan would pass the ceiling."""

    def open_ruling(
        self, selection: dict[str, object], *, version: object = None
    ) -> bool:
        return self.database.open_work_planning_ruling_if_required(
            selection["id"],
            expected_selection_version=(
                selection["version"] if version is None else version
            ),
        )

    def test_no_ruling_opens_while_an_ordinary_correction_round_remains(self) -> None:
        changes = self.in_state("changes_requested")
        before = self.stored()

        self.assertIs(self.open_ruling(changes), False)

        self.assertEqual(self.stored(), before)

    def test_ceiling_opens_exactly_one_ruling_and_records_its_event(self) -> None:
        _director, at_ceiling = self.at_ceiling()
        earliest = self.database.now()

        self.assertIs(self.open_ruling(at_ceiling), True)

        required = self.current(at_ceiling)
        opened_at = required["updated_at"]
        self.assert_written_between(earliest, opened_at)
        self.assertEqual(len(required["rulings"]), 1)
        ruling_id = required["rulings"][0]["id"]
        self.assertEqual(
            required,
            {
                **at_ceiling,
                "state": "ruling_required",
                "version": at_ceiling["version"] + 1,
                "updated_at": opened_at,
                "responsibility": {
                    "kind": "plan_disposition_owner",
                    "subject": "project_plan_disposition_authority",
                    "next_action": "resolve_ruling",
                },
                "rulings": [
                    {
                        "id": ruling_id,
                        "sequence": 1,
                        "state": "open",
                        "decision": None,
                        "reason": None,
                        "resolved_by": None,
                        "opened_at": opened_at,
                        "resolved_at": None,
                    }
                ],
                "events": [
                    *at_ceiling["events"],
                    {
                        "sequence": at_ceiling["version"] + 1,
                        "kind": "work_planning.ruling_opened",
                        "from_state": "changes_requested",
                        "to_state": "ruling_required",
                        "metadata": {
                            "ruling_id": ruling_id,
                            "ruling_sequence": 1,
                            "requested_plan_sequence": 3,
                        },
                        "actor_user": None,
                        "actor_run_id": None,
                        "actor_attempt_id": None,
                        "created_at": opened_at,
                    },
                ],
            },
        )
        stored = self.stored()
        self.assertEqual(
            stored["rulings"],
            [
                (
                    ruling_id,
                    at_ceiling["id"],
                    1,
                    "open",
                    None,
                    None,
                    None,
                    opened_at,
                    None,
                )
            ],
        )
        self.assertEqual(stored["extensions"], [])

    def test_second_opening_is_refused_and_leaves_the_one_open_ruling(self) -> None:
        _director, at_ceiling = self.at_ceiling()
        self.open_ruling(at_ceiling)
        required = self.current(at_ceiling)

        with self.subTest(version="the version that opened the ruling"):
            self.assert_refused(
                ConcurrentUpdateError, VERSION_CHANGED, self.open_ruling, at_ceiling
            )
        with self.subTest(version="the current version"):
            self.assert_refused(
                ConflictError, NOT_AWAITING_CORRECTION, self.open_ruling, required
            )
        self.assertEqual(
            [ruling["state"] for ruling in self.current(at_ceiling)["rulings"]],
            ["open"],
        )

    def test_no_ruling_opens_for_the_sequence_an_extension_authorised(self) -> None:
        director, at_ceiling = self.at_ceiling()
        director.advance(at_ceiling["id"], expected_version=at_ceiling["version"])
        continued = self.resolve_ruling(self.current(at_ceiling), decision="continue")
        before = self.stored()

        self.assertIs(self.open_ruling(continued), False)

        self.assertEqual(self.stored(), before)

    def test_spent_extension_opens_a_second_ruling_for_the_next_sequence(self) -> None:
        spent = self.past_extension()

        self.assertIs(self.open_ruling(spent), True)

        required = self.current(spent)
        self.assertEqual(
            (required["state"], required["version"]),
            ("ruling_required", spent["version"] + 1),
        )
        self.assertEqual(
            [(ruling["sequence"], ruling["state"]) for ruling in required["rulings"]],
            [(1, "resolved"), (2, "open")],
        )
        self.assertEqual(
            required["events"][-1],
            {
                "sequence": spent["version"] + 1,
                "kind": "work_planning.ruling_opened",
                "from_state": "changes_requested",
                "to_state": "ruling_required",
                "metadata": {
                    "ruling_id": required["rulings"][1]["id"],
                    "ruling_sequence": 2,
                    "requested_plan_sequence": 4,
                },
                "actor_user": None,
                "actor_run_id": None,
                "actor_attempt_id": None,
                "created_at": required["updated_at"],
            },
        )

    def test_opening_is_refused_unless_changes_were_requested(self) -> None:
        for state in ALL_STATES:
            if state == "changes_requested":
                continue
            with self.subTest(state=state):
                self.setUp()
                selection = self.in_state(state)

                self.assert_refused(
                    ConflictError,
                    NOT_AWAITING_CORRECTION,
                    self.open_ruling,
                    selection,
                )

    def test_opening_is_refused_for_a_stale_selection_version(self) -> None:
        _director, at_ceiling = self.at_ceiling()

        for version in (at_ceiling["version"] - 1, at_ceiling["version"] + 1):
            with self.subTest(version=version):
                self.assert_refused(
                    ConcurrentUpdateError,
                    VERSION_CHANGED,
                    self.open_ruling,
                    at_ceiling,
                    version=version,
                )

    def test_opening_rechecks_pins_even_when_selection_version_is_current(self) -> None:
        _, selection = self.at_ceiling()
        self.change_project_context()

        self.assert_refused(
            ConflictError, "project context changed", self.open_ruling, selection
        )

    def test_ruling_races_and_storage_faults_do_not_fail_a_current_selection(
        self,
    ) -> None:
        director, selection = self.at_ceiling()
        for fault in (ConcurrentUpdateError("version changed"), StorageError("busy")):
            with (
                self.subTest(fault=type(fault).__name__),
                mock.patch.object(
                    self.database,
                    "open_work_planning_ruling_if_required",
                    side_effect=fault,
                ),
            ):
                self.assert_refused(
                    type(fault),
                    str(fault),
                    director.advance,
                    selection["id"],
                    expected_version=selection["version"],
                )
        self.assertTrue(
            director.advance(selection["id"], expected_version=selection["version"])
        )
        self.assertEqual(self.current(selection)["state"], "ruling_required")

    def test_superseded_selection_at_ceiling_cannot_reopen_owner_attention(
        self,
    ) -> None:
        director, old = self.at_ceiling()
        replacement = self.select(
            source_revision="b" * 40, idempotency_key="replacement"
        )
        self.assertEqual(self.current(old)["responsibility"]["next_action"], "none")

        for _ in range(2):
            self.assertTrue(
                director.advance(old["id"], expected_version=old["version"])
            )

        failed = self.current(old)
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["version"], old["version"] + 1)
        self.assertEqual(failed["events"][-1]["kind"], "work_planning.failed")
        self.assertIn("superseded", failed["events"][-1]["metadata"]["reason"])
        self.assertEqual(failed["rulings"], [])
        self.assertEqual(failed["runs"], old["runs"])
        self.assertEqual(self.current(replacement), replacement)
        room = ControlRoom(Database(self.database_path)).snapshot(history_limit=0)
        self.assertEqual(
            [s["id"] for s in room["planning_selections"]], [replacement["id"]]
        )
        self.assertFalse(room["attention"])

    def test_supervisor_records_one_refusal_for_changed_context_at_ceiling(
        self,
    ) -> None:
        _, old = self.at_ceiling()
        self.change_project_context()
        coordinator = RecordingCoordinator()
        supervisor = self.supervisor(coordinator=coordinator)

        supervisor.tick(wait=True)
        supervisor.tick(wait=True)

        failed = self.current(old)
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["rulings"], [])
        self.assertEqual(failed["runs"], old["runs"])
        self.assertEqual(coordinator.executed, [])
        self.assertEqual(failed["version"], old["version"] + 1)
        self.assertEqual(failed["events"][:-1], old["events"])
        event = failed["events"][-1]
        self.assertEqual(event["kind"], "work_planning.failed")
        self.assertEqual(
            event["metadata"],
            {
                "reason": "planner run could not be admitted: project context changed",
                "run_id": None,
            },
        )
        (action,) = self.planning_actions(old["id"])
        self.assertEqual((action["state"], action["attempt_count"]), ("succeeded", 1))
        room = ControlRoom(Database(self.database_path)).snapshot(history_limit=0)
        self.assertEqual(
            [row["kind"] for row in room["attention"]], ["planning.inspect_failure"]
        )

    def test_stale_version_is_refused_even_when_no_ruling_would_open(self) -> None:
        changes = self.in_state("changes_requested")

        self.assert_refused(
            ConcurrentUpdateError,
            VERSION_CHANGED,
            self.open_ruling,
            changes,
            version=changes["version"] - 1,
        )

    def test_opening_rejects_a_malformed_version_and_an_unknown_selection(
        self,
    ) -> None:
        _director, at_ceiling = self.at_ceiling()

        for version in MALFORMED_VERSIONS:
            with self.subTest(version=version):
                self.assert_refused(
                    ValidationError,
                    MALFORMED_VERSION,
                    self.open_ruling,
                    at_ceiling,
                    version=version,
                )
        with self.subTest(selection="unknown"):
            self.assert_refused(
                NotFoundError,
                MISSING_SELECTION,
                self.open_ruling,
                {"id": MISSING_SELECTION_ID, "version": 1},
            )

    def test_opening_rolls_back_when_any_of_its_writes_is_interrupted(self) -> None:
        _director, at_ceiling = self.at_ceiling()

        for fragment in (
            "INSERT INTO work_planning_rulings",
            "UPDATE work_planning_selections SET state = 'ruling_required'",
            "'work_planning.ruling_opened'",
        ):
            with self.subTest(after=fragment):
                self.assert_rolled_back_after(fragment, self.open_ruling, at_ceiling)
        self.assertIs(self.open_ruling(at_ceiling), True)


class RulingResolutionTests(PlanningWriterFixture):
    """An owner with disposition authority settles one open ruling, once."""

    def resolve(
        self,
        selection: dict[str, object],
        *,
        decision: object = "cancel",
        reason: object = RULING_REASON,
        version: object = None,
        resolved_by: object = None,
    ) -> dict[str, object]:
        return self.database.resolve_work_planning_ruling(
            selection["id"],
            decision=decision,
            reason=reason,
            expected_selection_version=(
                selection["version"] if version is None else version
            ),
            resolved_by=self.operator["id"] if resolved_by is None else resolved_by,
        )

    def test_each_decision_is_recorded_on_the_ruling_with_its_resolver_and_time(
        self,
    ) -> None:
        for decision, _target, _responsibility in RULING_OUTCOMES:
            with self.subTest(decision=decision):
                self.setUp()
                required = self.in_state("ruling_required")
                owner = self.second_owner()
                opened = required["rulings"][0]
                earliest = self.database.now()

                resolved = self.resolve(
                    required, decision=decision, resolved_by=owner["id"]
                )

                resolved_at = resolved["updated_at"]
                self.assert_written_between(earliest, resolved_at)
                self.assertEqual(
                    resolved["rulings"],
                    [
                        {
                            "id": opened["id"],
                            "sequence": 1,
                            "state": "resolved",
                            "decision": decision,
                            "reason": RULING_REASON,
                            "resolved_by": "other",
                            "opened_at": opened["opened_at"],
                            "resolved_at": resolved_at,
                        }
                    ],
                )
                self.assertEqual(
                    self.stored()["rulings"],
                    [
                        (
                            opened["id"],
                            required["id"],
                            1,
                            "resolved",
                            decision,
                            RULING_REASON,
                            owner["id"],
                            opened["opened_at"],
                            resolved_at,
                        )
                    ],
                )

    def test_each_decision_writes_one_event_attributed_to_the_resolving_user(
        self,
    ) -> None:
        for decision, target, _responsibility in RULING_OUTCOMES:
            with self.subTest(decision=decision):
                self.setUp()
                required = self.in_state("ruling_required")
                owner = self.second_owner()

                resolved = self.resolve(
                    required, decision=decision, resolved_by=owner["id"]
                )

                self.assertEqual(
                    resolved["events"],
                    [
                        *required["events"],
                        {
                            "sequence": required["version"] + 1,
                            "kind": "work_planning.ruling_resolved",
                            "from_state": "ruling_required",
                            "to_state": target,
                            "metadata": {
                                "ruling_id": required["rulings"][0]["id"],
                                "decision": decision,
                                "reason": RULING_REASON,
                                "authorized_plan_sequence": (
                                    3 if decision == "continue" else None
                                ),
                            },
                            "actor_user": "other",
                            "actor_run_id": None,
                            "actor_attempt_id": None,
                            "created_at": resolved["updated_at"],
                        },
                    ],
                )

    def test_each_decision_moves_the_selection_to_its_outcome_and_next_action(
        self,
    ) -> None:
        changed = (
            "state",
            "version",
            "updated_at",
            "responsibility",
            "rulings",
            "events",
        )
        for decision, target, responsibility in RULING_OUTCOMES:
            with self.subTest(decision=decision):
                self.setUp()
                required = self.in_state("ruling_required")

                resolved = self.resolve(required, decision=decision)

                self.assertEqual(
                    (resolved["state"], resolved["version"]),
                    (target, required["version"] + 1),
                )
                self.assertEqual(resolved["responsibility"], responsibility)
                self.assertEqual(
                    without(resolved, *changed), without(required, *changed)
                )

    def test_continue_records_one_extension_for_exactly_the_next_plan_sequence(
        self,
    ) -> None:
        required = self.in_state("ruling_required")
        owner = self.second_owner()

        resolved = self.resolve(required, decision="continue", resolved_by=owner["id"])

        self.assertEqual(
            self.stored()["extensions"],
            [
                (
                    required["id"],
                    required["rulings"][0]["id"],
                    3,
                    owner["id"],
                    RULING_REASON,
                    resolved["updated_at"],
                )
            ],
        )

    def test_replan_and_cancel_record_no_extension(self) -> None:
        for decision in ("replan", "cancel"):
            with self.subTest(decision=decision):
                self.setUp()
                required = self.in_state("ruling_required")

                self.resolve(required, decision=decision)

                self.assertEqual(self.stored()["extensions"], [])

    def test_resolution_is_refused_unless_a_ruling_is_required(self) -> None:
        for state in ALL_STATES:
            if state == "ruling_required":
                continue
            with self.subTest(state=state):
                self.setUp()
                selection = self.in_state(state)

                self.assert_refused(
                    ConflictError,
                    NOT_AWAITING_RULING,
                    self.resolve,
                    selection,
                    decision="continue",
                )

    def test_resolution_is_refused_for_a_stale_selection_version(self) -> None:
        required = self.in_state("ruling_required")

        for version in (required["version"] - 1, required["version"] + 1):
            with self.subTest(version=version):
                self.assert_refused(
                    ConcurrentUpdateError,
                    VERSION_CHANGED,
                    self.resolve,
                    required,
                    version=version,
                )

    def test_resolved_ruling_cannot_be_resolved_again(self) -> None:
        for decision, _target, _responsibility in RULING_OUTCOMES:
            with self.subTest(first_decision=decision):
                self.setUp()
                required = self.in_state("ruling_required")
                resolved = self.resolve(required, decision=decision)

                self.assert_refused(
                    ConcurrentUpdateError,
                    VERSION_CHANGED,
                    self.resolve,
                    required,
                    decision=decision,
                )
                self.assert_refused(
                    ConflictError,
                    NOT_AWAITING_RULING,
                    self.resolve,
                    resolved,
                    decision="cancel",
                )
                self.assertEqual(self.current(required), resolved)

    def test_continue_is_refused_once_the_one_extension_has_been_used(self) -> None:
        spent = self.past_extension()
        self.database.open_work_planning_ruling_if_required(
            spent["id"], expected_selection_version=spent["version"]
        )
        second_ruling = self.current(spent)
        self.assertEqual(second_ruling["state"], "ruling_required")

        self.assert_refused(
            ConflictError,
            "the explicit planning correction extension has already been used",
            self.resolve,
            second_ruling,
            decision="continue",
        )

    def test_continue_is_refused_once_a_pinned_input_has_changed(self) -> None:
        required = self.in_state("ruling_required")
        self.change_project_context()

        self.assert_refused(
            ConflictError,
            "project context changed",
            self.resolve,
            required,
            decision="continue",
        )

    def test_replan_and_cancel_still_settle_a_ruling_on_changed_pins(self) -> None:
        for decision, target in (
            ("replan", "replan_required"),
            ("cancel", "cancelled"),
        ):
            with self.subTest(decision=decision):
                self.setUp()
                required = self.in_state("ruling_required")
                self.change_project_context()

                resolved = self.resolve(required, decision=decision)

                self.assertEqual(
                    (resolved["state"], resolved["version"]),
                    (target, required["version"] + 1),
                )
                self.assertEqual(resolved["stale_reasons"], ["project_context"])

    def test_resolution_requires_disposition_authority(self) -> None:
        required = self.in_state("ruling_required")

        with self.subTest(authority="none on record"):
            self.assert_refused(
                ConflictError,
                LACKS_DISPOSITION_AUTHORITY,
                self.resolve,
                required,
                resolved_by=self.other["id"],
            )
        self.grant_authority("other", can_select=True, can_disposition=False)
        with self.subTest(authority="selection only"):
            self.assert_refused(
                ConflictError,
                LACKS_DISPOSITION_AUTHORITY,
                self.resolve,
                required,
                resolved_by=self.other["id"],
            )
        self.grant_authority(
            "other", can_select=True, can_disposition=True, expected_version=1
        )
        self.grant_authority(
            "other", can_select=True, can_disposition=False, expected_version=2
        )
        with self.subTest(authority="disposition granted, then revoked"):
            self.assert_refused(
                ConflictError,
                LACKS_DISPOSITION_AUTHORITY,
                self.resolve,
                required,
                resolved_by=self.other["id"],
            )

    def test_deactivated_user_cannot_resolve_with_authority_still_on_record(
        self,
    ) -> None:
        required = self.in_state("ruling_required")
        owner = self.second_owner()
        # The control plane has no operation that deactivates a user, so the
        # row is edited directly, as the other storage tests do.
        with closing(self.database.connect()) as connection:
            connection.execute(
                "UPDATE users SET active = 0 WHERE id = ?", (owner["id"],)
            )
            connection.commit()
        self.assertTrue(
            self.database.get_work_planning_authority("planning-execution", "other")[
                "can_disposition"
            ]
        )

        for decision, _target, _responsibility in RULING_OUTCOMES:
            with self.subTest(decision=decision):
                self.assert_refused(
                    ConflictError,
                    "work-planning ruling actor is inactive",
                    self.resolve,
                    required,
                    decision=decision,
                    resolved_by=owner["id"],
                )

    def test_resolver_who_is_not_a_user_is_refused(self) -> None:
        required = self.in_state("ruling_required")
        missing = "boxu_" + "0" * 32

        self.assert_refused(
            NotFoundError,
            f"user not found: {missing}",
            self.resolve,
            required,
            resolved_by=missing,
        )

    def test_planner_identity_cannot_resolve_its_own_ruling(self) -> None:
        required = self.in_state("ruling_required")
        self.grant_authority("planner-user")

        for decision, _target, _responsibility in RULING_OUTCOMES:
            with self.subTest(decision=decision):
                self.assert_refused(
                    ConflictError,
                    "planner identity cannot resolve its own planning ruling",
                    self.resolve,
                    required,
                    decision=decision,
                    resolved_by=self.planner_user["id"],
                )

    def test_resolution_rejects_a_decision_outside_the_three_rulings(self) -> None:
        required = self.in_state("ruling_required")

        for decision in ("approve", "", "Continue", "cancel ", None, 1, ["continue"]):
            with self.subTest(decision=decision):
                self.assert_refused(
                    ValidationError,
                    "work-planning ruling decision is invalid",
                    self.resolve,
                    required,
                    decision=decision,
                )

    def test_resolution_rejects_a_blank_or_oversized_reason(self) -> None:
        required = self.in_state("ruling_required")

        for label, reason, message in MALFORMED_REASONS:
            with self.subTest(reason=label):
                self.assert_refused(
                    ValidationError,
                    message,
                    self.resolve,
                    required,
                    decision="continue",
                    reason=reason,
                )

    def test_resolution_keeps_a_reason_of_exactly_the_byte_limit(self) -> None:
        required = self.in_state("ruling_required")
        reason = "r" * REASON_LIMIT_BYTES

        resolved = self.resolve(required, decision="continue", reason=reason)

        self.assertEqual(resolved["rulings"][0]["reason"], reason)
        self.assertEqual(resolved["events"][-1]["metadata"]["reason"], reason)
        self.assertEqual(self.stored()["extensions"][0][4], reason)

    def test_resolution_rejects_malformed_identifiers(self) -> None:
        required = self.in_state("ruling_required")

        for version in MALFORMED_VERSIONS:
            with self.subTest(version=version):
                self.assert_refused(
                    ValidationError,
                    MALFORMED_VERSION,
                    self.resolve,
                    required,
                    version=version,
                )
        with self.subTest(resolved_by="empty"):
            self.assert_refused(
                ValidationError,
                "resolved_by must not be empty",
                self.resolve,
                required,
                resolved_by="",
            )
        with self.subTest(selection="unknown"):
            self.assert_refused(
                NotFoundError,
                MISSING_SELECTION,
                self.resolve,
                {"id": MISSING_SELECTION_ID, "version": 1},
            )

    def test_resolution_rolls_back_when_any_of_its_writes_is_interrupted(
        self,
    ) -> None:
        shared_writes = (
            "UPDATE work_planning_rulings SET state = 'resolved'",
            "UPDATE work_planning_selections SET state = ?",
            "'work_planning.ruling_resolved'",
        )
        for decision, target, _responsibility in RULING_OUTCOMES:
            writes = shared_writes
            if decision == "continue":
                writes = (
                    "INSERT INTO work_planning_correction_extensions",
                    *shared_writes,
                )
            with self.subTest(decision=decision):
                self.setUp()
                required = self.in_state("ruling_required")
                for fragment in writes:
                    with self.subTest(decision=decision, after=fragment):
                        self.assert_rolled_back_after(
                            fragment, self.resolve, required, decision=decision
                        )
                self.assertEqual(
                    self.resolve(required, decision=decision)["state"], target
                )


class SelectionFailureTests(PlanningWriterFixture):
    """Only an in-flight selection fails, attributed to its own run or to none."""

    def fail(
        self,
        selection: dict[str, object],
        *,
        reason: object = FAILURE_REASON,
        run_id: object = None,
        version: object = None,
    ) -> dict[str, object]:
        return self.database.fail_work_planning_selection(
            selection["id"],
            expected_selection_version=(
                selection["version"] if version is None else version
            ),
            reason=reason,
            run_id=run_id,
        )

    def assert_failure_recorded(
        self,
        before: dict[str, object],
        failed: dict[str, object],
        *,
        run_id: str | None,
        earliest: str,
    ) -> None:
        failed_at = failed["updated_at"]
        self.assert_written_between(earliest, failed_at)
        self.assertEqual(
            failed,
            {
                **before,
                "state": "failed",
                "version": before["version"] + 1,
                "updated_at": failed_at,
                "responsibility": {
                    "kind": "selector",
                    "subject": "operator",
                    "next_action": "inspect_failure",
                },
                "events": [
                    *before["events"],
                    {
                        "sequence": before["version"] + 1,
                        "kind": "work_planning.failed",
                        "from_state": before["state"],
                        "to_state": "failed",
                        "metadata": {"reason": FAILURE_REASON, "run_id": run_id},
                        "actor_user": None,
                        "actor_run_id": run_id,
                        "actor_attempt_id": None,
                        "created_at": failed_at,
                    },
                ],
            },
        )

    def test_failure_names_the_bound_run_from_every_in_flight_state(self) -> None:
        for state in IN_FLIGHT_STATES:
            with self.subTest(state=state):
                self.setUp()
                selection = self.in_state(state)
                run_id = selection["runs"][0]["run_id"]
                earliest = self.database.now()

                failed = self.fail(selection, run_id=run_id)

                self.assert_failure_recorded(
                    selection, failed, run_id=run_id, earliest=earliest
                )

    def test_failure_without_a_run_names_no_actor_from_every_in_flight_state(
        self,
    ) -> None:
        for state in IN_FLIGHT_STATES:
            with self.subTest(state=state):
                self.setUp()
                selection = self.in_state(state)
                earliest = self.database.now()

                failed = self.fail(selection)

                self.assert_failure_recorded(
                    selection, failed, run_id=None, earliest=earliest
                )

    def test_failure_is_refused_once_the_selection_is_no_longer_in_flight(
        self,
    ) -> None:
        for state in SETTLED_STATES:
            with self.subTest(state=state):
                self.setUp()
                selection = self.in_state(state)

                for run_id in (None, selection["runs"][0]["run_id"]):
                    with self.subTest(state=state, with_run=run_id is not None):
                        self.assert_refused(
                            ConflictError,
                            CANNOT_FAIL,
                            self.fail,
                            selection,
                            run_id=run_id,
                        )

    def test_failure_is_refused_for_a_stale_selection_version(self) -> None:
        ready = self.in_state("ready")

        for version in (ready["version"] - 1, ready["version"] + 1):
            for run_id in (None, ready["runs"][0]["run_id"]):
                with self.subTest(version=version, with_run=run_id is not None):
                    self.assert_refused(
                        ConcurrentUpdateError,
                        VERSION_CHANGED,
                        self.fail,
                        ready,
                        version=version,
                        run_id=run_id,
                    )

    def test_failure_is_refused_for_a_run_bound_to_another_selection(self) -> None:
        first = self.in_state("selected")
        second = self.select_other_work_item("PLAN-EXEC-2")

        self.assert_refused(
            ConflictError,
            FAILURE_RUN_NOT_BOUND,
            self.fail,
            second,
            run_id=first["runs"][0]["run_id"],
        )

    def test_failure_is_refused_for_a_run_that_is_not_bound_at_all(self) -> None:
        selected = self.in_state("selected")
        ordinary_run = self.database.create_run(
            project_key="planning-execution",
            profile_name="Planner",
            work_item_id=self.work_item["id"],
            requested_by=self.operator["id"],
            source_revision=self.SOURCE_REVISION,
        )

        for label, run_id in (
            ("an ordinary planner-profile run", ordinary_run["id"]),
            ("no stored run", "run_" + "0" * 32),
        ):
            with self.subTest(run=label):
                self.assert_refused(
                    ConflictError,
                    FAILURE_RUN_NOT_BOUND,
                    self.fail,
                    selected,
                    run_id=run_id,
                )

    def test_failure_rejects_a_blank_or_oversized_reason(self) -> None:
        selected = self.in_state("selected")

        for label, reason, message in MALFORMED_REASONS:
            with self.subTest(reason=label):
                self.assert_refused(
                    ValidationError, message, self.fail, selected, reason=reason
                )

    def test_failure_keeps_a_reason_of_exactly_the_byte_limit(self) -> None:
        selected = self.in_state("selected")
        reason = "r" * REASON_LIMIT_BYTES

        failed = self.fail(selected, reason=reason)

        self.assertEqual(
            failed["events"][-1]["metadata"], {"reason": reason, "run_id": None}
        )

    def test_failure_rejects_malformed_identifiers(self) -> None:
        selected = self.in_state("selected")

        for version in MALFORMED_VERSIONS:
            with self.subTest(version=version):
                self.assert_refused(
                    ValidationError,
                    MALFORMED_VERSION,
                    self.fail,
                    selected,
                    version=version,
                )
        for label, run_id, message in (
            ("empty", "", "run_id must not be empty"),
            ("not text", 7, "run_id must be text"),
            ("too long", "r" * 65, "run_id exceeds 64 UTF-8 bytes"),
        ):
            with self.subTest(run_id=label):
                self.assert_refused(
                    ValidationError, message, self.fail, selected, run_id=run_id
                )
        with self.subTest(selection="unknown"):
            self.assert_refused(
                NotFoundError,
                MISSING_SELECTION,
                self.fail,
                {"id": MISSING_SELECTION_ID, "version": 1},
            )

    def test_failure_rolls_back_when_either_of_its_writes_is_interrupted(
        self,
    ) -> None:
        ready = self.in_state("ready")
        run_id = ready["runs"][0]["run_id"]

        for fragment in (
            "UPDATE work_planning_selections SET state = 'failed'",
            "'work_planning.failed'",
        ):
            for attributed_to in (None, run_id):
                with self.subTest(after=fragment, with_run=attributed_to is not None):
                    self.assert_rolled_back_after(
                        fragment, self.fail, ready, run_id=attributed_to
                    )
        self.assertEqual(self.fail(ready, run_id=run_id)["state"], "failed")


if __name__ == "__main__":
    unittest.main()
