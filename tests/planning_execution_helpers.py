from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from magic_glass_box.db import SCHEMA_V57, Database
from magic_glass_box.domain import (
    AgentProfileSpec,
    GatewayCapability,
    ProjectContext,
    WorkItemEnvelope,
    WorkLogEntry,
    canonical_json,
    content_sha256,
)
from magic_glass_box.gateway import RunGateway
from magic_glass_box.krab import KrabIdentity
from magic_glass_box.planning_director import PlanningDirector
from magic_glass_box.results import WorkspaceResultStore
from magic_glass_box.service import ControlPlane
from magic_glass_box.storage import core as storage_core
from magic_glass_box.supervision import Supervisor
from magic_glass_box.work_planning import (
    WorkPlan,
    WorkPlanDisposition,
    WorkReadinessAssessment,
)
from magic_glass_box.workflows import WorkflowConfigurationSpec
from tests.schema_helpers import LegacyProjectWriter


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


LEGACY_SOURCE_REVISION = "b" * 40


def build_schema_57_planning_database(
    path: Path,
    *,
    final_state: str = "approved",
    plan_by_second_run: bool = False,
    planner_has_m20b_contract: bool = False,
) -> dict[str, str]:
    """Create a real schema-57 database holding one M20A planning selection.

    Schema 57 had no planner run bindings: an ordinary planner-profile run
    authored the records. The current writers cannot run against the old
    schema, so the authored rows are inserted exactly as schema 57 stored them
    and the selection is left in `final_state`. Schema 57 did not require the
    plan to come from the run that wrote the readiness assessment;
    `plan_by_second_run` gives the plan a planner run of its own.

    The planner profile is one schema 57 could store: read-only, with no
    planning submission capability, because schema 57 had none.
    `planner_has_m20b_contract` gives it the schema-58 gateway contract
    instead. No schema-57 database held such a profile; the option exists so
    that tests of the rebuilt tables can carry the migrated selection through
    schema-58 planning.
    """

    steps = {
        "selected": (),
        "needs_refinement": ("needs_refinement",),
        "ready": ("ready",),
        "planned": ("ready", "planned"),
        "changes_requested": ("ready", "planned", "changes_requested"),
        "approved": ("ready", "planned", "approved"),
    }[final_state]
    with (
        mock.patch.object(storage_core, "SCHEMA_VERSION", 57),
        mock.patch.object(storage_core, "SCHEMA", SCHEMA_V57),
        # Only while manufacturing historical rows. The v57 writers had no
        # project recovery ledger. Use the real guards after migration.
        mock.patch("magic_glass_box.storage.work_planning.require_unfrozen"),
        mock.patch(
            "magic_glass_box.storage.work_planning.admitted_pin", return_value=None
        ),
        mock.patch("magic_glass_box.storage.runs.admitted_pin", return_value=None),
        mock.patch("magic_glass_box.storage.queries.drift_status", return_value={}),
        mock.patch("magic_glass_box.storage.runs.require_run_baseline"),
        mock.patch("magic_glass_box.storage.attempts.require_run_baseline"),
        mock.patch("magic_glass_box.storage.attempts.require_planner_launch"),
        mock.patch("magic_glass_box.storage.workflow_plans.require_planner_launch"),
        mock.patch("magic_glass_box.storage.runs.require_unfrozen"),
        mock.patch("magic_glass_box.storage.attempts.require_unfrozen"),
    ):
        legacy = Database(path)
        # Build the historical schema without running today's status queries
        # against tables that did not exist in schema 57.
        legacy._prepare_file()
        with closing(legacy.connect()) as connection:
            legacy._initialize_schema(connection)
            if connection.execute("PRAGMA user_version").fetchone()[0] != 57:
                raise AssertionError("the legacy fixture must start at schema 57")
        legacy = LegacyProjectWriter(path)
        operator = legacy.create_user("legacy-operator", "Legacy Operator")
        instance = legacy.create_krab_instance("Legacy Krab", "http://127.0.0.1:9765")

        def identity(handle: str, fill: str) -> dict[str, object]:
            return legacy.store_krab_identity(
                instance["id"],
                KrabIdentity("usr_" + fill * 32, handle, 1),
                f"file:/private/{handle}",
            )

        planner_identity = identity("legacy-planner", "6")
        producer_identity = identity("legacy-producer", "7")
        reviewer_identity = identity("legacy-reviewer", "8")
        project = legacy.create_project(
            instance_id=instance["id"],
            krab_project_id="prj_" + "9" * 32,
            krab_project_key="legacy-planning",
            display_name="Legacy Planning",
            context=ProjectContext.from_mapping(
                {
                    "purpose": "Preserve admitted M20A authority.",
                    "instructions": ["Migrate without reinterpretation."],
                }
            ),
            created_by=operator["id"],
        )
        item = legacy.import_work_item(
            project_key="legacy-planning",
            envelope=WorkItemEnvelope.from_mapping(
                {
                    "schema_version": 1,
                    "source": "manual",
                    "external_id": "LEGACY-PLAN-1",
                    "source_updated_at": "2026-12-02T12:00:00Z",
                    "title": "Preserve this planning selection",
                    "brief": "Migrate one nonempty M20A record.",
                    "acceptance_criteria": ["The exact selection survives."],
                }
            ),
            imported_by=operator["id"],
        )

        def profile(
            name: str, identity_id: str, workspace_mode: str
        ) -> dict[str, object]:
            planner = name == "Legacy Planner"
            return legacy.create_agent_profile(
                name=name,
                spec=AgentProfileSpec.create(
                    image=f"{name.lower()}@sha256:legacy",
                    command=[name.lower(), "run"],
                    workspace_mode=workspace_mode,
                    network_mode="gateway_only" if planner else "none",
                    gateway_capabilities=(
                        [
                            "run.describe",
                            *(
                                ["planning.readiness.submit", "planning.plan.submit"]
                                if planner_has_m20b_contract
                                else []
                            ),
                        ]
                        if planner
                        else []
                    ),
                ),
                krab_identity_id=identity_id,
                created_by=operator["id"],
            )

        profile("Legacy Planner", planner_identity["id"], "read_only")
        profile("Legacy Producer", producer_identity["id"], "copy_on_write")
        profile("Legacy Reviewer", reviewer_identity["id"], "read_only")
        legacy.create_workflow_configuration(
            project_key="legacy-planning",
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
            producer_profile_name="Legacy Producer",
            reviewer_profile_name="Legacy Reviewer",
            created_by=operator["id"],
        )
        legacy.set_work_planning_authority(
            project_key="legacy-planning",
            user_handle="legacy-operator",
            can_select=True,
            can_disposition=True,
            expected_version=0,
            changed_by=operator["id"],
        )
        stored_profile_spec = legacy._planning_profile_spec

        def profile_spec_as_schema_57_read_it(
            row: sqlite3.Row, *, role: str
        ) -> AgentProfileSpec:
            # Schema 57 asked a planner profile only for a read-only workspace.
            # The current selection writer also asks for the gateway contract,
            # which stores nothing, so it is shown a profile that has it.
            spec = stored_profile_spec(row, role=role)
            if role != "planner" or planner_has_m20b_contract:
                return spec
            return AgentProfileSpec.create(
                image=spec.image,
                command=list(spec.command),
                workspace_mode=spec.workspace_mode.value,
                network_mode="gateway_only",
                gateway_capabilities=[
                    "run.describe",
                    "planning.readiness.submit",
                    "planning.plan.submit",
                ],
            )

        with (
            mock.patch.object(
                legacy,
                "get_work_planning_selection",
                return_value={"stored": True},
            ),
            mock.patch.object(
                legacy,
                "_planning_profile_spec",
                side_effect=profile_spec_as_schema_57_read_it,
            ),
        ):
            legacy.select_work_item_for_planning(
                project_key="legacy-planning",
                work_item_id=item["id"],
                planner_profile_name="Legacy Planner",
                configuration_name="default",
                source_revision=LEGACY_SOURCE_REVISION,
                expected_context_version_id=project["context_version_id"],
                expected_work_item_version_id=item["work_item_version_id"],
                expected_thread_generation=1,
                expected_thread_version=1,
                expected_configuration_version=1,
                selected_by=operator["id"],
                idempotency_key="legacy-selection",
            )
        with closing(legacy.connect()) as connection:
            selection_id = connection.execute(
                "SELECT id FROM work_planning_selections"
            ).fetchone()[0]

        def running_planner(name: str) -> tuple[dict[str, object], dict[str, object]]:
            created = legacy.create_run(
                project_key="legacy-planning",
                profile_name="Legacy Planner",
                work_item_id=item["id"],
                requested_by=operator["id"],
                source_revision=LEGACY_SOURCE_REVISION,
            )
            preparing = legacy.begin_run_attempt(
                created["id"],
                runtime_adapter="command",
                owner_id="legacy-planning-test",
                expected_run_version=created["version"],
            )
            started = legacy.start_run_attempt(
                preparing["id"],
                owner_id="legacy-planning-test",
                expected_attempt_version=preparing["version"],
                expected_run_version=preparing["run_version"],
                source_revision=LEGACY_SOURCE_REVISION,
                container_id=f"{name}-container",
                container_name=name,
                image_id="legacy-planner@sha256:abc",
            )
            return created, started

        run, attempt = running_planner("legacy-planner")
        plan_run, plan_attempt = (
            running_planner("legacy-plan-author")
            if plan_by_second_run
            else (run, attempt)
        )
        readiness_document = readiness_value()
        if "needs_refinement" in steps:
            readiness_document = {
                "schema_version": 1,
                "verdict": "needs_refinement",
                "rationale": "A product decision is still missing.",
                "missing_information": ["Define the observable failure behavior."],
            }
        readiness = WorkReadinessAssessment.from_mapping(readiness_document)
        plan = WorkPlan.from_mapping(plan_value())
        decision = "changes_requested" if "changes_requested" in steps else "approved"
        disposition = WorkPlanDisposition.from_mapping(
            {
                "schema_version": 1,
                "decision": decision,
                "summary": "The admitted M20A plan received its disposition.",
                "details": (
                    ["Tighten the excluded scope."]
                    if decision == "changes_requested"
                    else []
                ),
            }
        )
        readiness_id = "wra_" + "a" * 32
        plan_id = "wpl_" + "b" * 32
        disposition_id = "wpd_" + "c" * 32
        action_id = "act_" + "d" * 32
        readiness_json = canonical_json({"assessment": readiness.to_dict()})
        plan_json = canonical_json({"plan": plan.to_dict(), "responds_to": None})
        disposition_json = canonical_json({"disposition": disposition.to_dict()})
        now = legacy.now()
        events: list[tuple[int, str, str, str]] = []
        with closing(legacy.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if steps:
                connection.execute(
                    "INSERT INTO work_readiness_assessments "
                    "(id, selection_id, selection_version, schema_version, "
                    "assessment_json, content_sha256, verdict, author_run_id, "
                    "author_attempt_id, created_at) VALUES (?, ?, 1, 1, ?, ?, "
                    "?, ?, ?, ?)",
                    (
                        readiness_id,
                        selection_id,
                        readiness_json,
                        content_sha256(readiness_json),
                        readiness.verdict.value,
                        run["id"],
                        attempt["id"],
                        now,
                    ),
                )
                events.append(
                    (2, "work_planning.readiness_recorded", "selected", steps[0])
                )
            if "planned" in steps:
                connection.execute(
                    "INSERT INTO work_plans "
                    "(id, selection_id, sequence, selection_version, "
                    "readiness_assessment_id, schema_version, plan_json, "
                    "content_sha256, author_run_id, author_attempt_id, created_at) "
                    "VALUES (?, ?, 1, 2, ?, 1, ?, ?, ?, ?, ?)",
                    (
                        plan_id,
                        selection_id,
                        readiness_id,
                        plan_json,
                        content_sha256(plan_json),
                        plan_run["id"],
                        plan_attempt["id"],
                        now,
                    ),
                )
                events.append((3, "work_planning.plan_recorded", "ready", "planned"))
            if steps and steps[-1] in {"changes_requested", "approved"}:
                connection.execute(
                    "INSERT INTO work_plan_dispositions "
                    "(id, selection_id, plan_id, selection_version, "
                    "schema_version, disposition_json, content_sha256, decision, "
                    "recorded_by, created_at) VALUES (?, ?, ?, 3, 1, ?, ?, "
                    "?, ?, ?)",
                    (
                        disposition_id,
                        selection_id,
                        plan_id,
                        disposition_json,
                        content_sha256(disposition_json),
                        decision,
                        operator["id"],
                        now,
                    ),
                )
                events.append((4, f"work_planning.{decision}", "planned", decision))
            connection.execute(
                "UPDATE work_planning_selections SET state = ?, "
                "version = ?, updated_at = ? WHERE id = ?",
                (final_state, len(events) + 1, now, selection_id),
            )
            for sequence, kind, from_state, to_state in events:
                connection.execute(
                    "INSERT INTO work_planning_events "
                    "(selection_id, sequence, kind, from_state, to_state, "
                    "metadata_json, actor_user_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, '{}', ?, ?)",
                    (
                        selection_id,
                        sequence,
                        kind,
                        from_state,
                        to_state,
                        operator["id"],
                        now,
                    ),
                )
            connection.execute(
                "INSERT INTO supervisor_actions "
                "(id, kind, subject_id, subject_version, run_id, "
                "workflow_execution_id, discovery_execution_id, "
                "advisory_execution_id, state, version, attempt_count, "
                "max_attempts, retry_backoff_json, available_at, owner_id, "
                "lease_expires_at, last_error_code, created_at, updated_at, "
                "finished_at) VALUES (?, 'run.execute', ?, 1, ?, NULL, NULL, "
                "NULL, 'pending', 1, 0, 1, '[]', ?, NULL, NULL, NULL, ?, ?, "
                "NULL)",
                (action_id, run["id"], run["id"], now, now, now),
            )
            connection.commit()
    return {
        "selection_id": selection_id,
        "plan_id": plan_id,
        "run_id": run["id"],
        "attempt_id": attempt["id"],
        "plan_run_id": plan_run["id"],
        "plan_attempt_id": plan_attempt["id"],
        "action_id": action_id,
        "operator_id": operator["id"],
        "version": str(len(events) + 1),
    }


class _FailAfterStatement:
    def __init__(self, connection: sqlite3.Connection, fragment: str):
        self._connection = connection
        self._fragment = fragment
        self._failed = False

    def execute(self, statement: str, parameters: object = ()) -> sqlite3.Cursor:
        cursor = self._connection.execute(statement, parameters)
        if not self._failed and self._fragment in statement:
            self._failed = True
            raise RuntimeError(f"injected failure after {self._fragment}")
        return cursor

    def __getattr__(self, name: str) -> object:
        return getattr(self._connection, name)


@contextmanager
def fail_after_statement(database: Database, fragment: str) -> object:
    connection = database.connect()
    try:
        yield _FailAfterStatement(connection, fragment)
    finally:
        connection.close()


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

    def start_attempt(self, run: dict[str, object]) -> dict[str, object]:
        preparing = self.database.begin_run_attempt(
            run["id"],
            runtime_adapter="command",
            owner_id="planning-director",
            expected_run_version=run["version"],
        )
        return self.database.start_run_attempt(
            preparing["id"],
            owner_id="planning-director",
            expected_attempt_version=preparing["version"],
            expected_run_version=preparing["run_version"],
            source_revision=self.SOURCE_REVISION,
            container_id=f"container-{run['id']}",
            container_name=f"planner-{run['id']}",
            image_id="planner@sha256:abc",
        )

    def complete_work_thread(self, selected: dict[str, object]) -> None:
        """Seal the selection's work thread the way its owner does.

        A thread is sealed only after a run has recorded its outcome, so an
        ordinary run on the work item records one and finishes first.
        """

        run = self.database.create_run(
            project_key=selected["project_key"],
            profile_name=selected["planner_profile_name"],
            work_item_id=selected["work_item_id"],
            requested_by=self.operator["id"],
            source_revision=selected["source_revision"],
        )
        attempt = self.start_attempt(run)
        self.database.append_work_log(
            run["id"],
            WorkLogEntry.from_mapping(
                {
                    "schema_version": 1,
                    "kind": "outcome",
                    "summary": "The work item needs no plan after all.",
                    "details": [],
                    "artifacts": [],
                    "related_interaction_ids": [],
                    "candidate_revision": None,
                }
            ),
            idempotency_key="outcome-recorded",
        )
        self.finish_attempt(attempt, workspace_name="outcome")
        self.database.complete_work_item(
            selected["work_item_id"],
            completed_by=self.operator["id"],
            expected_thread_version=self.work_thread(selected)["version"],
        )

    def work_thread(self, selected: dict[str, object]) -> dict[str, object]:
        return self.database.get_work_item(selected["work_item_id"])["work_thread"]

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

    def cancel_attempt(
        self, run_id: str, attempt: dict[str, object], *, workspace_name: str
    ) -> None:
        """End a running planner attempt the way an operator's cancellation does."""

        self.database.request_run_cancellation(
            run_id,
            requested_by=self.operator["id"],
            expected_run_version=self.database.get_run(run_id)["version"],
            reason="operator stopped the planner",
        )
        self.finish_attempt(attempt, workspace_name=workspace_name, exit_code=143)
        self.assertEqual(self.database.get_run(run_id)["state"], "cancelled")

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
