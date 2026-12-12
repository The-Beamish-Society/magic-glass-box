from __future__ import annotations

from tests.planning_execution_helpers import PlanningExecutionFixture

SELECTOR_MUST_RESELECT = {
    "kind": "selector",
    "subject": "operator",
    "next_action": "create_materially_revised_selection",
}


class WorkPlanningResponsibilityProjectionTests(PlanningExecutionFixture):
    """The reconstructed next action must agree with the pins it was made from."""

    def test_current_approval_is_the_only_one_projected_for_producer_admission(
        self,
    ) -> None:
        _director, planned = self.drive_to_planned()

        approved = self.approve(planned)

        self.assertEqual(approved["stale_reasons"], [])
        self.assertTrue(approved["approval_effective"])
        self.assertEqual(
            approved["responsibility"],
            {
                "kind": "implementation_director",
                "subject": "control_plane",
                "next_action": "admit_producer",
            },
        )

    def test_stale_approval_returns_to_the_selector_instead_of_admission(
        self,
    ) -> None:
        _director, planned = self.drive_to_planned()
        approved = self.approve(planned)

        self.change_project_context()

        stale = self.current(approved)
        self.assertEqual(stale["state"], "approved")
        self.assertEqual(stale["version"], approved["version"])
        self.assertEqual(stale["stale_reasons"], ["project_context"])
        self.assertFalse(stale["approval_effective"])
        self.assertEqual(stale["responsibility"], SELECTOR_MUST_RESELECT)

    def test_stale_plan_awaiting_disposition_returns_to_the_selector(self) -> None:
        _director, planned = self.drive_to_planned()
        self.assertEqual(
            planned["responsibility"],
            {
                "kind": "plan_disposition_owner",
                "subject": "project_plan_disposition_authority",
                "next_action": "disposition_current_plan",
            },
        )

        self.change_project_context()

        stale = self.current(planned)
        self.assertEqual(stale["state"], "planned")
        self.assertEqual(stale["stale_reasons"], ["project_context"])
        self.assertEqual(stale["responsibility"], SELECTOR_MUST_RESELECT)

    def test_stale_selection_without_a_planner_run_returns_to_the_selector(
        self,
    ) -> None:
        selected = self.select()
        self.assertEqual(
            selected["responsibility"],
            {
                "kind": "planner",
                "subject": "Planner",
                "next_action": "submit_work_readiness",
            },
        )

        self.change_project_context()

        stale = self.current(selected)
        self.assertEqual(stale["state"], "selected")
        self.assertEqual(stale["responsibility"], SELECTOR_MUST_RESELECT)

    def test_superseded_selection_leaves_no_action_on_the_old_selection(
        self,
    ) -> None:
        _director, planned = self.drive_to_planned()
        approved = self.approve(planned)

        newer = self.select(
            source_revision="b" * 40,
            idempotency_key="select-planning-execution-again",
        )

        superseded = self.current(approved)
        self.assertNotEqual(newer["id"], approved["id"])
        self.assertEqual(superseded["stale_reasons"], ["superseded_selection"])
        self.assertFalse(superseded["approval_effective"])
        self.assertEqual(
            superseded["responsibility"],
            {"kind": "selector", "subject": "operator", "next_action": "none"},
        )
        self.assertEqual(newer["stale_reasons"], [])
        self.assertEqual(newer["responsibility"]["kind"], "planner")

    def test_staleness_does_not_take_an_open_ruling_from_its_owner(self) -> None:
        _director, _selected, ruling_required = self.drive_to_first_ruling()

        self.change_project_context()

        stale = self.current(ruling_required)
        self.assertEqual(stale["state"], "ruling_required")
        self.assertEqual(stale["stale_reasons"], ["project_context"])
        self.assertEqual(
            stale["responsibility"],
            {
                "kind": "plan_disposition_owner",
                "subject": "project_plan_disposition_authority",
                "next_action": "resolve_ruling",
            },
        )

    def test_every_in_flight_state_returns_to_the_selector_when_pins_change(
        self,
    ) -> None:
        def needs_refinement() -> dict[str, object]:
            selected = self.select()
            _director, run_id, attempt = self.start_planner_attempt(selected)
            self.submit_needs_refinement(self.gateway(run_id), key="needs-refinement")
            self.finish_attempt(attempt, workspace_name="workspace-needs-refinement")
            return self.current(selected)

        def ready() -> dict[str, object]:
            selected = self.select()
            _director, run_id, _attempt = self.start_planner_attempt(selected)
            self.submit_readiness(self.gateway(run_id), key="ready-only")
            return self.current(selected)

        def changes_requested() -> dict[str, object]:
            _director, planned = self.drive_to_planned()
            return self.request_plan_changes(planned, round_number=1)

        for state, build, before in (
            ("needs_refinement", needs_refinement, ("selector", "refine_work_item")),
            ("ready", ready, ("planner", "submit_work_plan")),
            (
                "changes_requested",
                changes_requested,
                ("planner", "submit_corrected_work_plan"),
            ),
        ):
            with self.subTest(state=state):
                self.setUp()
                selection = build()
                self.assertEqual(selection["state"], state)
                self.assertEqual(
                    (
                        selection["responsibility"]["kind"],
                        selection["responsibility"]["next_action"],
                    ),
                    before,
                )

                self.change_project_context()

                stale = self.current(selection)
                self.assertEqual(stale["state"], state)
                self.assertEqual(stale["responsibility"], SELECTOR_MUST_RESELECT)

    def test_terminal_outcomes_keep_their_own_next_action_when_pins_change(
        self,
    ) -> None:
        def failed() -> dict[str, object]:
            selected = self.select()
            director, _run_id, attempt = self.start_planner_attempt(selected)
            self.finish_attempt(attempt, workspace_name="workspace-no-artifact")
            current = self.current(selected)
            director.advance(current["id"], expected_version=current["version"])
            return self.current(selected)

        def cancelled() -> dict[str, object]:
            _director, _selected, ruling_required = self.drive_to_first_ruling()
            return self.resolve_ruling(ruling_required, decision="cancel")

        def replan_required() -> dict[str, object]:
            _director, _selected, ruling_required = self.drive_to_first_ruling()
            return self.resolve_ruling(ruling_required, decision="replan")

        for state, build, expected in (
            ("failed", failed, ("selector", "inspect_failure")),
            ("cancelled", cancelled, ("selector", "none")),
            (
                "replan_required",
                replan_required,
                ("selector", "create_materially_revised_selection"),
            ),
        ):
            with self.subTest(state=state):
                self.setUp()
                selection = build()
                self.assertEqual(selection["state"], state)

                self.change_project_context()

                stale = self.current(selection)
                self.assertEqual(stale["stale_reasons"], ["project_context"])
                self.assertEqual(
                    stale["responsibility"],
                    {
                        "kind": expected[0],
                        "subject": "operator",
                        "next_action": expected[1],
                    },
                )

    def test_replan_is_complete_once_the_revised_selection_exists(self) -> None:
        _director, _selected, ruling_required = self.drive_to_first_ruling()
        replan_required = self.resolve_ruling(ruling_required, decision="replan")
        self.assertEqual(
            replan_required["responsibility"]["next_action"],
            "create_materially_revised_selection",
        )

        self.select(
            source_revision="b" * 40,
            idempotency_key="select-planning-execution-revised",
        )

        superseded = self.current(replan_required)
        self.assertEqual(superseded["state"], "replan_required")
        self.assertEqual(superseded["stale_reasons"], ["superseded_selection"])
        self.assertEqual(
            superseded["responsibility"],
            {"kind": "selector", "subject": "operator", "next_action": "none"},
        )

    def test_superseded_failure_still_asks_the_selector_to_inspect_it(self) -> None:
        selected = self.select()
        director, _run_id, attempt = self.start_planner_attempt(selected)
        self.finish_attempt(attempt, workspace_name="workspace-superseded-failure")
        current = self.current(selected)
        director.advance(current["id"], expected_version=current["version"])

        self.select(
            source_revision="b" * 40,
            idempotency_key="select-planning-execution-after-failure",
        )

        superseded = self.current(selected)
        self.assertEqual(superseded["state"], "failed")
        self.assertEqual(superseded["stale_reasons"], ["superseded_selection"])
        self.assertEqual(
            superseded["responsibility"],
            {
                "kind": "selector",
                "subject": "operator",
                "next_action": "inspect_failure",
            },
        )

    def test_current_pins_project_each_state_to_its_exact_responsible_party(
        self,
    ) -> None:
        # `selected`, `planned` after its authoring run succeeded, and
        # `approved` are pinned exactly, with current pins, by the tests above.
        def needs_refinement(*, author_finished: bool) -> dict[str, object]:
            selected = self.select()
            _director, run_id, attempt = self.start_planner_attempt(selected)
            self.submit_needs_refinement(self.gateway(run_id), key="needs-refinement")
            if author_finished:
                self.finish_attempt(attempt, workspace_name="workspace-refinement")
            return self.current(selected)

        def ready() -> dict[str, object]:
            selected = self.select()
            _director, run_id, _attempt = self.start_planner_attempt(selected)
            self.submit_readiness(self.gateway(run_id), key="readiness-only")
            return self.current(selected)

        def planned_before_author_finished() -> dict[str, object]:
            selected = self.select()
            _director, run_id, _attempt = self.start_planner_attempt(selected)
            gateway = self.gateway(run_id)
            self.submit_readiness(gateway, key="readiness-then-plan")
            self.submit_plan(gateway, key="plan-while-running", revision=1)
            return self.current(selected)

        def changes_requested() -> dict[str, object]:
            _director, planned = self.drive_to_planned()
            return self.request_plan_changes(planned, round_number=1)

        def ruling_required() -> dict[str, object]:
            _director, _selected, selection = self.drive_to_first_ruling()
            return selection

        def replan_required() -> dict[str, object]:
            return self.resolve_ruling(ruling_required(), decision="replan")

        def cancelled() -> dict[str, object]:
            return self.resolve_ruling(ruling_required(), decision="cancel")

        def failed() -> dict[str, object]:
            selected = self.select()
            director, _run_id, attempt = self.start_planner_attempt(selected)
            self.finish_attempt(attempt, workspace_name="workspace-no-artifact")
            current = self.current(selected)
            director.advance(current["id"], expected_version=current["version"])
            return self.current(selected)

        control_plane = ("control_plane", "control_plane")
        planner = ("planner", "Planner")
        selector = ("selector", "operator")
        disposition_owner = (
            "plan_disposition_owner",
            "project_plan_disposition_authority",
        )
        for state, when, build, responsible, next_action in (
            (
                "needs_refinement",
                "authoring run still running",
                lambda: needs_refinement(author_finished=False),
                control_plane,
                "await_readiness_authoring_run",
            ),
            (
                "needs_refinement",
                "authoring run succeeded",
                lambda: needs_refinement(author_finished=True),
                selector,
                "refine_work_item",
            ),
            ("ready", "plan not yet submitted", ready, planner, "submit_work_plan"),
            (
                "planned",
                "authoring run still running",
                planned_before_author_finished,
                control_plane,
                "await_plan_authoring_run",
            ),
            (
                "changes_requested",
                "correction not yet submitted",
                changes_requested,
                planner,
                "submit_corrected_work_plan",
            ),
            (
                "ruling_required",
                "correction ceiling reached",
                ruling_required,
                disposition_owner,
                "resolve_ruling",
            ),
            (
                "replan_required",
                "owner ruled replan",
                replan_required,
                selector,
                "create_materially_revised_selection",
            ),
            ("cancelled", "owner ruled cancel", cancelled, selector, "none"),
            ("failed", "run left no artifact", failed, selector, "inspect_failure"),
        ):
            with self.subTest(state=state, when=when):
                self.setUp()

                selection = build()

                self.assertEqual(selection["state"], state)
                self.assertEqual(selection["stale_reasons"], [])
                self.assertEqual(
                    selection["responsibility"],
                    {
                        "kind": responsible[0],
                        "subject": responsible[1],
                        "next_action": next_action,
                    },
                )
