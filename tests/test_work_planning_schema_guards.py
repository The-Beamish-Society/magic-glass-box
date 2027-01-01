from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from magic_glass_box.db import ConflictError, Database
from magic_glass_box.domain import WorkItemEnvelope
from magic_glass_box.planning_director import PlanningDirector
from magic_glass_box.results import WorkspaceResultStore
from magic_glass_box.service import ControlPlane
from tests.planning_execution_helpers import (
    LEGACY_SOURCE_REVISION,
    PlanningExecutionFixture,
    build_schema_57_planning_database,
)

GUARDED_TABLES = (
    "work_planning_authority_versions",
    "work_planning_selections",
    "work_readiness_assessments",
    "work_plans",
    "work_plan_dispositions",
    "work_planning_events",
    "work_planning_run_bindings",
    "work_planning_rulings",
    "work_planning_correction_extensions",
    "supervisor_actions",
)
REBUILT_TABLES = (
    "work_planning_selections",
    "work_planning_events",
    "supervisor_actions",
)
SCHEMA_58_GUARDS = (
    "work_planning_run_binding_immutable_update",
    "work_planning_run_binding_immutable_delete",
    "work_planning_ruling_identity_immutable",
    "work_planning_ruling_resolved_immutable",
    "work_planning_ruling_no_delete",
    "work_planning_one_open_ruling",
    "work_planning_extension_immutable_update",
    "work_planning_extension_immutable_delete",
    "work_readiness_run_idempotency",
    "work_plan_run_idempotency",
)
INSERT_BINDING = (
    "INSERT INTO work_planning_run_bindings "
    "(run_id, selection_id, plan_sequence, selection_version, "
    "feedback_plan_id, feedback_disposition_id, created_at) "
    "VALUES (?, ?, ?, 1, ?, ?, '2026-12-12T00:00:00+00:00')"
)
COPY_ACTION = (
    "INSERT INTO supervisor_actions "
    "(id, kind, subject_id, subject_version, run_id, workflow_execution_id, "
    "discovery_execution_id, advisory_execution_id, planning_selection_id, "
    "state, version, attempt_count, max_attempts, retry_backoff_json, "
    "available_at, owner_id, lease_expires_at, last_error_code, created_at, "
    "updated_at, finished_at) "
    "SELECT ?, kind, subject_id, subject_version + 100, run_id, "
    "workflow_execution_id, discovery_execution_id, advisory_execution_id, ?, "
    "state, version, attempt_count, max_attempts, retry_backoff_json, "
    "available_at, owner_id, lease_expires_at, last_error_code, created_at, "
    "updated_at, finished_at FROM supervisor_actions WHERE id = ?"
)
COPY_ACTION_AS_UNNAMED_ADVANCE = (
    "INSERT INTO supervisor_actions "
    "(id, kind, subject_id, subject_version, run_id, workflow_execution_id, "
    "discovery_execution_id, advisory_execution_id, planning_selection_id, "
    "state, version, attempt_count, max_attempts, retry_backoff_json, "
    "available_at, owner_id, lease_expires_at, last_error_code, created_at, "
    "updated_at, finished_at) "
    "SELECT ?, ?, subject_id, subject_version, NULL, NULL, NULL, NULL, NULL, "
    "state, version, attempt_count, max_attempts, retry_backoff_json, "
    "available_at, owner_id, lease_expires_at, last_error_code, created_at, "
    "updated_at, finished_at FROM supervisor_actions WHERE id = ?"
)
COPY_ACTION_NAMING = (
    "INSERT INTO supervisor_actions "
    "(id, kind, subject_id, subject_version, run_id, workflow_execution_id, "
    "discovery_execution_id, advisory_execution_id, planning_selection_id, "
    "state, version, attempt_count, max_attempts, retry_backoff_json, "
    "available_at, owner_id, lease_expires_at, last_error_code, created_at, "
    "updated_at, finished_at) "
    "SELECT ?, ?, ?, subject_version + 100, ?, ?, ?, ?, ?, "
    "state, version, attempt_count, max_attempts, retry_backoff_json, "
    "available_at, owner_id, lease_expires_at, last_error_code, created_at, "
    "updated_at, finished_at FROM supervisor_actions WHERE id = ?"
)
INSERT_RULING = (
    "INSERT INTO work_planning_rulings "
    "(id, selection_id, sequence, state, decision, reason, resolved_by, "
    "opened_at, resolved_at) "
    "VALUES ('wpr_guard', ?, ?, ?, ?, ?, ?, '2026-12-12T00:00:00+00:00', ?)"
)
INSERT_EXTENSION = (
    "INSERT INTO work_planning_correction_extensions "
    "(selection_id, ruling_id, authorized_plan_sequence, authorized_by, reason, "
    "created_at) "
    "VALUES (?, ?, ?, ?, 'One more correction.', '2026-12-12T00:00:00+00:00')"
)
RESOLVED_AT = "2026-12-12T00:00:01+00:00"
COPY_PLAN = (
    "INSERT INTO work_plans "
    "(id, selection_id, sequence, selection_version, readiness_assessment_id, "
    "schema_version, plan_json, content_sha256, author_run_id, "
    "author_attempt_id, created_at, idempotency_key) "
    "SELECT ?, selection_id, sequence + 1, selection_version, "
    "readiness_assessment_id, schema_version, plan_json, content_sha256, "
    "author_run_id, author_attempt_id, created_at, ? FROM work_plans WHERE id = ?"
)
COPY_READINESS = (
    "INSERT INTO work_readiness_assessments "
    "(id, selection_id, selection_version, schema_version, assessment_json, "
    "content_sha256, verdict, author_run_id, author_attempt_id, created_at, "
    "idempotency_key) "
    "SELECT ?, ?, selection_version, schema_version, assessment_json, "
    "content_sha256, verdict, author_run_id, author_attempt_id, created_at, ? "
    "FROM work_readiness_assessments WHERE id = ?"
)
SELECTION_IDENTITY_UPDATES = (
    "UPDATE work_planning_selections SET project_id = project_id || '-moved' "
    "WHERE id = ?",
    "UPDATE work_planning_selections SET work_item_id = work_item_id || '-moved' "
    "WHERE id = ?",
    "UPDATE work_planning_selections "
    "SET work_item_version_id = work_item_version_id || '-moved' WHERE id = ?",
    "UPDATE work_planning_selections "
    "SET work_thread_id = work_thread_id || '-moved' WHERE id = ?",
    "UPDATE work_planning_selections "
    "SET thread_generation = thread_generation + 1 WHERE id = ?",
    "UPDATE work_planning_selections SET thread_version = thread_version + 1 "
    "WHERE id = ?",
    "UPDATE work_planning_selections "
    "SET context_version_id = context_version_id || '-moved' WHERE id = ?",
    "UPDATE work_planning_selections "
    "SET planner_profile_version_id = planner_profile_version_id || '-moved' "
    "WHERE id = ?",
    "UPDATE work_planning_selections "
    "SET configuration_version_id = configuration_version_id || '-moved' "
    "WHERE id = ?",
    "UPDATE work_planning_selections "
    "SET source_revision = source_revision || '-moved' WHERE id = ?",
    "UPDATE work_planning_selections SET environment_json = '{}' WHERE id = ?",
    "UPDATE work_planning_selections "
    "SET environment_sha256 = environment_sha256 || '-moved' WHERE id = ?",
    "UPDATE work_planning_selections SET request_json = '{}' WHERE id = ?",
    "UPDATE work_planning_selections "
    "SET content_sha256 = content_sha256 || '-moved' WHERE id = ?",
    "UPDATE work_planning_selections SET selected_by = selected_by || '-moved' "
    "WHERE id = ?",
    "UPDATE work_planning_selections "
    "SET idempotency_key = idempotency_key || '-moved' WHERE id = ?",
    "UPDATE work_planning_selections SET created_at = created_at || '-moved' "
    "WHERE id = ?",
)
ACTION_IDENTITY_UPDATES = (
    "UPDATE supervisor_actions SET id = id || '-moved' WHERE id = ?",
    "UPDATE supervisor_actions SET kind = 'run.reconcile' WHERE id = ?",
    "UPDATE supervisor_actions SET subject_id = subject_id || '-moved' WHERE id = ?",
    "UPDATE supervisor_actions SET subject_version = subject_version + 1 WHERE id = ?",
    "UPDATE supervisor_actions SET run_id = 'run_moved' WHERE id = ?",
    "UPDATE supervisor_actions SET workflow_execution_id = 'wfx_moved' WHERE id = ?",
    "UPDATE supervisor_actions SET discovery_execution_id = 'dsx_moved' WHERE id = ?",
    "UPDATE supervisor_actions SET advisory_execution_id = 'avx_moved' WHERE id = ?",
    "UPDATE supervisor_actions SET planning_selection_id = 'wps_moved' WHERE id = ?",
    "UPDATE supervisor_actions SET max_attempts = max_attempts % 9 + 1 WHERE id = ?",
    "UPDATE supervisor_actions SET retry_backoff_json = '[1]' WHERE id = ?",
    "UPDATE supervisor_actions SET created_at = created_at || '-moved' WHERE id = ?",
)


class SchemaGuardCases:
    """Schema-58 storage guards, asserted on whichever database the class builds.

    Each test builds real rows through the API and then attempts the forbidden
    change with direct SQL, because the guards exist for exactly the writes the
    API never makes.
    """

    def attempt(
        self,
        statement: str,
        parameters: tuple[object, ...],
        *,
        foreign_keys: bool = True,
    ) -> int:
        """Run one statement in a transaction that is always rolled back."""

        with closing(self.database.connect()) as connection:
            if not foreign_keys:
                connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("BEGIN IMMEDIATE")
            try:
                return connection.execute(statement, parameters).rowcount
            finally:
                connection.rollback()

    def refused(
        self,
        statement: str,
        parameters: tuple[object, ...],
        *,
        message: str,
        foreign_keys: bool = True,
    ) -> None:
        with self.assertRaises(sqlite3.IntegrityError) as refusal:
            self.attempt(statement, parameters, foreign_keys=foreign_keys)
        self.assertEqual(str(refusal.exception), message)

    def refused_by_check(
        self,
        statement: str,
        parameters: tuple[object, ...],
        *,
        foreign_keys: bool = True,
    ) -> None:
        with self.assertRaises(sqlite3.IntegrityError) as refusal:
            self.attempt(statement, parameters, foreign_keys=foreign_keys)
        self.assertRegex(str(refusal.exception), r"\ACHECK constraint failed")

    def accepted(
        self,
        statement: str,
        parameters: tuple[object, ...],
        *,
        foreign_keys: bool = True,
    ) -> None:
        """Show that nothing else refuses the statement: it would write one row."""

        self.assertEqual(
            self.attempt(statement, parameters, foreign_keys=foreign_keys), 1
        )

    def stored_value(self, query: str, parameters: tuple[object, ...]) -> object:
        with closing(self.database.connect()) as connection:
            return connection.execute(query, parameters).fetchone()[0]

    def other_selection(self, selection: dict[str, object]) -> dict[str, object]:
        item = self.database.import_work_item(
            project_key=selection["project_key"],
            envelope=WorkItemEnvelope.from_mapping(
                {
                    "schema_version": 1,
                    "source": "manual",
                    "external_id": "SCHEMA-GUARD-2",
                    "source_updated_at": "2026-12-11T12:00:00Z",
                    "title": "A second guarded planning item",
                    "brief": "Hold a second selection beside the first.",
                    "acceptance_criteria": ["The selections stay separate."],
                }
            ),
            imported_by=self.operator["id"],
        )
        return self.database.select_work_item_for_planning(
            project_key=selection["project_key"],
            work_item_id=item["id"],
            planner_profile_name=selection["planner_profile_name"],
            configuration_name=selection["configuration_name"],
            source_revision=selection["source_revision"],
            expected_context_version_id=selection["context_version_id"],
            expected_work_item_version_id=item["work_item_version_id"],
            expected_thread_generation=1,
            expected_thread_version=1,
            expected_configuration_version=selection["configuration_version"],
            selected_by=self.operator["id"],
            idempotency_key="select-schema-guard-2",
        )

    def unbound_run(self, selection: dict[str, object]) -> str:
        """Create a real run that no planning selection has bound."""

        return self.database.create_run(
            project_key=selection["project_key"],
            profile_name=selection["planner_profile_name"],
            work_item_id=selection["work_item_id"],
            requested_by=self.operator["id"],
            source_revision=selection["source_revision"],
        )["id"]

    def changes_requested(self) -> dict[str, object]:
        _director, planned = self.drive_to_planned()
        return self.request_plan_changes(planned, round_number=1)

    def ruling_required(self) -> dict[str, object]:
        _director, _selected, ruling_required = self.drive_to_first_ruling()
        return ruling_required

    def discovered_actions(
        self,
    ) -> tuple[dict[str, object], dict[str, dict[str, object]]]:
        """Bind a planner run and let discovery enqueue its two actions.

        Returns the selection and, by kind, the `planning.advance` action for
        the selection and the `run.execute` action for its bound run.
        """

        selected = self.select()
        PlanningDirector(ControlPlane(self.database)).advance(
            selected["id"], expected_version=selected["version"]
        )
        self.database.enqueue_supervisor_actions(max_candidates=160)
        bound = self.current(selected)
        actions = {
            action["kind"]: action
            for action in self.database.list_supervisor_actions()
            if action["subject_id"] in {bound["id"], bound["runs"][0]["run_id"]}
        }
        self.assertEqual(set(actions), {"planning.advance", "run.execute"})
        self.assertEqual(
            actions["planning.advance"]["planning_selection_id"], bound["id"]
        )
        self.assertIsNone(actions["run.execute"]["planning_selection_id"])
        return bound, actions

    def test_run_bindings_cannot_be_updated(self) -> None:
        ruling_required = self.ruling_required()
        correction = ruling_required["runs"][1]
        self.assertEqual(correction["plan_sequence"], 2)
        for statement, value in (
            (
                "UPDATE work_planning_run_bindings SET run_id = ? WHERE run_id = ?",
                self.unbound_run(ruling_required),
            ),
            (
                "UPDATE work_planning_run_bindings SET selection_id = ? "
                "WHERE run_id = ?",
                self.other_selection(ruling_required)["id"],
            ),
            (
                "UPDATE work_planning_run_bindings SET plan_sequence = ? "
                "WHERE run_id = ?",
                3,
            ),
            (
                "UPDATE work_planning_run_bindings SET selection_version = ? "
                "WHERE run_id = ?",
                correction["selection_version"] + 1,
            ),
            (
                "UPDATE work_planning_run_bindings SET feedback_plan_id = ? "
                "WHERE run_id = ?",
                ruling_required["current_plan"]["id"],
            ),
            (
                "UPDATE work_planning_run_bindings SET feedback_disposition_id = ? "
                "WHERE run_id = ?",
                ruling_required["current_disposition"]["id"],
            ),
            (
                "UPDATE work_planning_run_bindings SET created_at = ? WHERE run_id = ?",
                "2000-01-01T00:00:00+00:00",
            ),
        ):
            with self.subTest(statement=statement):
                self.refused(
                    statement,
                    (value, correction["run_id"]),
                    message="work-planning run bindings are immutable",
                )

    def test_run_bindings_cannot_be_deleted(self) -> None:
        ruling_required = self.ruling_required()
        for run in ruling_required["runs"]:
            with self.subTest(plan_sequence=run["plan_sequence"]):
                self.refused(
                    "DELETE FROM work_planning_run_bindings WHERE run_id = ?",
                    (run["run_id"],),
                    message="work-planning run bindings cannot be deleted",
                )

    def test_plan_sequence_binds_at_most_one_run(self) -> None:
        selected = self.select()
        self.start_planner_attempt(selected)

        self.refused(
            INSERT_BINDING,
            (self.unbound_run(selected), selected["id"], 1, None, None),
            message=(
                "UNIQUE constraint failed: "
                "work_planning_run_bindings.selection_id, "
                "work_planning_run_bindings.plan_sequence"
            ),
        )

    def test_second_run_for_a_bound_plan_sequence_is_refused(self) -> None:
        selected = self.select()
        self.start_planner_attempt(selected)
        bound = self.current(selected)

        with self.assertRaises(ConflictError) as refusal:
            self.database.create_run(
                project_key=bound["project_key"],
                profile_name=bound["planner_profile_name"],
                work_item_id=bound["work_item_id"],
                requested_by=self.operator["id"],
                source_revision=bound["source_revision"],
                planning_selection_id=bound["id"],
                planning_selection_version=bound["version"],
                planning_plan_sequence=1,
            )

        self.assertEqual(str(refusal.exception), "run could not be created")
        self.assertEqual(self.current(selected), bound)

    def test_binding_feedback_must_match_its_plan_sequence(self) -> None:
        changes = self.changes_requested()
        plan = changes["current_plan"]["id"]
        disposition = changes["current_disposition"]["id"]
        unbound = self.other_selection(changes)["id"]
        run = self.unbound_run(changes)
        for plan_sequence, feedback_plan, feedback_disposition in (
            (1, plan, disposition),
            (1, plan, None),
            (1, None, disposition),
            (2, None, None),
            (2, plan, None),
            (2, None, disposition),
        ):
            with self.subTest(
                plan_sequence=plan_sequence,
                feedback_plan=feedback_plan is not None,
                feedback_disposition=feedback_disposition is not None,
            ):
                self.refused_by_check(
                    INSERT_BINDING,
                    (run, unbound, plan_sequence, feedback_plan, feedback_disposition),
                )
        for plan_sequence, feedback_plan, feedback_disposition in (
            (1, None, None),
            (2, plan, disposition),
        ):
            with self.subTest(accepted_plan_sequence=plan_sequence):
                self.accepted(
                    INSERT_BINDING,
                    (run, unbound, plan_sequence, feedback_plan, feedback_disposition),
                )

    def test_open_ruling_identity_cannot_change(self) -> None:
        ruling_required = self.ruling_required()
        ruling = ruling_required["rulings"][0]
        self.assertEqual(ruling["state"], "open")
        other = self.other_selection(ruling_required)["id"]
        for statement, parameters in (
            (
                "UPDATE work_planning_rulings SET id = id || '-moved' WHERE id = ?",
                (ruling["id"],),
            ),
            (
                "UPDATE work_planning_rulings SET selection_id = ? WHERE id = ?",
                (other, ruling["id"]),
            ),
            (
                "UPDATE work_planning_rulings SET sequence = sequence + 1 WHERE id = ?",
                (ruling["id"],),
            ),
            (
                "UPDATE work_planning_rulings "
                "SET opened_at = '2000-01-01T00:00:00+00:00' WHERE id = ?",
                (ruling["id"],),
            ),
        ):
            with self.subTest(statement=statement):
                self.refused(
                    statement,
                    parameters,
                    message="work-planning ruling identity is immutable",
                )

    def test_rulings_cannot_be_deleted(self) -> None:
        ruling_required = self.ruling_required()
        ruling_id = ruling_required["rulings"][0]["id"]

        with self.subTest(ruling="open"):
            self.refused(
                "DELETE FROM work_planning_rulings WHERE id = ?",
                (ruling_id,),
                message="work-planning rulings cannot be deleted",
            )

        self.resolve_ruling(ruling_required, decision="replan")
        with self.subTest(ruling="resolved"):
            self.refused(
                "DELETE FROM work_planning_rulings WHERE id = ?",
                (ruling_id,),
                message="work-planning rulings cannot be deleted",
            )

    def test_resolved_ruling_cannot_be_reworded_or_reopened(self) -> None:
        cancelled = self.resolve_ruling(self.ruling_required(), decision="cancel")
        ruling = cancelled["rulings"][0]
        self.assertEqual((ruling["state"], ruling["decision"]), ("resolved", "cancel"))
        for statement in (
            "UPDATE work_planning_rulings SET reason = 'Another reason.' WHERE id = ?",
            "UPDATE work_planning_rulings SET decision = 'continue' WHERE id = ?",
            "UPDATE work_planning_rulings SET state = 'open', decision = NULL, "
            "reason = NULL, resolved_by = NULL, resolved_at = NULL WHERE id = ?",
        ):
            with self.subTest(statement=statement):
                self.refused(
                    statement,
                    (ruling["id"],),
                    message="resolved work-planning rulings are immutable",
                )

    def test_selection_has_at_most_one_open_ruling(self) -> None:
        ruling_required = self.ruling_required()
        self.assertEqual(
            [ruling["state"] for ruling in ruling_required["rulings"]], ["open"]
        )

        self.refused(
            "INSERT INTO work_planning_rulings "
            "(id, selection_id, sequence, state, opened_at) "
            "VALUES ('wpr_second_open', ?, 2, 'open', '2026-12-12T00:00:00+00:00')",
            (ruling_required["id"],),
            message="UNIQUE constraint failed: work_planning_rulings.selection_id",
        )
        # A resolved ruling beside the open one is not what the index forbids.
        self.accepted(
            "INSERT INTO work_planning_rulings "
            "(id, selection_id, sequence, state, decision, reason, resolved_by, "
            "opened_at, resolved_at) VALUES ('wpr_resolved', ?, 2, 'resolved', "
            "'replan', 'An earlier ruling.', ?, '2026-12-12T00:00:00+00:00', "
            "'2026-12-12T00:00:01+00:00')",
            (ruling_required["id"], self.operator["id"]),
        )

    def test_open_ruling_carries_no_part_of_a_resolution(self) -> None:
        selection = self.select()["id"]
        operator = self.operator["id"]
        for field, resolution in (
            ("decision", ("continue", None, None, None)),
            ("reason", (None, "A reason.", None, None)),
            ("resolved_by", (None, None, operator, None)),
            ("resolved_at", (None, None, None, RESOLVED_AT)),
        ):
            with self.subTest(carries=field):
                decision, reason, resolved_by, resolved_at = resolution
                self.refused_by_check(
                    INSERT_RULING,
                    (selection, 1, "open", decision, reason, resolved_by, resolved_at),
                )
        self.accepted(INSERT_RULING, (selection, 1, "open", None, None, None, None))

    def test_resolved_ruling_carries_its_whole_resolution(self) -> None:
        selection = self.select()["id"]
        whole = ("continue", "A reason.", self.operator["id"], RESOLVED_AT)
        for position, field in enumerate(
            ("decision", "reason", "resolved_by", "resolved_at")
        ):
            with self.subTest(omits=field):
                partial = (*whole[:position], None, *whole[position + 1 :])
                self.refused_by_check(
                    INSERT_RULING, (selection, 1, "resolved", *partial)
                )
        self.accepted(INSERT_RULING, (selection, 1, "resolved", *whole))

    def test_ruling_decision_is_one_of_the_three_outcomes(self) -> None:
        selection = self.select()["id"]
        resolution = ("A reason.", self.operator["id"], RESOLVED_AT)

        for decision in ("approve", "Continue", ""):
            with self.subTest(refused=decision):
                self.refused_by_check(
                    INSERT_RULING, (selection, 1, "resolved", decision, *resolution)
                )
        for decision in ("continue", "replan", "cancel"):
            with self.subTest(accepted=decision):
                self.accepted(
                    INSERT_RULING, (selection, 1, "resolved", decision, *resolution)
                )

    def test_ruling_state_and_sequence_are_bounded(self) -> None:
        selection = self.select()["id"]
        resolution = ("continue", "A reason.", self.operator["id"], RESOLVED_AT)

        self.refused_by_check(INSERT_RULING, (selection, 0, "resolved", *resolution))
        self.refused_by_check(INSERT_RULING, (selection, 1, "closed", *resolution))
        self.accepted(INSERT_RULING, (selection, 1, "resolved", *resolution))

    def test_selection_numbers_each_ruling_once(self) -> None:
        ruling_required = self.ruling_required()
        [ruling] = ruling_required["rulings"]
        resolution = ("replan", "A reason.", self.operator["id"], RESOLVED_AT)

        self.refused(
            INSERT_RULING,
            (ruling_required["id"], ruling["sequence"], "resolved", *resolution),
            message=(
                "UNIQUE constraint failed: work_planning_rulings.selection_id, "
                "work_planning_rulings.sequence"
            ),
        )
        self.accepted(
            INSERT_RULING,
            (ruling_required["id"], ruling["sequence"] + 1, "resolved", *resolution),
        )

    def test_correction_extension_authorizes_a_later_plan_sequence(self) -> None:
        ruling_required = self.ruling_required()
        [ruling] = ruling_required["rulings"]
        operator = self.operator["id"]

        # The first plan needs no extension, so one can only name a later plan.
        for plan_sequence in (0, 1):
            with self.subTest(refused=plan_sequence):
                self.refused_by_check(
                    INSERT_EXTENSION,
                    (ruling_required["id"], ruling["id"], plan_sequence, operator),
                )
        self.accepted(
            INSERT_EXTENSION, (ruling_required["id"], ruling["id"], 2, operator)
        )

    def test_ruling_authorizes_at_most_one_correction_extension(self) -> None:
        continued = self.resolve_ruling(self.ruling_required(), decision="continue")
        ruling = continued["rulings"][0]["id"]
        other = self.other_selection(continued)["id"]
        operator = self.operator["id"]

        self.refused(
            INSERT_EXTENSION,
            (other, ruling, 3, operator),
            message=(
                "UNIQUE constraint failed: "
                "work_planning_correction_extensions.ruling_id"
            ),
        )
        # Only the ruling is at fault: the same row naming another is written.
        self.accepted(
            INSERT_EXTENSION, (other, "wpr_another", 3, operator), foreign_keys=False
        )

    def test_correction_extensions_cannot_be_updated(self) -> None:
        continued = self.resolve_ruling(self.ruling_required(), decision="continue")
        other = self.other_selection(continued)["id"]
        for statement, parameters in (
            (
                "UPDATE work_planning_correction_extensions SET selection_id = ? "
                "WHERE selection_id = ?",
                (other, continued["id"]),
            ),
            (
                "UPDATE work_planning_correction_extensions "
                "SET ruling_id = ruling_id || '-moved' WHERE selection_id = ?",
                (continued["id"],),
            ),
            (
                "UPDATE work_planning_correction_extensions "
                "SET authorized_plan_sequence = authorized_plan_sequence + 1 "
                "WHERE selection_id = ?",
                (continued["id"],),
            ),
            (
                "UPDATE work_planning_correction_extensions "
                "SET authorized_by = authorized_by || '-moved' "
                "WHERE selection_id = ?",
                (continued["id"],),
            ),
            (
                "UPDATE work_planning_correction_extensions "
                "SET reason = 'Another reason.' WHERE selection_id = ?",
                (continued["id"],),
            ),
            (
                "UPDATE work_planning_correction_extensions "
                "SET created_at = '2000-01-01T00:00:00+00:00' "
                "WHERE selection_id = ?",
                (continued["id"],),
            ),
        ):
            with self.subTest(statement=statement):
                self.refused(
                    statement,
                    parameters,
                    message="work-planning correction extensions are immutable",
                )

    def test_correction_extensions_cannot_be_deleted(self) -> None:
        continued = self.resolve_ruling(self.ruling_required(), decision="continue")

        self.refused(
            "DELETE FROM work_planning_correction_extensions WHERE selection_id = ?",
            (continued["id"],),
            message="work-planning correction extensions cannot be deleted",
        )

    def test_planning_action_cannot_name_another_selection(self) -> None:
        bound, actions = self.discovered_actions()
        planning = actions["planning.advance"]["id"]
        other = self.other_selection(bound)["id"]

        self.refused_by_check(COPY_ACTION, ("act_misnamed", other, planning))
        self.accepted(COPY_ACTION, ("act_named", bound["id"], planning))

    def test_planning_action_without_a_selection_is_refused(self) -> None:
        _bound, actions = self.discovered_actions()

        # Naming no selection is a case of its own: for a NULL the comparison
        # `planning_selection_id = subject_id` is NULL, not false, and a CHECK
        # refuses only a false result.
        self.refused_by_check(
            COPY_ACTION, ("act_unnamed", None, actions["planning.advance"]["id"])
        )

    def test_advance_action_without_its_execution_is_refused(self) -> None:
        _bound, actions = self.discovered_actions()
        planning = actions["planning.advance"]["id"]

        # The rebuilt table carries the same rule for the three older kinds.
        for kind in ("workflow.advance", "discovery.advance", "advisory.advance"):
            with self.subTest(kind=kind):
                self.refused_by_check(
                    COPY_ACTION_AS_UNNAMED_ADVANCE, (f"act_{kind}", kind, planning)
                )

    def test_planning_action_names_nothing_but_its_selection(self) -> None:
        bound, actions = self.discovered_actions()
        planning = actions["planning.advance"]["id"]
        selection = bound["id"]
        run = bound["runs"][0]["run_id"]

        for column, named in (
            ("run_id", (run, None, None, None)),
            ("workflow_execution_id", (None, "wfx_guard", None, None)),
            ("discovery_execution_id", (None, None, "dsx_guard", None)),
            ("advisory_execution_id", (None, None, None, "avx_guard")),
        ):
            with self.subTest(also_names=column):
                self.refused_by_check(
                    COPY_ACTION_NAMING,
                    (
                        "act_two_subjects",
                        "planning.advance",
                        selection,
                        *named,
                        selection,
                        planning,
                    ),
                    foreign_keys=False,
                )
        self.accepted(
            COPY_ACTION_NAMING,
            (
                "act_one_subject",
                "planning.advance",
                selection,
                None,
                None,
                None,
                None,
                selection,
                planning,
            ),
        )

    def test_older_advance_actions_cannot_name_a_planning_selection(self) -> None:
        bound, actions = self.discovered_actions()
        planning = actions["planning.advance"]["id"]

        # Foreign keys are off so that only the table's own rule decides: the
        # executions these rows name do not exist.
        for kind, subject, named in (
            ("workflow.advance", "wfx_guard", ("wfx_guard", None, None)),
            ("discovery.advance", "dsx_guard", (None, "dsx_guard", None)),
            ("advisory.advance", "avx_guard", (None, None, "avx_guard")),
        ):
            with self.subTest(kind=kind):
                self.refused_by_check(
                    COPY_ACTION_NAMING,
                    (
                        "act_misnamed",
                        kind,
                        subject,
                        None,
                        *named,
                        bound["id"],
                        planning,
                    ),
                    foreign_keys=False,
                )
                self.accepted(
                    COPY_ACTION_NAMING,
                    ("act_named", kind, subject, None, *named, None, planning),
                    foreign_keys=False,
                )

    def test_run_action_cannot_name_a_planning_selection(self) -> None:
        bound, actions = self.discovered_actions()
        run = actions["run.execute"]["id"]

        self.refused_by_check(COPY_ACTION, ("act_misnamed", bound["id"], run))
        self.accepted(COPY_ACTION, ("act_unnamed", None, run))

    def test_supervisor_action_identity_cannot_change(self) -> None:
        _bound, actions = self.discovered_actions()
        for kind, action in actions.items():
            for statement in ACTION_IDENTITY_UPDATES:
                with self.subTest(kind=kind, statement=statement):
                    self.refused(
                        statement,
                        (action["id"],),
                        message="supervisor action identity is immutable",
                    )
            with self.subTest(kind=kind, statement="bookkeeping stays writable"):
                self.accepted(
                    "UPDATE supervisor_actions SET last_error_code = 'probe' "
                    "WHERE id = ?",
                    (action["id"],),
                )

    def test_supervisor_actions_cannot_be_deleted(self) -> None:
        _bound, actions = self.discovered_actions()
        for kind, action in actions.items():
            with self.subTest(kind=kind):
                self.refused(
                    "DELETE FROM supervisor_actions WHERE id = ?",
                    (action["id"],),
                    message="supervisor actions cannot be deleted",
                )

    def test_selection_identity_cannot_change(self) -> None:
        selected = self.select()
        for statement in SELECTION_IDENTITY_UPDATES:
            with self.subTest(statement=statement):
                self.refused(
                    statement,
                    (selected["id"],),
                    message="work-planning selection identity is immutable",
                )

    def test_selections_cannot_be_deleted(self) -> None:
        selected = self.select()

        # The selection's events also hold it by foreign key, but only on a
        # connection that enforces foreign keys. The trigger holds it on any.
        for foreign_keys in (True, False):
            with self.subTest(foreign_keys=foreign_keys):
                self.refused(
                    "DELETE FROM work_planning_selections WHERE id = ?",
                    (selected["id"],),
                    message="work-planning selections cannot be deleted",
                    foreign_keys=foreign_keys,
                )

    def test_planning_events_stay_append_only(self) -> None:
        selected = self.select()

        self.refused(
            "UPDATE work_planning_events SET to_state = 'approved' "
            "WHERE selection_id = ?",
            (selected["id"],),
            message="work-planning events are immutable",
        )
        self.refused(
            "DELETE FROM work_planning_events WHERE selection_id = ?",
            (selected["id"],),
            message="work-planning events cannot be deleted",
        )

    def test_run_idempotency_key_names_at_most_one_plan(self) -> None:
        _director, planned = self.drive_to_planned()
        plan = planned["current_plan"]["id"]
        key = self.stored_value(
            "SELECT idempotency_key FROM work_plans WHERE id = ?", (plan,)
        )
        self.assertEqual(key, "plan-planned")

        self.refused(
            COPY_PLAN,
            ("wpl_second_plan", key, plan),
            message=(
                "UNIQUE constraint failed: "
                "work_plans.author_run_id, work_plans.idempotency_key"
            ),
        )
        # Plans stored before schema 58 carry no key and are not constrained.
        self.accepted(COPY_PLAN, ("wpl_second_plan", None, plan))

    def test_run_idempotency_key_names_at_most_one_readiness_assessment(
        self,
    ) -> None:
        _director, planned = self.drive_to_planned()
        readiness = planned["readiness"]["id"]
        key = self.stored_value(
            "SELECT idempotency_key FROM work_readiness_assessments WHERE id = ?",
            (readiness,),
        )
        self.assertEqual(key, "readiness-planned")
        other = self.other_selection(planned)["id"]

        self.refused(
            COPY_READINESS,
            ("wra_second", other, key, readiness),
            message=(
                "UNIQUE constraint failed: "
                "work_readiness_assessments.author_run_id, "
                "work_readiness_assessments.idempotency_key"
            ),
        )
        # Assessments stored before schema 58 carry no key and are not constrained.
        self.accepted(COPY_READINESS, ("wra_second", other, None, readiness))


class FreshSchemaGuardTests(SchemaGuardCases, PlanningExecutionFixture):
    """The guards on a database initialised directly at the current schema."""


class MigratedSchemaGuardTests(SchemaGuardCases, PlanningExecutionFixture):
    """The same guards on a database that held an M20A selection at schema 57.

    The selection, its event and its run action were written at schema 57 and
    carried through the schema-58 rebuild; every later row is written through
    the API after the migration.
    """

    SOURCE_REVISION = LEGACY_SOURCE_REVISION

    def setUp(self) -> None:
        # Deliberately not the shared fixture's set-up: this database has to
        # come from a schema-57 file, not from a fresh initialisation.
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.database_path = self.root / "control-plane.db"
        # The guard cases plan with the migrated selection, so its planner
        # profile is given the schema-58 contract no schema-57 profile had.
        self.legacy = build_schema_57_planning_database(
            self.database_path,
            final_state="selected",
            planner_has_m20b_contract=True,
        )
        self.database = Database(self.database_path)
        self.assertEqual(self.database.initialize()["schema_version"], 68)
        self.results = WorkspaceResultStore(self.root / "results")
        self.operator = {"id": self.legacy["operator_id"]}

    def select(self, **overrides: object) -> dict[str, object]:
        """Return the migrated M20A selection in place of a new one."""

        self.assertEqual(overrides, {})
        return self.database.get_work_planning_selection(self.legacy["selection_id"])

    def test_action_carried_through_the_rebuild_keeps_its_identity(self) -> None:
        action = self.database.get_supervisor_action(self.legacy["action_id"])
        self.assertEqual(
            (action["kind"], action["run_id"], action["planning_selection_id"]),
            ("run.execute", self.legacy["run_id"], None),
        )
        for statement in ACTION_IDENTITY_UPDATES:
            with self.subTest(statement=statement):
                self.refused(
                    statement,
                    (action["id"],),
                    message="supervisor action identity is immutable",
                )
        self.refused(
            "DELETE FROM supervisor_actions WHERE id = ?",
            (action["id"],),
            message="supervisor actions cannot be deleted",
        )


class SchemaObjectParityTests(unittest.TestCase):
    """A migrated database carries the same guards as a fresh one."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.fresh = Database(root / "fresh.db")
        self.fresh.initialize()
        legacy_path = root / "schema-v57.db"
        build_schema_57_planning_database(legacy_path)
        self.migrated = Database(legacy_path)
        self.schema_57 = self.guards(self.migrated, REBUILT_TABLES)
        self.assertEqual(self.migrated.initialize()["schema_version"], 68)

    @staticmethod
    def guards(
        database: Database, tables: tuple[str, ...]
    ) -> dict[str, tuple[str, str, str | None]]:
        """Read every trigger and index on `tables`, with its normalised SQL."""

        with closing(database.connect()) as connection:
            return {
                row["name"]: (
                    row["type"],
                    row["tbl_name"],
                    None if row["sql"] is None else " ".join(row["sql"].split()),
                )
                for row in connection.execute(
                    "SELECT type, name, tbl_name, sql FROM sqlite_master "
                    "WHERE type IN ('trigger', 'index') ORDER BY name"
                )
                if row["tbl_name"] in tables
            }

    def test_migrated_database_has_the_triggers_and_indexes_of_a_fresh_one(
        self,
    ) -> None:
        fresh = self.guards(self.fresh, GUARDED_TABLES)
        migrated = self.guards(self.migrated, GUARDED_TABLES)

        self.assertEqual(migrated, fresh)
        self.assertEqual([name for name in SCHEMA_58_GUARDS if name not in fresh], [])

    def test_rebuilt_tables_keep_every_schema_57_trigger_and_index(self) -> None:
        migrated = self.guards(self.migrated, REBUILT_TABLES)
        # Schema 58 widens this one trigger to cover planning_selection_id.
        widened = "supervisor_action_identity_immutable"
        # Schema 68 adds the most recent baseline change to exact identity.
        exact = "work_planning_selection_exact"
        self.assertIn("admitted_baseline.change_sequence", migrated[exact][2])
        self.assertEqual(
            migrated[exact][2].split("thread_generation")[0],
            self.schema_57[exact][2].split("thread_generation")[0],
        )
        self.assertIn("planning_selection_id", migrated[widened][2])
        self.assertNotIn("planning_selection_id", self.schema_57[widened][2])

        self.assertEqual(
            {
                name: guard
                for name, guard in migrated.items()
                if name in self.schema_57 and name not in (widened, exact)
            },
            {
                name: guard
                for name, guard in self.schema_57.items()
                if name not in (widened, exact)
            },
        )


if __name__ == "__main__":
    unittest.main()
