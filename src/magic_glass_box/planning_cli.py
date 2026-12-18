"""Bounded local planning commands. Grant administration remains private."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .work_planning import WorkPlanDisposition

if TYPE_CHECKING:
    from .service import ControlPlane


def add_planning_commands(commands: argparse._SubParsersAction) -> None:
    planning = commands.add_parser(
        "planning", help="select work and review pinned implementation plans"
    )
    actions = planning.add_subparsers(dest="planning_command", required=True)
    select = actions.add_parser("select", help="select an exact work item for planning")
    select.add_argument("configuration_name")
    select.add_argument("--project", required=True)
    select.add_argument("--work-item", required=True)
    select.add_argument("--planner", required=True)
    select.add_argument("--source-revision", required=True)
    select.add_argument("--expected-configuration-version", required=True, type=int)
    select.add_argument("--expected-context-version", required=True)
    select.add_argument("--expected-work-item-version", required=True)
    select.add_argument("--expected-thread-generation", required=True, type=int)
    select.add_argument("--expected-thread-version", required=True, type=int)
    select.add_argument("--idempotency-key", required=True)
    select.add_argument("--selected-by", required=True)
    show = actions.add_parser(
        "show", help="inspect one selection and its planning evidence"
    )
    show.add_argument("selection_id")
    listing = actions.add_parser(
        "list", help="list bounded planning summaries for a project"
    )
    listing.add_argument("--project", required=True)
    listing.add_argument("--state")
    listing.add_argument(
        "--limit", type=int, default=100, help="return 1 to 100 selections"
    )
    review = actions.add_parser(
        "disposition", help="record a decision on an exact plan"
    )
    review.add_argument("selection_id")
    review.add_argument("--plan", required=True)
    review.add_argument("--plan-sha256", required=True)
    review.add_argument("--expected-version", required=True, type=int)
    review.add_argument("--recorded-by", required=True)
    review.add_argument(
        "--spec",
        required=True,
        type=Path,
        help="JSON plan disposition with decision, summary and details",
    )
    ruling = actions.add_parser(
        "resolve-ruling", help="resolve a planning correction limit"
    )
    ruling.add_argument("selection_id")
    ruling.add_argument(
        "--decision", required=True, choices=("continue", "replan", "cancel")
    )
    ruling.add_argument("--reason", required=True)
    ruling.add_argument("--expected-version", required=True, type=int)
    ruling.add_argument("--resolved-by", required=True)


def dispatch_planning(
    args: argparse.Namespace,
    control: ControlPlane,
    read_json: Callable[[Path], dict[str, Any]],
) -> object:
    match args.planning_command:
        case "select":
            return control.select_work_item_for_planning(
                project_key=args.project,
                configuration_name=args.configuration_name,
                work_item_id=args.work_item,
                planner_profile_name=args.planner,
                source_revision=args.source_revision,
                expected_configuration_version=args.expected_configuration_version,
                expected_context_version_id=args.expected_context_version,
                expected_work_item_version_id=args.expected_work_item_version,
                expected_thread_generation=args.expected_thread_generation,
                expected_thread_version=args.expected_thread_version,
                idempotency_key=args.idempotency_key,
                selected_by_handle=args.selected_by,
            )
        case "show":
            return control.get_work_planning_selection(args.selection_id)
        case "list":
            return control.list_work_planning_selections(
                args.project, state=args.state, limit=args.limit
            )
        case "disposition":
            return control.record_work_plan_disposition(
                args.selection_id,
                plan_id=args.plan,
                plan_sha256=args.plan_sha256,
                expected_selection_version=args.expected_version,
                disposition=WorkPlanDisposition.from_mapping(read_json(args.spec)),
                recorded_by_handle=args.recorded_by,
            )
        case "resolve-ruling":
            return control.resolve_work_planning_ruling(
                args.selection_id,
                decision=args.decision,
                reason=args.reason,
                expected_selection_version=args.expected_version,
                resolved_by_handle=args.resolved_by,
            )
    raise ValueError("unknown planning command")
