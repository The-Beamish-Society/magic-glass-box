from __future__ import annotations

import time
from contextlib import closing
from datetime import datetime, timedelta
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
from magic_glass_box.work_planning import WorkPlanDisposition
from tests.planning_execution_helpers import (
    LEGACY_SOURCE_REVISION,
    PlanningExecutionFixture,
    RecordingCoordinator,
    UnusedEscalationTransport,
    build_schema_57_planning_database,
    fail_after_statement,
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

    def exhaust_actions(
        self, action_ids: set[str], *, error_code: str = "StorageError"
    ) -> dict[str, dict[str, object]]:
        """Exhaust exact pending actions without depending on claim order."""

        remaining = set(action_ids)
        claimed_actions: dict[str, dict[str, object]] = {}
        while remaining:
            claimed = self.database.claim_supervisor_action(
                owner_id="failing-supervisor", lease_seconds=60
            )
            self.assertIsNotNone(claimed)
            if claimed["id"] in remaining:
                claimed_actions[claimed["id"]] = claimed
                remaining.remove(claimed["id"])
            else:
                self.database.complete_supervisor_action(
                    claimed["id"],
                    owner_id="failing-supervisor",
                    expected_version=claimed["version"],
                )
        return {
            action_id: self.database.fail_supervisor_action(
                action_id,
                owner_id="failing-supervisor",
                expected_version=action["version"],
                error_code=error_code,
                retryable=False,
            )
            for action_id, action in claimed_actions.items()
        }

    def run_actions(self, run_ids: set[str]) -> list[dict[str, object]]:
        return sorted(
            (
                action
                for action in self.database.list_supervisor_actions()
                if action["kind"] == "run.execute" and action["run_id"] in run_ids
            ),
            key=lambda action: (action["run_id"], action["subject_version"]),
        )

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

    def test_exhausted_planner_launch_fails_the_bound_selection(self) -> None:
        selected = self.select()
        PlanningDirector(ControlPlane(self.database)).advance(
            selected["id"], expected_version=selected["version"]
        )
        bound = self.current(selected)
        [run] = bound["runs"]
        self.assertEqual(run["state"], "queued")

        self.database.enqueue_supervisor_actions(max_candidates=160)
        launch = next(
            action
            for action in self.database.list_supervisor_actions()
            if action["kind"] == "run.execute" and action["run_id"] == run["run_id"]
        )
        self.assertEqual(launch["state"], "pending")
        current = self.current(bound)
        self.assertEqual(
            (current["state"], current["version"]),
            (bound["state"], bound["version"]),
        )
        launch_clock = datetime.fromisoformat(launch["available_at"])
        for attempt, seconds in enumerate((0, 5, 35, 335), start=1):
            now = (launch_clock + timedelta(seconds=seconds)).isoformat(
                timespec="microseconds"
            )
            with mock.patch.object(self.database, "now", return_value=now):
                while True:
                    claimed = self.database.claim_supervisor_action(
                        owner_id="failing-launch-supervisor", lease_seconds=60
                    )
                    self.assertIsNotNone(claimed)
                    if claimed["id"] == launch["id"]:
                        break
                    self.database.complete_supervisor_action(
                        claimed["id"],
                        owner_id="failing-launch-supervisor",
                        expected_version=claimed["version"],
                    )
                launch = self.database.fail_supervisor_action(
                    claimed["id"],
                    owner_id="failing-launch-supervisor",
                    expected_version=claimed["version"],
                    error_code="StorageError",
                    retryable=True,
                )
            self.assertEqual(launch["attempt_count"], attempt)
        exhausted = launch
        self.assertEqual(exhausted["state"], "exhausted")

        after_retry_window = (launch_clock + timedelta(seconds=336)).isoformat(
            timespec="microseconds"
        )
        with mock.patch.object(self.database, "now", return_value=after_retry_window):
            self.database.enqueue_supervisor_actions(max_candidates=160)

        failed = self.current(bound)
        self.assertEqual(
            (failed["state"], failed["version"]),
            ("failed", bound["version"] + 1),
        )
        self.assertEqual(
            failed["events"][-1]["metadata"],
            {
                "reason": "planner run launch supervisor action was exhausted",
                "run_id": run["run_id"],
                "action_id": exhausted["id"],
                "error_code": "StorageError",
            },
        )
        self.assertEqual(failed["events"][-1]["actor_run_id"], run["run_id"])

    def test_exhausted_latest_correction_launch_fails_the_selection(self) -> None:
        _director, planned = self.drive_to_planned()
        changes = self.request_plan_changes(planned, round_number=1)
        PlanningDirector(ControlPlane(self.database)).advance(
            changes["id"], expected_version=changes["version"]
        )
        correcting = self.current(changes)
        self.assertEqual(
            [(run["plan_sequence"], run["state"]) for run in correcting["runs"]],
            [(1, "succeeded"), (2, "queued")],
        )
        correction = correcting["runs"][-1]
        self.database.enqueue_supervisor_actions(max_candidates=160)
        [launch] = self.run_actions({correction["run_id"]})
        [exhausted] = self.exhaust_actions({launch["id"]}).values()

        self.database.enqueue_supervisor_actions(max_candidates=160)

        failed = self.current(correcting)
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(
            failed["events"][-1]["metadata"],
            {
                "reason": "planner run launch supervisor action was exhausted",
                "run_id": correction["run_id"],
                "action_id": exhausted["id"],
                "error_code": "StorageError",
            },
        )

    def test_stale_exhausted_launch_does_not_fail_a_requeued_run(self) -> None:
        bound = self.bind_planner_run(self.select())
        [run] = bound["runs"]
        self.database.enqueue_supervisor_actions(max_candidates=160)
        [launch] = self.run_actions({run["run_id"]})
        self.exhaust_actions({launch["id"]})
        with closing(self.database.connect()) as connection:
            connection.execute(
                "UPDATE runs SET version = version + 1, updated_at = ? "
                "WHERE id = ? AND version = 1 AND state = 'queued'",
                (self.database.now(), run["run_id"]),
            )
            connection.commit()

        self.database.enqueue_supervisor_actions(max_candidates=160)

        current = self.current(bound)
        self.assertEqual(
            (current["state"], current["version"]),
            (bound["state"], bound["version"]),
        )
        self.assertEqual(
            [
                (action["subject_version"], action["state"])
                for action in self.run_actions({run["run_id"]})
            ],
            [(1, "exhausted"), (2, "pending")],
        )

    def test_exhausted_launch_sweep_is_bounded_per_discovery(self) -> None:
        first = self.bind_planner_run(self.select())
        second = self.bind_planner_run(
            self.select_other_work_item("PLAN-EXEC-LAUNCH-2")
        )
        run_ids = {item["runs"][-1]["run_id"] for item in (first, second)}
        self.database.enqueue_supervisor_actions(max_candidates=160)
        launches = self.run_actions(run_ids)
        self.assertEqual(len(launches), 2)
        self.exhaust_actions({action["id"] for action in launches})

        self.database.enqueue_supervisor_actions(
            max_candidates=ACTION_DISCOVERY_STREAMS
        )

        self.assertEqual(
            sorted(self.current(item)["state"] for item in (first, second)),
            ["failed", "selected"],
        )
        self.database.enqueue_supervisor_actions(
            max_candidates=ACTION_DISCOVERY_STREAMS
        )
        self.assertEqual(
            [self.current(item)["state"] for item in (first, second)],
            ["failed", "failed"],
        )

    def test_launch_and_advance_failures_share_one_discovery_budget(self) -> None:
        launch_stranded = self.bind_planner_run(self.select())
        advance_stranded = self.select_other_work_item("PLAN-EXEC-ADVANCE-2")
        run_id = launch_stranded["runs"][-1]["run_id"]
        self.database.enqueue_supervisor_actions(max_candidates=160)
        [launch] = self.run_actions({run_id})
        [advance] = self.planning_actions(advance_stranded["id"])
        self.exhaust_actions({launch["id"], advance["id"]})

        self.database.enqueue_supervisor_actions(
            max_candidates=ACTION_DISCOVERY_STREAMS
        )

        self.assertEqual(self.current(launch_stranded)["state"], "failed")
        self.assertEqual(self.current(advance_stranded)["state"], "selected")
        self.database.enqueue_supervisor_actions(
            max_candidates=ACTION_DISCOVERY_STREAMS
        )
        self.assertEqual(self.current(advance_stranded)["state"], "failed")

    def test_launch_failures_partially_consume_the_advance_budget(self) -> None:
        launch_stranded = self.bind_planner_run(self.select())
        advance_stranded = [
            self.select_other_work_item("PLAN-EXEC-ADVANCE-3"),
            self.select_other_work_item("PLAN-EXEC-ADVANCE-4"),
        ]
        run_id = launch_stranded["runs"][-1]["run_id"]
        self.database.enqueue_supervisor_actions(max_candidates=160)
        [launch] = self.run_actions({run_id})
        advances = [
            self.planning_actions(selection["id"])[0] for selection in advance_stranded
        ]
        self.exhaust_actions({launch["id"], *(action["id"] for action in advances)})

        self.database.enqueue_supervisor_actions(
            max_candidates=2 * ACTION_DISCOVERY_STREAMS
        )

        self.assertEqual(self.current(launch_stranded)["state"], "failed")
        self.assertEqual(
            sorted(self.current(selection)["state"] for selection in advance_stranded),
            ["failed", "selected"],
        )
        self.database.enqueue_supervisor_actions(
            max_candidates=ACTION_DISCOVERY_STREAMS
        )
        self.assertEqual(
            [self.current(selection)["state"] for selection in advance_stranded],
            ["failed", "failed"],
        )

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

    def test_exhausted_action_for_an_older_version_leaves_the_director_its_step(
        self,
    ) -> None:
        _director, planned = self.drive_to_planned()
        self.exhaust_current_planning_action(planned)
        changes = self.request_plan_changes(planned, round_number=1)
        self.assertEqual(changes["version"], planned["version"] + 1)

        # The next step is the director's and no run is live, so only the
        # action's version separates this selection from a stranded one.
        self.sweep()

        self.assertEqual(self.current(changes), changes)
        self.assertEqual(
            [action_summary(item) for item in self.planning_actions(changes["id"])],
            [
                (planned["version"], "exhausted", 1, "StorageError"),
                (changes["version"], "pending", 0, None),
            ],
        )

        self.supervisor(coordinator=RecordingCoordinator()).tick(wait=True)

        corrected = self.current(changes)
        self.assertEqual(corrected["state"], "changes_requested")
        self.assertEqual(
            sorted(run["plan_sequence"] for run in corrected["runs"]), [1, 2]
        )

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

    def test_exhausted_action_fails_only_the_selection_it_names(self) -> None:
        first = self.select()
        second = self.select_other_work_item("PLAN-EXEC-2")
        self.assertEqual(first["version"], second["version"])
        self.exhaust_current_planning_action(first)

        # Both selections are at the same version and await the director.
        self.sweep()
        self.sweep()

        self.assertEqual(self.current(first)["state"], "failed")
        self.assertEqual(self.current(second), second)
        self.assertNotIn(
            "exhausted",
            [action["state"] for action in self.planning_actions(second["id"])],
        )

    def bind_planner_run(self, selection: dict[str, object]) -> dict[str, object]:
        PlanningDirector(ControlPlane(self.database)).advance(
            selection["id"], expected_version=selection["version"]
        )
        return self.current(selection)

    def refinement_from_ended_run(
        self, selection: dict[str, object], *, key: str, exit_code: int
    ) -> dict[str, object]:
        _director, run_id, attempt = self.start_planner_attempt(selection)
        self.assertTrue(
            self.submit_needs_refinement(self.gateway(run_id), key=f"refine-{key}")[
                "ok"
            ]
        )
        self.finish_attempt(
            attempt, workspace_name=f"workspace-refine-{key}", exit_code=exit_code
        )
        return self.current(selection)

    def first_plan_from_ended_run(
        self, selection: dict[str, object], *, key: str, exit_code: int
    ) -> dict[str, object]:
        _director, run_id, attempt = self.start_planner_attempt(selection)
        gateway = self.gateway(run_id)
        self.assertTrue(self.submit_readiness(gateway, key=f"readiness-{key}")["ok"])
        self.assertTrue(self.submit_plan(gateway, key=f"plan-{key}", revision=1)["ok"])
        self.finish_attempt(
            attempt, workspace_name=f"workspace-plan-{key}", exit_code=exit_code
        )
        return self.current(selection)

    def selection_on_its_second_plan_sequence(
        self, *, second_plan: bool
    ) -> dict[str, object]:
        _director, planned = self.drive_to_planned()
        changes = self.request_plan_changes(planned, round_number=1)
        _director, run_id, _attempt = self.start_planner_attempt(changes)
        if second_plan:
            self.assertTrue(
                self.submit_plan(self.gateway(run_id), key="second-plan", revision=2)[
                    "ok"
                ]
            )
        ahead = self.current(changes)
        self.assertEqual(sorted(run["plan_sequence"] for run in ahead["runs"]), [1, 2])
        self.assertEqual(len(ahead["plans"]), 2 if second_plan else 1)
        return ahead

    def test_live_run_spares_the_selection_it_is_bound_to(self) -> None:
        # The other selection's planner run has ended.
        other = self.select_other_work_item("PLAN-EXEC-2")
        _director, _run_id, attempt = self.start_planner_attempt(other)
        self.finish_attempt(attempt, workspace_name="workspace-other-ended")
        waiting = self.bind_planner_run(self.select())
        self.assertEqual(waiting["runs"][0]["state"], "queued")
        self.exhaust_current_planning_action(waiting)

        self.sweep()
        self.sweep()

        self.assertEqual(self.current(waiting), waiting)

    def test_live_run_is_the_latest_of_its_own_selection(self) -> None:
        # The other selection is a plan sequence ahead.
        self.selection_on_its_second_plan_sequence(second_plan=False)
        waiting = self.bind_planner_run(self.select_other_work_item("PLAN-EXEC-2"))
        self.assertEqual(
            [(run["plan_sequence"], run["state"]) for run in waiting["runs"]],
            [(1, "queued")],
        )
        self.exhaust_current_planning_action(waiting)

        self.sweep()
        self.sweep()

        self.assertEqual(self.current(waiting), waiting)

    def test_finished_refinement_spares_only_its_own_selection(self) -> None:
        finished = self.refinement_from_ended_run(
            self.select_other_work_item("PLAN-EXEC-2"), key="finished", exit_code=0
        )
        stranded = self.refinement_from_ended_run(
            self.select(), key="stranded", exit_code=1
        )
        self.exhaust_current_planning_action(stranded)

        self.sweep()
        self.sweep()

        self.assertEqual(self.current(stranded)["state"], "failed")
        self.assertEqual(self.current(finished), finished)

    def test_finished_plan_spares_only_its_own_selection(self) -> None:
        _director, finished = self.drive_to_planned()
        stranded = self.first_plan_from_ended_run(
            self.select_other_work_item("PLAN-EXEC-2"), key="stranded", exit_code=1
        )
        self.exhaust_current_planning_action(stranded)

        self.sweep()
        self.sweep()

        self.assertEqual(self.current(stranded)["state"], "failed")
        self.assertEqual(self.current(finished), finished)

    def test_finished_plan_is_the_newest_of_its_own_selection(self) -> None:
        # The other selection already has a second plan.
        self.selection_on_its_second_plan_sequence(second_plan=True)
        waiting = self.first_plan_from_ended_run(
            self.select_other_work_item("PLAN-EXEC-2"), key="waiting", exit_code=0
        )
        self.assertEqual(
            waiting["responsibility"]["next_action"], "disposition_current_plan"
        )
        self.exhaust_current_planning_action(waiting)

        self.sweep()
        self.sweep()

        self.assertEqual(self.current(waiting), waiting)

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
        # Discovery also queues the bound run's own actions and any other
        # selection's, in no fixed order relative to this one; claim past them.
        claimed: dict[str, object] = {"planning_selection_id": None}
        while claimed is not None and (
            claimed["planning_selection_id"] != selection["id"]
        ):
            claimed = self.database.claim_supervisor_action(
                owner_id="failing-supervisor", lease_seconds=60
            )
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["kind"], "planning.advance")
        self.assertEqual(claimed["subject_version"], selection["version"])
        return self.database.fail_supervisor_action(
            claimed["id"],
            owner_id="failing-supervisor",
            expected_version=claimed["version"],
            error_code="StorageError",
            retryable=False,
        )

    EXHAUSTED = "planning.advance supervisor action was exhausted"

    def sweep(self) -> None:
        self.database.enqueue_supervisor_actions(max_candidates=160)

    def test_exhausted_action_fails_a_selection_only_the_director_could_advance(
        self,
    ) -> None:
        def no_planner_run() -> dict[str, object]:
            return self.select()

        def planner_ended_without_readiness() -> dict[str, object]:
            selection = self.select()
            _director, _run_id, attempt = self.start_planner_attempt(selection)
            self.finish_attempt(attempt, workspace_name="workspace-no-readiness")
            return self.current(selection)

        def planner_cancelled_before_readiness() -> dict[str, object]:
            selection = self.select()
            PlanningDirector(ControlPlane(self.database)).advance(
                selection["id"], expected_version=selection["version"]
            )
            [run] = self.current(selection)["runs"]
            self.database.request_run_cancellation(
                run["run_id"],
                requested_by=self.operator["id"],
                expected_run_version=1,
                reason="The planner could not be launched.",
            )
            return self.current(selection)

        def planner_failed_after_refinement() -> dict[str, object]:
            selection = self.select()
            _director, run_id, attempt = self.start_planner_attempt(selection)
            self.submit_needs_refinement(self.gateway(run_id), key="refine-sweep")
            self.finish_attempt(
                attempt, workspace_name="workspace-refine-failed", exit_code=1
            )
            return self.current(selection)

        def planner_cancelled_after_refinement() -> dict[str, object]:
            selection = self.select()
            _director, run_id, attempt = self.start_planner_attempt(selection)
            self.submit_needs_refinement(self.gateway(run_id), key="refine-sweep")
            self.cancel_attempt(
                run_id, attempt, workspace_name="workspace-refine-cancelled"
            )
            return self.current(selection)

        def planner_ended_without_plan() -> dict[str, object]:
            selection = self.select()
            _director, run_id, attempt = self.start_planner_attempt(selection)
            self.submit_readiness(self.gateway(run_id), key="ready-sweep")
            self.finish_attempt(attempt, workspace_name="workspace-no-plan")
            return self.current(selection)

        def planner_failed_after_plan() -> dict[str, object]:
            selection = self.select()
            _director, run_id, attempt = self.start_planner_attempt(selection)
            gateway = self.gateway(run_id)
            self.submit_readiness(gateway, key="readiness-sweep")
            self.submit_plan(gateway, key="plan-sweep", revision=1)
            self.finish_attempt(
                attempt, workspace_name="workspace-plan-failed", exit_code=1
            )
            return self.current(selection)

        def planner_cancelled_after_plan() -> dict[str, object]:
            selection = self.select()
            _director, run_id, attempt = self.start_planner_attempt(selection)
            gateway = self.gateway(run_id)
            self.submit_readiness(gateway, key="readiness-sweep")
            self.submit_plan(gateway, key="plan-sweep", revision=1)
            self.cancel_attempt(
                run_id, attempt, workspace_name="workspace-plan-cancelled"
            )
            return self.current(selection)

        def changes_without_a_correction_run() -> dict[str, object]:
            return self.request_plan_changes(self.drive_to_planned()[1], round_number=1)

        def correction_run_ended_without_plan() -> dict[str, object]:
            changes = changes_without_a_correction_run()
            _director, _run_id, attempt = self.start_planner_attempt(changes)
            self.finish_attempt(attempt, workspace_name="workspace-no-correction")
            return self.current(changes)

        def correction_planner_failed_after_plan() -> dict[str, object]:
            changes = changes_without_a_correction_run()
            _director, run_id, attempt = self.start_planner_attempt(changes)
            self.submit_plan(self.gateway(run_id), key="corrected-sweep", revision=2)
            self.finish_attempt(
                attempt, workspace_name="workspace-correction-failed", exit_code=1
            )
            return self.current(changes)

        for state, build in (
            ("selected", no_planner_run),
            ("selected", planner_ended_without_readiness),
            ("selected", planner_cancelled_before_readiness),
            ("needs_refinement", planner_failed_after_refinement),
            ("needs_refinement", planner_cancelled_after_refinement),
            ("ready", planner_ended_without_plan),
            ("planned", planner_failed_after_plan),
            ("planned", planner_cancelled_after_plan),
            ("planned", correction_planner_failed_after_plan),
            ("changes_requested", changes_without_a_correction_run),
            ("changes_requested", correction_run_ended_without_plan),
        ):
            with self.subTest(state=state, situation=build.__name__):
                self.setUp()
                selection = build()
                self.assertEqual(selection["state"], state)
                exhausted = self.exhaust_current_planning_action(selection)
                self.assertEqual(exhausted["state"], "exhausted")

                self.sweep()

                self.assert_failed_without_run(
                    selection,
                    from_state=state,
                    version=selection["version"] + 1,
                    metadata={
                        "reason": self.EXHAUSTED,
                        "run_id": None,
                        "action_id": exhausted["id"],
                        "error_code": "StorageError",
                    },
                )

    def test_exhausted_actions_never_end_a_selection_its_planner_can_still_finish(
        self,
    ) -> None:
        selected = self.select()
        _director, run_id, attempt = self.start_planner_attempt(selected)
        gateway = self.gateway(run_id)

        def exhaust_and_sweep(expected_state: str) -> dict[str, object]:
            waiting = self.current(selected)
            self.assertEqual(waiting["state"], expected_state)
            exhausted = self.exhaust_current_planning_action(waiting)
            self.assertEqual(exhausted["state"], "exhausted")
            self.sweep()
            self.sweep()
            self.assertEqual(self.current(selected), waiting)
            return waiting

        # The planner run is live at every step until it finishes.
        exhaust_and_sweep("selected")
        self.assertTrue(self.submit_readiness(gateway, key="late-readiness")["ok"])
        exhaust_and_sweep("ready")
        self.assertTrue(self.submit_plan(gateway, key="late-plan", revision=1)["ok"])
        exhaust_and_sweep("planned")
        self.finish_attempt(attempt, workspace_name="workspace-late-plan")
        # The plan now waits on its disposition owner, not on the director.
        self.sweep()
        awaiting = self.current(selected)
        self.assertEqual(awaiting["state"], "planned")
        self.assertEqual(
            awaiting["responsibility"]["next_action"], "disposition_current_plan"
        )
        self.assertEqual(self.approve(awaiting)["state"], "approved")
        self.assertEqual(
            [
                action_summary(item)[:2]
                for item in self.planning_actions(selected["id"])
            ],
            [(2, "exhausted"), (3, "exhausted"), (4, "exhausted")],
        )

    def test_exhausted_action_leaves_a_refinement_with_its_planner_or_selector(
        self,
    ) -> None:
        selected = self.select()
        _director, run_id, attempt = self.start_planner_attempt(selected)
        self.submit_needs_refinement(self.gateway(run_id), key="refine-live")
        refinement = self.current(selected)
        self.assertEqual(refinement["state"], "needs_refinement")
        self.exhaust_current_planning_action(refinement)

        self.sweep()

        # The run that wrote the assessment is still live.
        self.assertEqual(self.current(selected), refinement)

        self.finish_attempt(attempt, workspace_name="workspace-refine-live")
        self.sweep()

        # It finished, so the refinement is its selector's to act on.
        returned = self.current(selected)
        self.assertEqual(
            (returned["state"], returned["version"]),
            ("needs_refinement", refinement["version"]),
        )
        self.assertEqual(
            returned["responsibility"],
            {
                "kind": "selector",
                "subject": "operator",
                "next_action": "refine_work_item",
            },
        )

    def test_exhausted_action_spares_a_run_in_every_live_state(self) -> None:
        for state in ("queued", "preparing", "running", "waiting_for_input", "paused"):
            with self.subTest(state=state):
                self.setUp()
                selected = self.select()
                PlanningDirector(ControlPlane(self.database)).advance(
                    selected["id"], expected_version=selected["version"]
                )
                bound = self.current(selected)
                self.exhaust_current_planning_action(bound)
                # The sweep reads only the run's stored state. A planner cannot
                # ask for input or hold a provider grant, so the state is
                # written directly, as the director's own wait test does.
                with closing(self.database.connect()) as connection:
                    connection.execute(
                        "UPDATE runs SET state = ? WHERE id = ?",
                        (state, bound["runs"][0]["run_id"]),
                    )
                    connection.commit()
                waiting = self.current(selected)
                self.assertEqual(waiting["runs"][0]["state"], state)

                self.sweep()

                self.assertEqual(self.current(selected), waiting)

    def test_exhausted_action_spares_a_live_correction_run(self) -> None:
        changes = self.request_plan_changes(self.drive_to_planned()[1], round_number=1)
        _director, run_id, _attempt = self.start_planner_attempt(changes)
        correcting = self.current(changes)
        self.assertEqual([run["plan_sequence"] for run in correcting["runs"]], [1, 2])
        self.exhaust_current_planning_action(correcting)

        self.sweep()

        self.assertEqual(self.current(changes), correcting)
        self.assertTrue(
            self.submit_plan(self.gateway(run_id), key="corrected", revision=2)["ok"]
        )
        self.assertEqual(self.current(changes)["state"], "planned")

    def test_spared_selection_fails_once_its_planner_run_ends_without_the_artifact(
        self,
    ) -> None:
        def ends_without_readiness() -> tuple[
            dict[str, object], dict[str, object], int
        ]:
            selection = self.select()
            _director, _run_id, attempt = self.start_planner_attempt(selection)
            return self.current(selection), attempt, 0

        def fails_after_refinement() -> tuple[
            dict[str, object], dict[str, object], int
        ]:
            selection = self.select()
            _director, run_id, attempt = self.start_planner_attempt(selection)
            self.submit_needs_refinement(self.gateway(run_id), key="refine-then-fail")
            return self.current(selection), attempt, 1

        def fails_after_plan() -> tuple[dict[str, object], dict[str, object], int]:
            selection = self.select()
            _director, run_id, attempt = self.start_planner_attempt(selection)
            gateway = self.gateway(run_id)
            self.submit_readiness(gateway, key="readiness-then-fail")
            self.submit_plan(gateway, key="plan-then-fail", revision=1)
            return self.current(selection), attempt, 1

        for build in (ends_without_readiness, fails_after_refinement, fails_after_plan):
            with self.subTest(situation=build.__name__):
                self.setUp()
                waiting, attempt, exit_code = build()
                exhausted = self.exhaust_current_planning_action(waiting)
                self.sweep()
                self.assertEqual(self.current(waiting), waiting)

                self.finish_attempt(
                    attempt, workspace_name="workspace-ended", exit_code=exit_code
                )
                self.sweep()

                self.assert_failed_without_run(
                    waiting,
                    from_state=waiting["state"],
                    version=waiting["version"] + 1,
                    metadata={
                        "reason": self.EXHAUSTED,
                        "run_id": None,
                        "action_id": exhausted["id"],
                        "error_code": "StorageError",
                    },
                )


class LegacySelectionTests(PlanningExecutionFixture):
    """M20A selections that were in flight when schema 58 arrived."""

    def migrate(
        self, final_state: str, *, plan_by_second_run: bool = False
    ) -> tuple[Database, dict[str, str]]:
        path = self.root / f"schema-v57-{final_state}.db"
        legacy = build_schema_57_planning_database(
            path, final_state=final_state, plan_by_second_run=plan_by_second_run
        )
        migrated = Database(path)
        self.assertEqual(migrated.initialize()["schema_version"], 59)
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

    def finish_legacy_planner_run(
        self,
        database: Database,
        legacy: dict[str, str],
        *,
        exit_code: int = 0,
        plan_author: bool = False,
        cancelled: bool = False,
    ) -> None:
        """End an M20A planner run through the current writers.

        The run is the one that wrote the readiness assessment, or with
        `plan_author` the one that wrote the plan; they differ only when the
        fixture gave the plan a second run. With `cancelled` the operator asks
        for the run to stop before its attempt ends, so it ends cancelled
        whatever the exit code.
        """

        run_id = legacy["plan_run_id" if plan_author else "run_id"]
        attempt_id = legacy["plan_attempt_id" if plan_author else "attempt_id"]
        if cancelled:
            database.request_run_cancellation(
                run_id,
                requested_by=legacy["operator_id"],
                expected_run_version=database.get_run(run_id)["version"],
                reason="operator stopped the M20A planner",
            )
        workspace = self.root / f"legacy-workspace-{attempt_id}"
        workspace.mkdir()
        (workspace / "README.md").write_text("unchanged\n", encoding="utf-8")
        self.results.stage(attempt_id, workspace, LEGACY_SOURCE_REVISION)
        captured = self.results.capture(attempt_id, workspace)
        database.record_attempt_result(attempt_id, captured.manifest)
        database.complete_run_attempt(
            attempt_id,
            owner_id="legacy-planning-test",
            expected_attempt_version=database.get_run_attempt(attempt_id)["version"],
            exit_code=exit_code,
            image_id="legacy-planner@sha256:abc",
        )
        self.assertEqual(
            database.get_run(run_id)["state"],
            "cancelled" if cancelled else "failed" if exit_code else "succeeded",
        )

    def legacy_planning_actions(self, database: Database) -> list[tuple[object, ...]]:
        return sorted(
            (action["subject_version"], action["state"])
            for action in database.list_supervisor_actions()
            if action["kind"] == "planning.advance"
        )

    def exhaust_planning_action(
        self, database: Database, selection: dict[str, object]
    ) -> None:
        database.enqueue_supervisor_actions(max_candidates=160)
        claimed: dict[str, object] = {"kind": None}
        while claimed is not None and claimed["kind"] != "planning.advance":
            claimed = database.claim_supervisor_action(
                owner_id="failing-supervisor", lease_seconds=60
            )
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["subject_version"], selection["version"])
        database.fail_supervisor_action(
            claimed["id"],
            owner_id="failing-supervisor",
            expected_version=claimed["version"],
            error_code="StorageError",
            retryable=False,
        )

    def disposition_legacy_plan(
        self, database: Database, legacy: dict[str, str], *, decision: str
    ) -> dict[str, object]:
        planned = database.get_work_planning_selection(legacy["selection_id"])
        database.record_work_plan_disposition(
            planned["id"],
            plan_id=planned["current_plan"]["id"],
            plan_sha256=planned["current_plan"]["content_sha256"],
            disposition=WorkPlanDisposition.from_mapping(
                {
                    "schema_version": 1,
                    "decision": decision,
                    "summary": "The migrated plan received its disposition.",
                    "details": (
                        ["Tighten the excluded scope."]
                        if decision == "changes_requested"
                        else []
                    ),
                }
            ),
            expected_selection_version=planned["version"],
            recorded_by=legacy["operator_id"],
        )
        return database.get_work_planning_selection(legacy["selection_id"])

    def test_finished_legacy_plan_is_approved_whichever_side_acts_first(self) -> None:
        # Each returns the states it leaves the selection's actions in. The
        # director owes a finished plan nothing, so its action is complete
        # rather than left to be retried on every tick.
        def supervisor_first(database: Database) -> list[str]:
            supervisor = self.legacy_supervisor(database)
            for _tick in range(3):
                supervisor.tick(wait=True)
            return ["succeeded"]

        def supervisor_exhausted_first(database: Database) -> list[str]:
            self.exhaust_planning_action(
                database, database.get_work_planning_selection(legacy["selection_id"])
            )
            database.enqueue_supervisor_actions(max_candidates=160)
            database.enqueue_supervisor_actions(max_candidates=160)
            return ["exhausted"]

        def human_first(database: Database) -> list[str]:
            return []

        for order in (supervisor_first, supervisor_exhausted_first, human_first):
            with self.subTest(order=order.__name__):
                self.setUp()
                database, legacy = self.migrate("planned")
                self.finish_legacy_planner_run(database, legacy)
                before = database.get_work_planning_selection(legacy["selection_id"])
                self.assertEqual(before["runs"], [])
                self.assertEqual(
                    before["responsibility"],
                    {
                        "kind": "plan_disposition_owner",
                        "subject": "project_plan_disposition_authority",
                        "next_action": "disposition_current_plan",
                    },
                )

                action_states = order(database)

                self.assertEqual(
                    database.get_work_planning_selection(legacy["selection_id"]),
                    before,
                )
                self.assertEqual(
                    self.legacy_planning_actions(database),
                    [(before["version"], state) for state in action_states],
                )
                approved = self.disposition_legacy_plan(
                    database, legacy, decision="approved"
                )
                self.assertEqual(approved["state"], "approved")
                self.assertTrue(approved["approval_effective"])

    def test_requesting_changes_on_a_finished_legacy_plan_ends_the_selection(
        self,
    ) -> None:
        database, legacy = self.migrate("planned")
        self.finish_legacy_planner_run(database, legacy)
        changes = self.disposition_legacy_plan(
            database, legacy, decision="changes_requested"
        )
        self.assertEqual(changes["state"], "changes_requested")
        supervisor = self.legacy_supervisor(database)

        for _tick in range(3):
            supervisor.tick(wait=True)

        # A correction is bound to the run that wrote the plan it corrects.
        failed = database.get_work_planning_selection(legacy["selection_id"])
        self.assertEqual(
            (failed["state"], failed["version"]), ("failed", changes["version"] + 1)
        )
        self.assertEqual(
            failed["events"][-1]["metadata"],
            {
                "reason": (
                    "work-planning selection has no bound planner run for "
                    "plan sequence 1; it was admitted before pinned planner "
                    "execution and is recovered only by a materially new selection"
                ),
                "run_id": None,
            },
        )
        self.assertEqual(failed["runs"], [])

    def test_finished_legacy_refinement_stays_with_its_selector(self) -> None:
        def supervisor_ticks(database: Database) -> str:
            supervisor = self.legacy_supervisor(database)
            for _tick in range(3):
                supervisor.tick(wait=True)
            return "succeeded"

        def action_is_exhausted(database: Database) -> str:
            self.exhaust_planning_action(
                database, database.get_work_planning_selection(legacy["selection_id"])
            )
            database.enqueue_supervisor_actions(max_candidates=160)
            database.enqueue_supervisor_actions(max_candidates=160)
            return "exhausted"

        for situation in (supervisor_ticks, action_is_exhausted):
            with self.subTest(situation=situation.__name__):
                self.setUp()
                database, legacy = self.migrate("needs_refinement")
                self.finish_legacy_planner_run(database, legacy)
                before = database.get_work_planning_selection(legacy["selection_id"])
                self.assertEqual(
                    before["responsibility"],
                    {
                        "kind": "selector",
                        "subject": "legacy-operator",
                        "next_action": "refine_work_item",
                    },
                )

                action_state = situation(database)

                self.assertEqual(
                    database.get_work_planning_selection(legacy["selection_id"]),
                    before,
                )
                self.assertEqual(
                    self.legacy_planning_actions(database),
                    [(before["version"], action_state)],
                )

    def test_legacy_plan_is_judged_by_the_run_that_wrote_the_plan(self) -> None:
        # Schema 57 let a second planner run write the plan. Whether the plan
        # waits on its disposition owner is that run's outcome, not the outcome
        # of the run that wrote the readiness assessment.
        for plan_run_succeeded in (True, False):
            with self.subTest(plan_run_succeeded=plan_run_succeeded):
                self.setUp()
                database, legacy = self.migrate("planned", plan_by_second_run=True)
                self.assertNotEqual(legacy["plan_run_id"], legacy["run_id"])
                self.finish_legacy_planner_run(
                    database, legacy, plan_author=plan_run_succeeded
                )
                before = database.get_work_planning_selection(legacy["selection_id"])
                self.assertEqual(
                    (
                        before["readiness"]["author_run_id"],
                        before["current_plan"]["author_run_id"],
                    ),
                    (legacy["run_id"], legacy["plan_run_id"]),
                )
                supervisor = self.legacy_supervisor(database)

                for _tick in range(3):
                    supervisor.tick(wait=True)

                after = database.get_work_planning_selection(legacy["selection_id"])
                if plan_run_succeeded:
                    self.assertEqual(after, before)
                else:
                    self.assertEqual(
                        (after["state"], after["version"]),
                        ("failed", before["version"] + 1),
                    )

    def test_unbound_in_flight_selection_fails_with_a_named_reason(self) -> None:
        # The M20A planner run is still live in each of these: the director
        # does not wait on a run that was never bound to the selection.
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
                            "pinned planner execution and is recovered only by a "
                            "materially new selection"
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

    def test_legacy_selection_fails_however_its_unbound_planner_run_ended(
        self,
    ) -> None:
        # Only a refinement or plan whose M20A run succeeded is left for its
        # person. A failed or cancelled run leaves nothing to wait for, and a
        # selection that is ready or has changes requested needs a bound run
        # either way.
        for final_state, ending in (
            ("needs_refinement", "failed"),
            ("needs_refinement", "cancelled"),
            ("planned", "failed"),
            ("planned", "cancelled"),
            ("ready", "succeeded"),
            ("ready", "failed"),
            ("changes_requested", "succeeded"),
            ("changes_requested", "failed"),
        ):
            with self.subTest(final_state=final_state, m20a_run=ending):
                self.setUp()
                database, legacy = self.migrate(final_state)
                self.finish_legacy_planner_run(
                    database,
                    legacy,
                    exit_code=0 if ending == "succeeded" else 143,
                    cancelled=ending == "cancelled",
                )
                before = database.get_work_planning_selection(legacy["selection_id"])
                self.assertEqual(before["state"], final_state)
                supervisor = self.legacy_supervisor(database)

                for _tick in range(3):
                    supervisor.tick(wait=True)

                failed = database.get_work_planning_selection(legacy["selection_id"])
                self.assertEqual(
                    (failed["state"], failed["version"]),
                    ("failed", before["version"] + 1),
                )
                self.assertEqual(
                    failed["events"][-1]["metadata"],
                    {
                        "reason": (
                            "work-planning selection has no bound planner run for "
                            "plan sequence 1; it was admitted before pinned "
                            "planner execution and is recovered only by a "
                            "materially new selection"
                        ),
                        "run_id": None,
                    },
                )
                self.assertEqual(failed["runs"], [])

    def test_selected_legacy_selection_is_refused_its_planner_run(self) -> None:
        # Nothing was written for it yet, so the director asks for a bound
        # planner run as it would for a new selection. The profile version the
        # selection pins was stored at schema 57, which had no planning
        # submission capability, so admission refuses the run.
        for ending in ("still_live", "succeeded", "failed"):
            with self.subTest(m20a_run=ending):
                self.setUp()
                database, legacy = self.migrate("selected")
                if ending != "still_live":
                    self.finish_legacy_planner_run(
                        database, legacy, exit_code=0 if ending == "succeeded" else 1
                    )
                supervisor = self.legacy_supervisor(database)

                for _tick in range(3):
                    supervisor.tick(wait=True)

                failed = database.get_work_planning_selection(legacy["selection_id"])
                self.assertEqual((failed["state"], failed["version"]), ("failed", 2))
                self.assertEqual(
                    failed["events"][-1]["metadata"],
                    {
                        "reason": (
                            "planner run could not be admitted: work-planning "
                            "profile lacks its read-only gateway contract"
                        ),
                        "run_id": None,
                    },
                )
                self.assertEqual(failed["runs"], [])
                self.assertEqual(
                    failed["responsibility"],
                    {
                        "kind": "selector",
                        "subject": "legacy-operator",
                        "next_action": "inspect_failure",
                    },
                )
                self.assertEqual(
                    self.legacy_planning_actions(database), [(1, "succeeded")]
                )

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


class PlanningSupervisorSeamTests(PlanningExecutionFixture):
    """The supervisor drives the director at every version of a selection."""

    POLL = 0.05

    def start_attempt(self, run_id: str) -> dict[str, object]:
        preparing = self.database.begin_run_attempt(
            run_id,
            runtime_adapter="command",
            owner_id="planning-director",
            expected_run_version=self.database.get_run(run_id)["version"],
        )
        return self.database.start_run_attempt(
            preparing["id"],
            owner_id="planning-director",
            expected_attempt_version=preparing["version"],
            expected_run_version=preparing["run_version"],
            source_revision=self.SOURCE_REVISION,
            container_id="planner-container",
            container_name="planner",
            image_id="planner@sha256:abc",
        )

    def tick(self, supervisor: Supervisor, *, times: int) -> None:
        """Tick, pausing just long enough for a deferred action to come due."""

        for _tick in range(times):
            supervisor.tick(wait=True)
            time.sleep(self.POLL + 0.01)

    def assert_failed_by_run(
        self, selection: dict[str, object], *, from_state: str, reason: str, run_id: str
    ) -> None:
        failed = self.current(selection)
        self.assertEqual(
            (failed["state"], failed["version"]),
            ("failed", selection["version"] + 1),
        )
        event = failed["events"][-1]
        self.assertEqual(
            (event["kind"], event["from_state"], event["to_state"]),
            ("work_planning.failed", from_state, "failed"),
        )
        self.assertEqual(event["metadata"], {"reason": reason, "run_id": run_id})
        self.assertEqual(event["actor_run_id"], run_id)
        self.assertEqual(failed["responsibility"], SELECTOR_MUST_INSPECT)

    def test_supervisor_launches_the_planner_and_waits_without_spending_retries(
        self,
    ) -> None:
        selected = self.select()
        coordinator = RecordingCoordinator()
        supervisor = self.supervisor(coordinator=coordinator, poll_interval=self.POLL)

        supervisor.tick(wait=True)

        bound = self.current(selected)
        self.assertEqual((bound["state"], bound["version"]), ("selected", 2))
        [run] = bound["runs"]
        self.assertEqual(run["state"], "queued")

        self.tick(supervisor, times=8)

        # The bound run was handed to the runtime exactly once.
        self.assertEqual(coordinator.executed, [run["run_id"]])
        first, waiting = self.planning_actions(selected["id"])
        self.assertEqual(action_summary(first), (1, "succeeded", 1, None))
        self.assertEqual(action_summary(waiting), (2, "pending", 0, None))
        # Every wait is one claim and one deferral. The action has been taken up
        # more often than its retry budget allows without spending any of it.
        self.assertGreater(waiting["version"], 1 + 2 * waiting["max_attempts"])
        self.assertEqual(self.current(selected), bound)

    def test_supervisor_notices_a_planner_run_that_ends_without_its_artifact(
        self,
    ) -> None:
        selected = self.select()
        supervisor = self.supervisor(
            coordinator=RecordingCoordinator(), poll_interval=self.POLL
        )
        self.tick(supervisor, times=4)
        bound = self.current(selected)
        run_id = bound["runs"][0]["run_id"]
        self.assertEqual(
            action_summary(self.planning_actions(selected["id"])[-1]),
            (2, "pending", 0, None),
        )

        self.finish_attempt(
            self.start_attempt(run_id), workspace_name="workspace-no-artifact"
        )
        self.tick(supervisor, times=3)

        self.assert_failed_by_run(
            bound,
            from_state="selected",
            reason=(
                f"planner run {run_id} succeeded without a work-readiness assessment"
            ),
            run_id=run_id,
        )
        self.assertEqual(
            [action_summary(item) for item in self.planning_actions(selected["id"])],
            [(1, "succeeded", 1, None), (2, "succeeded", 1, None)],
        )

    def test_supervisor_fails_a_ready_selection_whose_planner_wrote_no_plan(
        self,
    ) -> None:
        selected = self.select()
        _director, run_id, attempt = self.start_planner_attempt(selected)
        self.submit_readiness(self.gateway(run_id), key="ready-without-plan")
        self.finish_attempt(attempt, workspace_name="workspace-ready-no-plan")
        ready = self.current(selected)
        self.assertEqual((ready["state"], ready["version"]), ("ready", 3))
        supervisor = self.supervisor(coordinator=RecordingCoordinator())

        supervisor.tick(wait=True)

        self.assert_failed_by_run(
            ready,
            from_state="ready",
            reason=f"planner run {run_id} succeeded without a work plan",
            run_id=run_id,
        )
        self.assertEqual(
            [action_summary(item) for item in self.planning_actions(selected["id"])],
            [(3, "succeeded", 1, None)],
        )

    def test_supervisor_fails_a_refinement_whose_planner_run_then_failed(
        self,
    ) -> None:
        selected = self.select()
        _director, run_id, attempt = self.start_planner_attempt(selected)
        self.submit_needs_refinement(self.gateway(run_id), key="refine-then-fail")
        self.finish_attempt(
            attempt, workspace_name="workspace-refine-failed", exit_code=1
        )
        refinement = self.current(selected)
        self.assertEqual(
            (refinement["state"], refinement["version"]), ("needs_refinement", 3)
        )
        supervisor = self.supervisor(coordinator=RecordingCoordinator())

        supervisor.tick(wait=True)

        self.assert_failed_by_run(
            refinement,
            from_state="needs_refinement",
            reason=(
                f"planner run {run_id} ended in state failed after submitting "
                "its work-readiness assessment"
            ),
            run_id=run_id,
        )

    def test_supervisor_returns_a_completed_refinement_to_its_selector(self) -> None:
        selected = self.select()
        _director, run_id, attempt = self.start_planner_attempt(selected)
        self.submit_needs_refinement(self.gateway(run_id), key="refine-and-finish")
        self.finish_attempt(attempt, workspace_name="workspace-refine-finished")
        refinement = self.current(selected)
        supervisor = self.supervisor(coordinator=RecordingCoordinator())

        supervisor.tick(wait=True)
        supervisor.tick(wait=True)

        self.assertEqual(self.current(selected), refinement)
        self.assertEqual(
            [action_summary(item) for item in self.planning_actions(selected["id"])],
            [(3, "succeeded", 1, None)],
        )
        self.assertEqual(
            refinement["responsibility"],
            {
                "kind": "selector",
                "subject": "operator",
                "next_action": "refine_work_item",
            },
        )

    def test_supervisor_starts_the_correction_run_after_requested_changes(
        self,
    ) -> None:
        _director, planned = self.drive_to_planned()
        changes = self.request_plan_changes(planned, round_number=1)
        coordinator = RecordingCoordinator()
        supervisor = self.supervisor(coordinator=coordinator, poll_interval=self.POLL)

        self.tick(supervisor, times=4)

        correcting = self.current(changes)
        self.assertEqual(
            (correcting["state"], correcting["version"]),
            ("changes_requested", changes["version"] + 1),
        )
        self.assertEqual([run["plan_sequence"] for run in correcting["runs"]], [1, 2])
        correction = correcting["runs"][1]
        self.assertEqual(
            (correction["feedback_plan_id"], correction["feedback_disposition_id"]),
            (changes["current_plan"]["id"], changes["current_disposition"]["id"]),
        )
        self.assertEqual(coordinator.executed, [correction["run_id"]])
        self.assertEqual(
            [action_summary(item) for item in self.planning_actions(changes["id"])],
            [
                (changes["version"], "succeeded", 1, None),
                (changes["version"] + 1, "pending", 0, None),
            ],
        )

    def test_planning_discovery_takes_one_bounded_batch_oldest_first(self) -> None:
        selections = [
            self.select(),
            self.select_other_work_item("PLAN-EXEC-2"),
            self.select_other_work_item("PLAN-EXEC-3"),
        ]

        discovered = [
            [
                action["planning_selection_id"]
                for action in self.database.enqueue_supervisor_actions(
                    max_candidates=ACTION_DISCOVERY_STREAMS
                )
                if action["kind"] == "planning.advance"
            ]
            for _call in range(4)
        ]

        self.assertEqual(
            discovered,
            [[selection["id"]] for selection in selections] + [[]],
        )

    def test_planning_shares_the_discovery_budget_as_an_eighth_stream(self) -> None:
        first = self.select()
        self.select_other_work_item("PLAN-EXEC-2")

        # Each of the eight streams must be able to take one candidate.
        with self.assertRaisesRegex(
            ValidationError, "max_candidates must be between 8 and 1024"
        ):
            self.database.enqueue_supervisor_actions(max_candidates=7)
        # Fifteen candidates over eight streams leave planning exactly one.
        discovered = [
            action["planning_selection_id"]
            for action in self.database.enqueue_supervisor_actions(max_candidates=15)
            if action["kind"] == "planning.advance"
        ]

        self.assertEqual(discovered, [first["id"]])

    def test_action_overtaken_by_another_director_is_completed_not_failed(
        self,
    ) -> None:
        selected = self.select()
        supervisor = self.supervisor(coordinator=RecordingCoordinator())
        admit = self.database.create_run

        def lose_the_race(**arguments: object) -> dict[str, object]:
            # Another director admits the planner run first; this director's
            # own admission then meets storage's real refusal.
            admit(**arguments)
            return admit(**arguments)

        with mock.patch.object(self.database, "create_run", side_effect=lose_the_race):
            supervisor.tick(wait=True)

        current = self.current(selected)
        self.assertEqual((current["state"], current["version"]), ("selected", 2))
        self.assertEqual(len(current["runs"]), 1)
        self.assertEqual(
            [action_summary(item) for item in self.planning_actions(selected["id"])],
            [(1, "succeeded", 1, None)],
        )

    def test_storage_fault_while_advancing_is_retried_not_completed(self) -> None:
        selected = self.select()
        supervisor = self.supervisor(coordinator=RecordingCoordinator())

        with mock.patch.object(
            self.database, "create_run", side_effect=StorageError("disk I/O error")
        ):
            supervisor.tick(wait=True)

        [action] = self.planning_actions(selected["id"])
        self.assertEqual(action_summary(action), (1, "pending", 1, "StorageError"))
        self.assertGreater(action["available_at"], self.database.now())
        self.assertEqual(self.current(selected), selected)

        with mock.patch.object(self.database, "now", return_value=self.clock(900)):
            supervisor.tick(wait=True)

        retried = self.current(selected)
        self.assertEqual((retried["state"], retried["version"]), ("selected", 2))
        self.assertEqual(len(retried["runs"]), 1)
        [action] = self.planning_actions(selected["id"])[:1]
        self.assertEqual(action_summary(action)[:3], (1, "succeeded", 2))

    def reach_in_flight(self, state: str) -> dict[str, object]:
        selected = self.select()
        if state == "selected":
            return selected
        _director, run_id, attempt = self.start_planner_attempt(selected)
        gateway = self.gateway(run_id)
        if state == "needs_refinement":
            self.assertTrue(
                self.submit_needs_refinement(gateway, key="readiness-fault")["ok"]
            )
            return self.current(selected)
        self.assertTrue(self.submit_readiness(gateway, key="readiness-fault")["ok"])
        if state == "ready":
            return self.current(selected)
        self.assertTrue(self.submit_plan(gateway, key="plan-fault", revision=1)["ok"])
        if state == "planned":
            return self.current(selected)
        self.finish_attempt(attempt, workspace_name="workspace-initial")
        return self.request_plan_changes(self.current(selected), round_number=1)

    def test_storage_fault_while_advancing_is_retried_in_every_in_flight_state(
        self,
    ) -> None:
        for state in (
            "selected",
            "needs_refinement",
            "ready",
            "planned",
            "changes_requested",
        ):
            with self.subTest(state=state):
                self.setUp()
                selection = self.reach_in_flight(state)
                self.assertEqual(selection["state"], state)
                supervisor = self.supervisor(coordinator=RecordingCoordinator())

                with mock.patch.object(
                    PlanningDirector,
                    "advance",
                    side_effect=StorageError("disk I/O error"),
                ):
                    supervisor.tick(wait=True)

                # A completed action is never rediscovered at the same version,
                # so calling this one obsolete would stall the selection.
                action = self.planning_actions(selection["id"])[-1]
                self.assertEqual(
                    action_summary(action),
                    (selection["version"], "pending", 1, "StorageError"),
                )
                self.assertGreater(action["available_at"], self.database.now())
                self.assertEqual(self.current(selection), selection)

    def test_failed_sweep_write_leaves_the_selection_for_the_next_discovery(
        self,
    ) -> None:
        selected = self.select()
        self.database.enqueue_supervisor_actions(max_candidates=160)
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

        for fragment in (
            "UPDATE work_planning_selections SET state = 'failed'",
            "INSERT INTO work_planning_events",
        ):
            with (
                self.subTest(fragment=fragment),
                mock.patch.object(
                    self.database,
                    "_connection",
                    new=lambda connection=None, fragment=fragment: fail_after_statement(
                        self.database, fragment
                    ),
                ),
                self.assertRaisesRegex(RuntimeError, "injected failure"),
            ):
                self.database.enqueue_supervisor_actions(max_candidates=160)
            self.assertEqual(self.current(selected), selected)

        self.database.enqueue_supervisor_actions(max_candidates=160)

        self.assertEqual(self.current(selected)["state"], "failed")


class PlanningDirectorWaitTests(PlanningExecutionFixture):
    """The director acts only on a run that has really ended."""

    def test_director_waits_while_its_run_is_in_any_live_state(self) -> None:
        for state in ("queued", "preparing", "running", "waiting_for_input", "paused"):
            with self.subTest(state=state):
                self.setUp()
                selected = self.select()
                director = PlanningDirector(ControlPlane(self.database))
                director.advance(selected["id"], expected_version=selected["version"])
                bound = self.current(selected)
                run_id = bound["runs"][0]["run_id"]
                # The director reads only the run's stored state. A planner
                # cannot ask for input or hold a provider grant, so the last
                # two states are written directly.
                with closing(self.database.connect()) as connection:
                    connection.execute(
                        "UPDATE runs SET state = ? WHERE id = ?", (state, run_id)
                    )
                    connection.commit()
                waiting = self.current(selected)
                self.assertEqual(waiting["runs"][0]["state"], state)

                finished = director.advance(
                    selected["id"], expected_version=waiting["version"]
                )

                self.assertFalse(finished)
                self.assertEqual(self.current(selected), waiting)

    def test_director_leaves_every_terminal_selection_untouched(self) -> None:
        def approved() -> dict[str, object]:
            return self.approve(self.drive_to_planned()[1])

        def ruling_required() -> dict[str, object]:
            return self.drive_to_first_ruling()[2]

        def replan_required() -> dict[str, object]:
            self.resolve_ruling(self.drive_to_first_ruling()[2], decision="replan")
            return self.current(
                self.database.list_work_planning_selections("planning-execution")[0]
            )

        def cancelled() -> dict[str, object]:
            self.resolve_ruling(self.drive_to_first_ruling()[2], decision="cancel")
            return self.current(
                self.database.list_work_planning_selections("planning-execution")[0]
            )

        def failed() -> dict[str, object]:
            selected = self.select()
            self.database.fail_work_planning_selection(
                selected["id"],
                expected_selection_version=selected["version"],
                reason="planning could not start",
            )
            return self.current(selected)

        for state, build in (
            ("approved", approved),
            ("ruling_required", ruling_required),
            ("replan_required", replan_required),
            ("cancelled", cancelled),
            ("failed", failed),
        ):
            with self.subTest(state=state):
                self.setUp()
                terminal = build()
                self.assertEqual(terminal["state"], state)
                director = PlanningDirector(ControlPlane(self.database))

                finished = director.advance(
                    terminal["id"], expected_version=terminal["version"]
                )

                self.assertTrue(finished)
                self.assertEqual(self.current(terminal), terminal)


class PlanningOperatorOutcomeTests(PlanningExecutionFixture):
    """What an operator's own actions do to a selection that is in flight."""

    def bound_selection(self, supervisor: Supervisor) -> dict[str, object]:
        selected = self.select()
        supervisor.tick(wait=True)
        bound = self.current(selected)
        self.assertEqual((bound["state"], bound["version"]), ("selected", 2))
        return bound

    def test_cancelling_the_waiting_planner_run_fails_the_selection(self) -> None:
        supervisor = self.supervisor(
            coordinator=RecordingCoordinator(), poll_interval=0.05
        )
        bound = self.bound_selection(supervisor)
        run_id = bound["runs"][0]["run_id"]

        self.database.request_run_cancellation(
            run_id,
            requested_by=self.operator["id"],
            expected_run_version=1,
            reason="The planner could not be launched.",
        )
        for _tick in range(4):
            supervisor.tick(wait=True)
            time.sleep(0.06)

        failed = self.current(bound)
        self.assertEqual((failed["state"], failed["version"]), ("failed", 3))
        self.assertEqual(
            failed["events"][-1]["metadata"],
            {
                "reason": f"planner run {run_id} ended in state cancelled",
                "run_id": run_id,
            },
        )
        self.assertEqual(failed["responsibility"], SELECTOR_MUST_INSPECT)

    def test_selection_authority_revoked_after_admission_does_not_stop_planning(
        self,
    ) -> None:
        # Selection is an admission fact. Revoking the selector's authority
        # afterwards stops new selections and dispositions, not the read-only
        # planning already admitted.
        selected = self.select()
        self.database.set_work_planning_authority(
            project_key="planning-execution",
            user_handle="operator",
            can_select=False,
            can_disposition=False,
            expected_version=1,
            changed_by=self.operator["id"],
        )
        coordinator = RecordingCoordinator()
        supervisor = self.supervisor(coordinator=coordinator, poll_interval=0.05)

        # One action is taken up per tick: admit the run, then launch it and
        # wait on it, in whichever order the last two come due.
        for _tick in range(4):
            supervisor.tick(wait=True)
            time.sleep(0.06)

        bound = self.current(selected)
        self.assertEqual((bound["state"], bound["version"]), ("selected", 2))
        self.assertEqual(coordinator.executed, [bound["runs"][0]["run_id"]])
        with self.assertRaisesRegex(ConflictError, "selection authority"):
            self.select_other_work_item("PLAN-EXEC-2")

    def test_deactivated_selector_fails_the_selection_instead_of_launching(
        self,
    ) -> None:
        selected = self.select()
        # There is no operation that deactivates a user; the account row is
        # switched off directly.
        with closing(self.database.connect()) as connection:
            connection.execute(
                "UPDATE users SET active = 0 WHERE id = ?", (self.operator["id"],)
            )
            connection.commit()
        coordinator = RecordingCoordinator()
        supervisor = self.supervisor(coordinator=coordinator)

        supervisor.tick(wait=True)
        supervisor.tick(wait=True)

        failed = self.current(selected)
        self.assertEqual((failed["state"], failed["version"]), ("failed", 2))
        self.assertEqual(
            failed["events"][-1]["metadata"],
            {
                "reason": (
                    "planner run could not be admitted: run requester is inactive"
                ),
                "run_id": None,
            },
        )
        self.assertEqual(failed["runs"], [])
        self.assertEqual(coordinator.executed, [])

    def test_failed_selection_is_recovered_only_by_a_materially_new_selection(
        self,
    ) -> None:
        selected = self.select()
        self.database.fail_work_planning_selection(
            selected["id"],
            expected_selection_version=selected["version"],
            reason="planning could not start",
        )
        failed = self.current(selected)

        with self.assertRaisesRegex(
            ConflictError, "work-planning selection already exists"
        ):
            self.select(idempotency_key="select-the-same-pins-again")
        self.assertEqual(self.current(selected), failed)

        replacement = self.select(
            source_revision="b" * 40, idempotency_key="select-a-new-source-revision"
        )

        self.assertNotEqual(replacement["id"], selected["id"])
        self.assertEqual(
            (replacement["state"], replacement["version"]), ("selected", 1)
        )
        superseded = self.current(selected)
        self.assertEqual(superseded["state"], "failed")
        self.assertEqual(superseded["stale_reasons"], ["superseded_selection"])
        supervisor = self.supervisor(coordinator=RecordingCoordinator())
        supervisor.tick(wait=True)
        self.assertEqual(
            [run["plan_sequence"] for run in self.current(replacement)["runs"]], [1]
        )
        self.assertEqual(self.current(selected)["runs"], [])
