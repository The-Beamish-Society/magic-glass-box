from __future__ import annotations

from unittest import mock

from magic_glass_box.db import (
    ConcurrentUpdateError,
    ConflictError,
    Database,
    NotFoundError,
    StorageError,
)
from magic_glass_box.domain import ValidationError
from magic_glass_box.planning_director import PlanningDirector
from magic_glass_box.service import ControlPlane
from magic_glass_box.storage.supervision import ACTION_DISCOVERY_STREAMS
from magic_glass_box.supervision import Supervisor
from tests.planning_execution_helpers import (
    PlanningExecutionFixture,
    RecordingCoordinator,
    UnusedEscalationTransport,
    build_schema_57_planning_database,
)

SELECTOR_MUST_INSPECT = {
    "kind": "selector",
    "subject": "operator",
    "next_action": "inspect_failure",
}


def action_summary(action: dict[str, object]) -> tuple[object, ...]:
    return (
        action["subject_version"],
        action["state"],
        action["attempt_count"],
        action["last_error_code"],
    )


class PlanningAdvanceFailureTests(PlanningExecutionFixture):
    """A selection whose planning cannot proceed ends with a durable reason."""

    def assert_failed_without_run(
        self,
        selection: dict[str, object],
        *,
        from_state: str,
        version: int,
        metadata: dict[str, object],
    ) -> dict[str, object]:
        failed = self.current(selection)
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["version"], version)
        self.assertEqual(failed["responsibility"], SELECTOR_MUST_INSPECT)
        event = failed["events"][-1]
        self.assertEqual(
            (event["sequence"], event["kind"], event["from_state"], event["to_state"]),
            (version, "work_planning.failed", from_state, "failed"),
        )
        self.assertEqual(event["metadata"], metadata)
        self.assertIsNone(event["actor_user"])
        self.assertIsNone(event["actor_run_id"])
        self.assertIsNone(event["actor_attempt_id"])
        return failed

    def test_pin_change_before_the_initial_planner_run_fails_the_selection(
        self,
    ) -> None:
        selected = self.select()
        self.change_project_context()
        supervisor = self.supervisor(coordinator=RecordingCoordinator())

        supervisor.tick(wait=True)

        failed = self.assert_failed_without_run(
            selected,
            from_state="selected",
            version=2,
            metadata={
                "reason": (
                    "planner run could not be admitted: project context changed"
                ),
                "run_id": None,
            },
        )
        self.assertEqual(failed["runs"], [])
        self.assertEqual(
            [action_summary(item) for item in self.planning_actions(selected["id"])],
            [(1, "succeeded", 1, None)],
        )
        supervisor.tick(wait=True)
        supervisor.tick(wait=True)
        self.assertEqual(len(self.planning_actions(selected["id"])), 1)
        self.assertEqual(self.current(selected)["version"], 2)

    def test_pin_change_before_the_correction_run_fails_the_selection(self) -> None:
        _director, planned = self.drive_to_planned()
        changes = self.request_plan_changes(planned, round_number=1)
        self.change_project_context()
        supervisor = self.supervisor(coordinator=RecordingCoordinator())

        supervisor.tick(wait=True)

        failed = self.assert_failed_without_run(
            changes,
            from_state="changes_requested",
            version=changes["version"] + 1,
            metadata={
                "reason": (
                    "planner run could not be admitted: project context changed"
                ),
                "run_id": None,
            },
        )
        self.assertEqual(len(failed["runs"]), 1)
        self.assertEqual(len(failed["plans"]), 1)
        self.assertEqual(failed["current_disposition"]["decision"], "changes_requested")

    def test_every_run_admission_refusal_becomes_a_durable_failure(self) -> None:
        for refusal in (
            ConflictError("planner connector grant expired"),
            NotFoundError("active user not found: usr_missing"),
            ValidationError("planning_plan_sequence must be between 1 and 10"),
        ):
            with self.subTest(refusal=type(refusal).__name__):
                self.setUp()
                selected = self.select()
                director = PlanningDirector(ControlPlane(self.database))

                with mock.patch.object(
                    self.database, "create_run", side_effect=refusal
                ):
                    finished = director.advance(
                        selected["id"], expected_version=selected["version"]
                    )

                self.assertTrue(finished)
                self.assert_failed_without_run(
                    selected,
                    from_state="selected",
                    version=2,
                    metadata={
                        "reason": f"planner run could not be admitted: {refusal}",
                        "run_id": None,
                    },
                )

    def test_lost_races_and_storage_faults_do_not_fail_the_selection(self) -> None:
        for fault in (
            ConcurrentUpdateError("work-planning selection version changed"),
            StorageError("database is locked"),
        ):
            with self.subTest(fault=type(fault).__name__):
                self.setUp()
                selected = self.select()
                director = PlanningDirector(ControlPlane(self.database))

                with (
                    mock.patch.object(self.database, "create_run", side_effect=fault),
                    self.assertRaises(type(fault)),
                ):
                    director.advance(
                        selected["id"], expected_version=selected["version"]
                    )

                unchanged = self.current(selected)
                self.assertEqual(unchanged["state"], "selected")
                self.assertEqual(unchanged["version"], 1)
                self.assertEqual(len(unchanged["events"]), 1)

    def test_exhausted_planning_action_fails_the_selection_at_next_discovery(
        self,
    ) -> None:
        selected = self.select()
        without_director = self.supervisor(
            with_planning_director=False, supervisor_id="no-planning-director"
        )
        without_director.tick(wait=True)
        [action] = self.planning_actions(selected["id"])
        self.assertEqual(action_summary(action), (1, "exhausted", 1, "SupervisorError"))
        self.assertEqual(self.current(selected)["state"], "selected")

        created = self.database.enqueue_supervisor_actions(max_candidates=160)

        self.assertEqual(created, [])
        self.assert_failed_without_run(
            selected,
            from_state="selected",
            version=2,
            metadata={
                "reason": "planning.advance supervisor action was exhausted",
                "run_id": None,
                "action_id": action["id"],
                "error_code": "SupervisorError",
            },
        )
        self.assertEqual(self.database.enqueue_supervisor_actions(), [])
        self.assertEqual(self.current(selected)["version"], 2)
        self.assertEqual(len(self.planning_actions(selected["id"])), 1)

    def test_planning_action_abandoned_four_times_fails_the_selection(self) -> None:
        selected = self.select()
        self.database.enqueue_supervisor_actions(max_candidates=160)
        for claim in range(4):
            with mock.patch.object(
                self.database, "now", return_value=self.clock(120 * (claim + 1))
            ):
                claimed = self.database.claim_supervisor_action(
                    owner_id="crashing-supervisor", lease_seconds=60
                )
            self.assertEqual(claimed["attempt_count"], claim + 1)
        with mock.patch.object(self.database, "now", return_value=self.clock(600)):
            self.assertIsNone(
                self.database.claim_supervisor_action(
                    owner_id="surviving-supervisor", lease_seconds=60
                )
            )
            [action] = self.planning_actions(selected["id"])
            self.assertEqual(
                action_summary(action), (1, "exhausted", 4, "LeaseExpired")
            )

            self.database.enqueue_supervisor_actions(max_candidates=160)

        self.assert_failed_without_run(
            selected,
            from_state="selected",
            version=2,
            metadata={
                "reason": "planning.advance supervisor action was exhausted",
                "run_id": None,
                "action_id": action["id"],
                "error_code": "LeaseExpired",
            },
        )

    def test_exhausted_action_for_an_older_version_does_not_fail_the_selection(
        self,
    ) -> None:
        selected = self.select()
        self.supervisor(
            with_planning_director=False, supervisor_id="no-planning-director"
        ).tick(wait=True)
        director = PlanningDirector(ControlPlane(self.database))
        director.advance(selected["id"], expected_version=selected["version"])
        bound = self.current(selected)
        self.assertEqual(bound["version"], 2)

        created = self.database.enqueue_supervisor_actions(max_candidates=160)

        current = self.current(selected)
        self.assertEqual(current["state"], "selected")
        self.assertEqual(current["version"], 2)
        self.assertEqual(
            [action_summary(item) for item in self.planning_actions(selected["id"])],
            [(1, "exhausted", 1, "SupervisorError"), (2, "pending", 0, None)],
        )
        self.assertIn("planning.advance", {action["kind"] for action in created})

        self.database.enqueue_supervisor_actions(max_candidates=160)

        self.assertEqual(self.current(selected)["state"], "selected")
        self.assertEqual(self.current(selected)["version"], 2)

    def test_selection_waiting_on_a_human_disposition_is_never_swept(self) -> None:
        _director, planned = self.drive_to_planned()
        supervisor = self.supervisor(coordinator=RecordingCoordinator())

        supervisor.tick(wait=True)
        supervisor.tick(wait=True)
        supervisor.tick(wait=True)

        waiting = self.current(planned)
        self.assertEqual(waiting["state"], "planned")
        self.assertEqual(waiting["version"], planned["version"])
        self.assertEqual(
            [action_summary(item) for item in self.planning_actions(planned["id"])],
            [(planned["version"], "succeeded", 1, None)],
        )
        self.assertEqual(
            waiting["responsibility"]["next_action"], "disposition_current_plan"
        )

    def test_exhausted_action_sweep_is_bounded_per_discovery(self) -> None:
        first = self.select()
        second = self.select_other_work_item("PLAN-EXEC-2")
        self.database.enqueue_supervisor_actions(max_candidates=160)
        for _selection in (first, second):
            claimed = self.database.claim_supervisor_action(
                owner_id="failing-supervisor", lease_seconds=60
            )
            self.database.fail_supervisor_action(
                claimed["id"],
                owner_id="failing-supervisor",
                expected_version=claimed["version"],
                error_code="SupervisorError",
                retryable=False,
            )
        self.assertEqual(
            [
                (self.current(selection)["state"], action["state"])
                for selection in (first, second)
                for action in self.planning_actions(selection["id"])
            ],
            [("selected", "exhausted"), ("selected", "exhausted")],
        )

        self.database.enqueue_supervisor_actions(
            max_candidates=ACTION_DISCOVERY_STREAMS
        )

        self.assertEqual(
            [self.current(item)["state"] for item in (first, second)],
            ["failed", "selected"],
        )
        self.database.enqueue_supervisor_actions(
            max_candidates=ACTION_DISCOVERY_STREAMS
        )
        self.assertEqual(
            [self.current(item)["state"] for item in (first, second)],
            ["failed", "failed"],
        )

    def exhaust_current_planning_action(
        self, selection: dict[str, object]
    ) -> dict[str, object]:
        self.database.enqueue_supervisor_actions(max_candidates=160)
        claimed = self.database.claim_supervisor_action(
            owner_id="failing-supervisor", lease_seconds=60
        )
        self.assertEqual(claimed["kind"], "planning.advance")
        self.assertEqual(claimed["planning_selection_id"], selection["id"])
        self.assertEqual(claimed["subject_version"], selection["version"])
        return self.database.fail_supervisor_action(
            claimed["id"],
            owner_id="failing-supervisor",
            expected_version=claimed["version"],
            error_code="StorageError",
            retryable=False,
        )

    def test_exhausted_action_fails_a_selection_from_every_in_flight_state(
        self,
    ) -> None:
        def selected() -> dict[str, object]:
            return self.select()

        def needs_refinement() -> dict[str, object]:
            selection = self.select()
            _director, run_id, _attempt = self.start_planner_attempt(selection)
            self.submit_needs_refinement(self.gateway(run_id), key="refine-sweep")
            return self.current(selection)

        def ready() -> dict[str, object]:
            selection = self.select()
            _director, run_id, _attempt = self.start_planner_attempt(selection)
            self.submit_readiness(self.gateway(run_id), key="ready-sweep")
            return self.current(selection)

        def planned() -> dict[str, object]:
            return self.drive_to_planned()[1]

        def changes_requested() -> dict[str, object]:
            return self.request_plan_changes(self.drive_to_planned()[1], round_number=1)

        for state, build in (
            ("selected", selected),
            ("needs_refinement", needs_refinement),
            ("ready", ready),
            ("planned", planned),
            ("changes_requested", changes_requested),
        ):
            with self.subTest(state=state):
                self.setUp()
                selection = build()
                self.assertEqual(selection["state"], state)
                exhausted = self.exhaust_current_planning_action(selection)
                self.assertEqual(exhausted["state"], "exhausted")

                self.database.enqueue_supervisor_actions(max_candidates=160)

                self.assert_failed_without_run(
                    selection,
                    from_state=state,
                    version=selection["version"] + 1,
                    metadata={
                        "reason": "planning.advance supervisor action was exhausted",
                        "run_id": None,
                        "action_id": exhausted["id"],
                        "error_code": "StorageError",
                    },
                )


class LegacySelectionTests(PlanningExecutionFixture):
    """M20A selections that were in flight when schema 58 arrived."""

    def migrate(self, final_state: str) -> tuple[Database, dict[str, str]]:
        path = self.root / f"schema-v57-{final_state}.db"
        legacy = build_schema_57_planning_database(path, final_state=final_state)
        migrated = Database(path)
        self.assertEqual(migrated.initialize()["schema_version"], 58)
        return migrated, legacy

    def legacy_supervisor(self, database: Database) -> Supervisor:
        supervisor = Supervisor(
            database,
            RecordingCoordinator(),
            UnusedEscalationTransport(),
            planning_director=PlanningDirector(ControlPlane(database)),
            supervisor_id="legacy-supervisor",
            max_workers=1,
        )
        self.addCleanup(supervisor.close)
        return supervisor

    def test_unbound_in_flight_selection_fails_with_a_named_reason(self) -> None:
        for final_state, plan_sequence in (
            ("needs_refinement", 1),
            ("ready", 1),
            ("planned", 1),
            ("changes_requested", 1),
        ):
            with self.subTest(final_state=final_state):
                database, legacy = self.migrate(final_state)
                before = database.get_work_planning_selection(legacy["selection_id"])
                self.assertEqual(before["state"], final_state)
                self.assertEqual(before["runs"], [])
                supervisor = self.legacy_supervisor(database)

                for _tick in range(3):
                    supervisor.tick(wait=True)

                failed = database.get_work_planning_selection(legacy["selection_id"])
                self.assertEqual(failed["state"], "failed")
                self.assertEqual(failed["version"], before["version"] + 1)
                event = failed["events"][-1]
                self.assertEqual(
                    (event["kind"], event["from_state"], event["to_state"]),
                    ("work_planning.failed", final_state, "failed"),
                )
                self.assertEqual(
                    event["metadata"],
                    {
                        "reason": (
                            "work-planning selection has no bound planner run for "
                            f"plan sequence {plan_sequence}; it was admitted before "
                            "pinned planner execution and must be selected again"
                        ),
                        "run_id": None,
                    },
                )
                self.assertEqual(
                    failed["responsibility"],
                    {
                        "kind": "selector",
                        "subject": "legacy-operator",
                        "next_action": "inspect_failure",
                    },
                )
                planning_actions = [
                    (action["subject_version"], action["state"])
                    for action in database.list_supervisor_actions()
                    if action["kind"] == "planning.advance"
                ]
                self.assertEqual(planning_actions, [(before["version"], "succeeded")])
                self.assertEqual(len(failed["plans"]), len(before["plans"]))
                self.assertEqual(failed["readiness"], before["readiness"])

    def test_selected_legacy_selection_gets_a_bound_planner_run(self) -> None:
        database, legacy = self.migrate("selected")
        supervisor = self.legacy_supervisor(database)

        for _tick in range(3):
            supervisor.tick(wait=True)

        current = database.get_work_planning_selection(legacy["selection_id"])
        self.assertEqual(current["state"], "selected")
        self.assertEqual(current["version"], 2)
        self.assertEqual([run["plan_sequence"] for run in current["runs"]], [1])
        self.assertNotEqual(current["runs"][0]["run_id"], legacy["run_id"])

    def test_approved_legacy_selection_is_left_exactly_as_admitted(self) -> None:
        database, legacy = self.migrate("approved")
        before = database.get_work_planning_selection(legacy["selection_id"])
        supervisor = self.legacy_supervisor(database)

        for _tick in range(3):
            supervisor.tick(wait=True)

        after = database.get_work_planning_selection(legacy["selection_id"])
        self.assertEqual(after, before)
        self.assertEqual(after["state"], "approved")
        self.assertTrue(after["approval_effective"])
        self.assertEqual(
            [
                action
                for action in database.list_supervisor_actions()
                if action["kind"] == "planning.advance"
            ],
            [],
        )
