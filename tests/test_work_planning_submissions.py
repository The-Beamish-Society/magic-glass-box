from __future__ import annotations

import unittest
from collections.abc import Callable
from contextlib import AbstractContextManager, closing
from functools import partial
from unittest import mock

from magic_glass_box.db import ConflictError
from magic_glass_box.domain import AgentProfileSpec, RunState
from magic_glass_box.gateway import RunGateway
from magic_glass_box.planning_director import PlanningDirector
from magic_glass_box.service import ControlPlane
from magic_glass_box.work_planning import WorkPlan, WorkReadinessAssessment
from tests.planning_execution_helpers import (
    PlanningExecutionFixture,
    plan_value,
    readiness_value,
)

# Every durable row a planning writer can touch, for proving a refusal left
# nothing behind.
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

PLANNING_CAPABILITIES = (
    "run.describe",
    "planning.readiness.submit",
    "planning.plan.submit",
)

NOT_BOUND = "run is not bound to a work-planning prescription"
NOT_RUNNING = "planning author attempt is not running"
CORRECTION_LIMIT = "work-plan correction limit reached"
LACKS_GATEWAY_CONTRACT = "work-planning profile lacks its gateway execution contract"


class SubmissionFixture(PlanningExecutionFixture):
    """Drive planner submissions through the gateway and compare stored rows."""

    def stored(self) -> dict[str, list[tuple[object, ...]]]:
        with closing(self.database.connect()) as connection:
            return {
                name: [tuple(row) for row in connection.execute(query)]
                for name, query in STORED_ROWS
            }

    def assert_submission_refused(
        self,
        message: str,
        submit: Callable[..., dict[str, object]],
        *args: object,
        **kwargs: object,
    ) -> None:
        """The gateway answers `conflict` with this message; nothing is written."""

        before = self.stored()
        response = submit(*args, **kwargs)
        self.assertIs(response["ok"], False)
        self.assertEqual(response["error"], {"code": "conflict", "message": message})
        self.assertEqual(self.stored(), before)

    def assert_refused(
        self,
        message: str,
        call: Callable[..., object],
        *args: object,
        **kwargs: object,
    ) -> None:
        """The storage call raises exactly ConflictError and writes nothing."""

        before = self.stored()
        with self.assertRaises(ConflictError) as refusal:
            call(*args, **kwargs)
        self.assertIs(type(refusal.exception), ConflictError)
        self.assertEqual(str(refusal.exception), message)
        self.assertEqual(self.stored(), before)

    def submit_assessment(
        self, gateway: RunGateway, *, key: str, rationale: str
    ) -> dict[str, object]:
        return gateway.handle(
            {
                "version": 1,
                "request_id": f"request-{key}",
                "operation": "planning.readiness.submit",
                "payload": {
                    "assessment": readiness_value(rationale=rationale),
                    "idempotency_key": key,
                },
            }
        )

    def both_submissions(
        self, gateway: RunGateway, *, label: str
    ) -> tuple[tuple[str, Callable[[], dict[str, object]]], ...]:
        return (
            (
                "readiness",
                partial(self.submit_readiness, gateway, key=f"{label}-readiness"),
            ),
            (
                "plan",
                partial(self.submit_plan, gateway, key=f"{label}-plan", revision=1),
            ),
        )

    def bound_queued_run(self) -> tuple[dict[str, object], str]:
        selected = self.select()
        PlanningDirector(ControlPlane(self.database)).advance(
            selected["id"], expected_version=selected["version"]
        )
        return selected, self.current(selected)["runs"][0]["run_id"]

    def start_attempt(
        self, run_id: str, *, name: str, owner_id: str = "planning-director"
    ) -> dict[str, object]:
        preparing = self.database.begin_run_attempt(
            run_id,
            runtime_adapter="command",
            owner_id=owner_id,
            expected_run_version=1,
        )
        return self.database.start_run_attempt(
            preparing["id"],
            owner_id=owner_id,
            expected_attempt_version=preparing["version"],
            expected_run_version=preparing["run_version"],
            source_revision=self.SOURCE_REVISION,
            container_id=f"{name}-container",
            container_name=name,
            image_id="planner@sha256:abc",
        )

    def unbound_planner_attempt(self) -> tuple[str, dict[str, object]]:
        """An ordinary run of the pinned planner profile, live but never bound."""

        run = self.database.create_run(
            project_key="planning-execution",
            profile_name="Planner",
            work_item_id=self.work_item["id"],
            requested_by=self.operator["id"],
            source_revision=self.SOURCE_REVISION,
        )
        return run["id"], self.start_attempt(
            run["id"], name="unbound-planner", owner_id="unbound-planner"
        )

    def start_correction(
        self, director: PlanningDirector, changes: dict[str, object], *, name: str
    ) -> tuple[str, dict[str, object]]:
        """Admit and start the bound planner run that must answer `changes`."""

        director.advance(changes["id"], expected_version=changes["version"])
        run_id = self.current(changes)["runs"][-1]["run_id"]
        return run_id, self.start_attempt(run_id, name=name)

    def author_correction(
        self,
        director: PlanningDirector,
        changes: dict[str, object],
        *,
        revision: int,
    ) -> dict[str, object]:
        """Let the bound correction planner answer, then send that plan back."""

        run_id, attempt = self.start_correction(
            director, changes, name=f"planner-correction-{revision}"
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


class SubmissionContextTests(SubmissionFixture):
    """Only a bound run that is running under a running attempt may submit."""

    def test_run_that_is_not_bound_cannot_submit(self) -> None:
        self.select()
        run_id, _attempt = self.unbound_planner_attempt()

        for operation, submit in self.both_submissions(
            self.gateway(run_id), label="unbound"
        ):
            with self.subTest(operation=operation):
                self.assert_submission_refused(NOT_BOUND, submit)

    def test_bound_run_cannot_submit_before_it_starts(self) -> None:
        _selected, run_id = self.bound_queued_run()

        for operation, submit in self.both_submissions(
            self.gateway(run_id), label="queued"
        ):
            with self.subTest(operation=operation):
                self.assert_submission_refused(NOT_RUNNING, submit)

    def test_running_run_without_a_running_attempt_cannot_submit(self) -> None:
        _selected, run_id = self.bound_queued_run()
        preparing = self.database.transition_run(
            run_id, target=RunState.PREPARING, expected_version=1
        )
        running = self.database.transition_run(
            run_id,
            target=RunState.RUNNING,
            expected_version=preparing["version"],
            source_revision=self.SOURCE_REVISION,
        )
        self.assertEqual(running["state"], "running")
        self.assertEqual(self.stored()["attempts"], [])

        for operation, submit in self.both_submissions(
            self.gateway(run_id), label="attemptless"
        ):
            with self.subTest(operation=operation):
                self.assert_submission_refused(NOT_RUNNING, submit)

    def test_suspended_run_cannot_submit_or_replay_while_its_attempt_runs(
        self,
    ) -> None:
        selected = self.select()
        _director, run_id, attempt = self.start_planner_attempt(selected)
        gateway = self.gateway(run_id)
        self.assertTrue(self.submit_readiness(gateway, key="before-suspension")["ok"])
        # A run is suspended under a live attempt only by provider recovery,
        # which needs a provider grant and a failed provider invocation. The
        # fixture's planner has neither, so the run row is edited directly.
        with closing(self.database.connect()) as connection:
            connection.execute(
                "UPDATE runs SET state = 'paused' WHERE id = ?", (run_id,)
            )
            connection.commit()
        self.assertEqual(self.database.get_run(run_id)["state"], "paused")
        self.assertEqual(
            self.database.get_run_attempt(attempt["id"])["state"], "running"
        )

        with self.subTest(submission="replayed readiness"):
            self.assert_submission_refused(
                NOT_RUNNING, self.submit_readiness, gateway, key="before-suspension"
            )
        with self.subTest(submission="new plan"):
            self.assert_submission_refused(
                NOT_RUNNING,
                self.submit_plan,
                gateway,
                key="during-suspension",
                revision=1,
            )

    def test_finished_run_can_neither_submit_nor_replay(self) -> None:
        _director, planned = self.drive_to_planned(key="finished")
        gateway = self.gateway(planned["runs"][0]["run_id"])
        self.assertEqual(planned["runs"][0]["state"], "succeeded")

        for label, submit in (
            (
                "replayed readiness",
                partial(self.submit_readiness, gateway, key="readiness-finished"),
            ),
            (
                "replayed plan",
                partial(self.submit_plan, gateway, key="plan-finished", revision=1),
            ),
            (
                "new plan",
                partial(self.submit_plan, gateway, key="plan-after-exit", revision=2),
            ),
        ):
            with self.subTest(submission=label):
                self.assert_submission_refused(NOT_RUNNING, submit)

    def test_correction_run_cannot_submit_readiness(self) -> None:
        director, planned = self.drive_to_planned()
        changes = self.request_plan_changes(planned, round_number=1)
        run_id, _attempt = self.start_correction(
            director, changes, name="planner-correction"
        )
        self.assertEqual(self.current(changes)["runs"][-1]["plan_sequence"], 2)

        self.assert_submission_refused(
            "a correction planner cannot replace work readiness",
            self.submit_readiness,
            self.gateway(run_id),
            key="readiness-from-correction",
        )

    def test_first_plan_run_cannot_submit_a_second_plan_under_a_new_key(
        self,
    ) -> None:
        selected = self.select()
        _director, run_id, _attempt = self.start_planner_attempt(selected)
        gateway = self.gateway(run_id)
        self.submit_readiness(gateway, key="readiness-first")
        self.assertTrue(self.submit_plan(gateway, key="plan-first", revision=1)["ok"])

        self.assert_submission_refused(
            "planner run is not bound to the next plan",
            self.submit_plan,
            gateway,
            key="plan-second-key",
            revision=2,
        )


class IdempotentReplayTests(SubmissionFixture):
    """One key names one payload; replaying it returns what was stored."""

    def setUp(self) -> None:
        super().setUp()
        self.selected = self.select()
        _director, self.run_id, _attempt = self.start_planner_attempt(self.selected)
        self.planner_gateway = self.gateway(self.run_id)

    def test_readiness_replay_returns_the_stored_assessment_and_writes_nothing(
        self,
    ) -> None:
        first = self.submit_readiness(self.planner_gateway, key="readiness-once")
        ready = self.current(self.selected)
        before = self.stored()

        replayed = self.submit_readiness(self.planner_gateway, key="readiness-once")

        self.assertIs(replayed["ok"], True)
        self.assertEqual(
            replayed["result"],
            {
                "assessment_id": ready["readiness"]["id"],
                "content_sha256": ready["readiness"]["content_sha256"],
                "selection_state": "ready",
                "selection_version": 3,
                "agent_action": "submit_plan",
            },
        )
        self.assertEqual(replayed["result"], first["result"])
        self.assertEqual(self.stored(), before)

    def test_readiness_replay_reports_the_selections_current_state_and_version(
        self,
    ) -> None:
        first = self.submit_readiness(self.planner_gateway, key="readiness-once")
        self.submit_plan(self.planner_gateway, key="plan-after-readiness", revision=1)
        before = self.stored()

        replayed = self.submit_readiness(self.planner_gateway, key="readiness-once")

        self.assertIs(replayed["ok"], True)
        self.assertEqual(
            replayed["result"],
            {
                **first["result"],
                "selection_state": "planned",
                "selection_version": 4,
                "agent_action": "exit",
            },
        )
        self.assertEqual(self.stored(), before)

    def test_readiness_key_reused_for_another_assessment_is_refused(self) -> None:
        self.submit_readiness(self.planner_gateway, key="readiness-once")

        self.assert_submission_refused(
            "idempotency key already names another readiness assessment",
            self.submit_assessment,
            self.planner_gateway,
            key="readiness-once",
            rationale="A different judgement under the same key.",
        )

    def test_plan_replay_returns_the_stored_plan_and_writes_nothing(self) -> None:
        self.submit_readiness(self.planner_gateway, key="readiness-once")
        first = self.submit_plan(self.planner_gateway, key="plan-once", revision=1)
        planned = self.current(self.selected)
        before = self.stored()

        replayed = self.submit_plan(self.planner_gateway, key="plan-once", revision=1)

        self.assertIs(replayed["ok"], True)
        self.assertEqual(
            replayed["result"],
            {
                "plan_id": planned["current_plan"]["id"],
                "plan_sequence": 1,
                "content_sha256": planned["current_plan"]["content_sha256"],
                "selection_state": "planned",
                "selection_version": 4,
                "agent_action": "exit",
            },
        )
        self.assertEqual(replayed["result"], first["result"])
        self.assertEqual(self.stored(), before)

    def test_plan_replay_reports_the_selections_current_state_and_version(
        self,
    ) -> None:
        self.submit_readiness(self.planner_gateway, key="readiness-once")
        first = self.submit_plan(self.planner_gateway, key="plan-once", revision=1)
        self.database.fail_work_planning_selection(
            self.selected["id"],
            expected_selection_version=4,
            reason="The selection failed while its planner was still running.",
        )
        before = self.stored()

        replayed = self.submit_plan(self.planner_gateway, key="plan-once", revision=1)

        self.assertIs(replayed["ok"], True)
        self.assertEqual(
            replayed["result"],
            {**first["result"], "selection_state": "failed", "selection_version": 5},
        )
        self.assertEqual(self.stored(), before)

    def test_plan_key_reused_for_another_plan_is_refused(self) -> None:
        self.submit_readiness(self.planner_gateway, key="readiness-once")
        self.submit_plan(self.planner_gateway, key="plan-once", revision=1)

        self.assert_submission_refused(
            "idempotency key already names another work plan",
            self.submit_plan,
            self.planner_gateway,
            key="plan-once",
            revision=2,
        )


class SubmissionRaceTests(SubmissionFixture):
    """A submission that loses its write race answers from what was stored."""

    def setUp(self) -> None:
        super().setUp()
        self.selected = self.select()
        _director, self.run_id, _attempt = self.start_planner_attempt(self.selected)
        self.planner_gateway = self.gateway(self.run_id)

    def losing_to(
        self, writer_name: str, **competitor: object
    ) -> AbstractContextManager[object]:
        """Commit a competing submission just before the patched writer runs.

        A gateway submission reads in one snapshot and writes in a second
        transaction. The competitor goes through the real writer in between,
        as a concurrent submission from the same run would; the caller's own
        write then meets whatever that competitor stored.
        """

        writer = getattr(self.database, writer_name)

        def lose_the_race(selection_id: str, **submission: object) -> object:
            writer(selection_id, **{**submission, **competitor})
            return writer(selection_id, **submission)

        return mock.patch.object(self.database, writer_name, side_effect=lose_the_race)

    def test_readiness_lost_to_an_identical_submission_returns_the_stored_record(
        self,
    ) -> None:
        with self.losing_to("record_work_readiness"):
            response = self.submit_readiness(self.planner_gateway, key="raced-ready")

        ready = self.current(self.selected)
        self.assertEqual((ready["state"], ready["version"]), ("ready", 3))
        self.assertEqual(len(self.stored()["assessments"]), 1)
        self.assertEqual(ready["readiness"]["assessment"], readiness_value())
        self.assertIs(response["ok"], True)
        self.assertEqual(
            response["result"],
            {
                "assessment_id": ready["readiness"]["id"],
                "content_sha256": ready["readiness"]["content_sha256"],
                "selection_state": "ready",
                "selection_version": 3,
                "agent_action": "submit_plan",
            },
        )

    def test_readiness_lost_to_another_payload_under_its_key_is_refused(self) -> None:
        competing = readiness_value(rationale="A competing assessment landed first.")

        with self.losing_to(
            "record_work_readiness",
            assessment=WorkReadinessAssessment.from_mapping(competing),
        ):
            response = self.submit_readiness(self.planner_gateway, key="raced-ready")

        self.assertIs(response["ok"], False)
        self.assertEqual(
            response["error"],
            {
                "code": "conflict",
                "message": "work-planning selection version is 3, expected 2",
            },
        )
        ready = self.current(self.selected)
        self.assertEqual((ready["state"], ready["version"]), ("ready", 3))
        self.assertEqual(len(self.stored()["assessments"]), 1)
        self.assertEqual(ready["readiness"]["assessment"], competing)

    def test_readiness_lost_to_a_submission_under_another_key_is_refused(
        self,
    ) -> None:
        with self.losing_to(
            "record_work_readiness", idempotency_key="competing-ready-key"
        ):
            response = self.submit_readiness(self.planner_gateway, key="raced-ready")

        self.assertIs(response["ok"], False)
        self.assertEqual(
            response["error"],
            {
                "code": "conflict",
                "message": "work-planning selection version is 3, expected 2",
            },
        )
        assessments = self.stored()["assessments"]
        self.assertEqual(len(assessments), 1)
        self.assertEqual(assessments[0][-1], "competing-ready-key")

    def test_plan_lost_to_an_identical_submission_returns_the_stored_record(
        self,
    ) -> None:
        self.submit_readiness(self.planner_gateway, key="readiness-first")

        with self.losing_to("record_work_plan"):
            response = self.submit_plan(
                self.planner_gateway, key="raced-plan", revision=1
            )

        planned = self.current(self.selected)
        self.assertEqual((planned["state"], planned["version"]), ("planned", 4))
        self.assertEqual(len(self.stored()["plans"]), 1)
        self.assertEqual(planned["current_plan"]["plan"], plan_value(revision=1))
        self.assertIs(response["ok"], True)
        self.assertEqual(
            response["result"],
            {
                "plan_id": planned["current_plan"]["id"],
                "plan_sequence": 1,
                "content_sha256": planned["current_plan"]["content_sha256"],
                "selection_state": "planned",
                "selection_version": 4,
                "agent_action": "exit",
            },
        )

    def test_plan_lost_to_another_payload_under_its_key_is_refused(self) -> None:
        self.submit_readiness(self.planner_gateway, key="readiness-first")

        with self.losing_to(
            "record_work_plan", plan=WorkPlan.from_mapping(plan_value(revision=9))
        ):
            response = self.submit_plan(
                self.planner_gateway, key="raced-plan", revision=1
            )

        self.assertIs(response["ok"], False)
        self.assertEqual(
            response["error"],
            {
                "code": "conflict",
                "message": "work-planning selection version is 4, expected 3",
            },
        )
        planned = self.current(self.selected)
        self.assertEqual((planned["state"], planned["version"]), ("planned", 4))
        self.assertEqual(len(self.stored()["plans"]), 1)
        self.assertEqual(planned["current_plan"]["plan"], plan_value(revision=9))

    def test_plan_lost_to_a_submission_under_another_key_is_refused(self) -> None:
        self.submit_readiness(self.planner_gateway, key="readiness-first")

        with self.losing_to("record_work_plan", idempotency_key="competing-plan-key"):
            response = self.submit_plan(
                self.planner_gateway, key="raced-plan", revision=1
            )

        self.assertIs(response["ok"], False)
        self.assertEqual(
            response["error"],
            {
                "code": "conflict",
                "message": "work-planning selection version is 4, expected 3",
            },
        )
        plans = self.stored()["plans"]
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0][-1], "competing-plan-key")


class PlanCorrectionCeilingTests(SubmissionFixture):
    """The kernel itself stops plans past the configured correction ceiling."""

    def assert_next_plan_refused(
        self, changes: dict[str, object], *, revision: int
    ) -> None:
        # The ceiling is checked before the author binding, and no run can be
        # bound past the ceiling, so an ordinary live run of the pinned
        # planner profile is what reaches the check.
        run_id, attempt = self.unbound_planner_attempt()

        self.assert_refused(
            CORRECTION_LIMIT,
            self.database.record_work_plan,
            changes["id"],
            plan=WorkPlan.from_mapping(plan_value(revision=revision)),
            author_run_id=run_id,
            author_attempt_id=attempt["id"],
            expected_selection_version=changes["version"],
        )

    def test_kernel_refuses_a_plan_past_the_ceiling_without_an_extension(
        self,
    ) -> None:
        _director, at_ceiling = self.at_ceiling()
        self.assertEqual(len(at_ceiling["plans"]), 2)
        self.assertEqual(self.stored()["extensions"], [])

        self.assert_next_plan_refused(at_ceiling, revision=3)

    def test_kernel_refuses_a_plan_past_the_one_authorised_extension(self) -> None:
        director, at_ceiling = self.at_ceiling()
        director.advance(at_ceiling["id"], expected_version=at_ceiling["version"])
        continued = self.resolve_ruling(self.current(at_ceiling), decision="continue")
        spent = self.author_correction(director, continued, revision=3)
        self.assertEqual([plan["sequence"] for plan in spent["plans"]], [1, 2, 3])
        self.assertEqual(
            [extension[2] for extension in self.stored()["extensions"]], [3]
        )

        self.assert_next_plan_refused(spent, revision=4)


class PlannerProfileContractTests(SubmissionFixture):
    """Selection admits only a read-only, gateway-only planning profile."""

    def planner_profile(
        self,
        name: str,
        fill: str,
        *,
        workspace_mode: str = "read_only",
        network_mode: str = "gateway_only",
        capabilities: tuple[str, ...] = PLANNING_CAPABILITIES,
    ) -> None:
        identity = self._identity(f"contract_planner_{fill}", fill)
        self.database.create_agent_profile(
            name=name,
            spec=AgentProfileSpec.create(
                image="planner@sha256:abc",
                command=["planner", "run"],
                workspace_mode=workspace_mode,
                network_mode=network_mode,
                gateway_capabilities=list(capabilities),
            ),
            krab_identity_id=identity["id"],
            created_by=self.operator["id"],
        )

    def assert_profile_refused(self, name: str, message: str) -> None:
        self.assert_refused(
            message,
            self.select,
            planner_profile_name=name,
            idempotency_key=f"select-{name.lower().replace(' ', '-')}",
        )

    def test_selection_refuses_a_planner_profile_with_a_writable_workspace(
        self,
    ) -> None:
        self.planner_profile("Writable Planner", "5", workspace_mode="copy_on_write")

        self.assert_profile_refused(
            "Writable Planner", "work-planning profile must use a read-only workspace"
        )

    def test_selection_refuses_a_planner_profile_that_is_not_gateway_only(
        self,
    ) -> None:
        for fill, network_mode in (("5", "none"), ("6", "krab_only")):
            with self.subTest(network_mode=network_mode):
                name = f"Planner On {network_mode.replace('_', ' ').title()}"
                self.planner_profile(
                    name, fill, network_mode=network_mode, capabilities=()
                )

                self.assert_profile_refused(name, LACKS_GATEWAY_CONTRACT)

    def test_selection_refuses_a_planner_profile_missing_any_planning_capability(
        self,
    ) -> None:
        for fill, missing in zip("567", PLANNING_CAPABILITIES, strict=True):
            with self.subTest(missing=missing):
                name = f"Planner Without {missing.replace('.', ' ').title()}"
                self.planner_profile(
                    name,
                    fill,
                    capabilities=tuple(
                        capability
                        for capability in PLANNING_CAPABILITIES
                        if capability != missing
                    ),
                )

                self.assert_profile_refused(name, LACKS_GATEWAY_CONTRACT)
        with self.subTest(missing="all three"):
            self.planner_profile("Planner Without Capabilities", "8", capabilities=())

            self.assert_profile_refused(
                "Planner Without Capabilities", LACKS_GATEWAY_CONTRACT
            )
        with self.subTest(missing="none"):
            self.assertEqual(self.select()["state"], "selected")


if __name__ == "__main__":
    unittest.main()
