"""Only an explicit planning detail read includes artifact prose."""

from __future__ import annotations

from typing import Any

_SUMMARY_FIELDS = (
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
    "selected_by",
    "state",
    "version",
    "responsibility",
    "admitted_baseline",
    "selected_baseline",
    "stale_reasons",
    "approval_effective",
    "created_at",
    "updated_at",
)


def planning_summary(selection: dict[str, Any]) -> dict[str, Any]:
    """Share one allow-list across project listings and the browser."""
    readiness = selection["readiness"] or {}
    plan = selection["current_plan"] or {}
    disposition = selection["current_disposition"] or {}
    ruling = selection["rulings"][-1] if selection["rulings"] else {}
    run = selection["runs"][-1] if selection["runs"] else {}
    return {
        "planner_run_id": run.get("run_id"),
        "planner_run_state": run.get("state"),
        "can_extend": ruling.get("state") == "open"
        and not selection["stale_reasons"]
        and not any(item["decision"] == "continue" for item in selection["rulings"]),
        **{name: selection[name] for name in _SUMMARY_FIELDS},
        "readiness_id": readiness.get("id"),
        "readiness_verdict": readiness.get("verdict"),
        "plan_id": plan.get("id"),
        "plan_sha256": plan.get("content_sha256"),
        "plan_sequence": plan.get("sequence"),
        "disposition_id": disposition.get("id"),
        "decision": disposition.get("decision"),
        "open_ruling_id": ruling.get("id") if ruling.get("state") == "open" else None,
    }


def planning_detail(selection: dict[str, Any]) -> dict[str, Any]:
    return {
        **planning_summary(selection),
        **{
            name: selection[name]
            for name in (
                "readiness",
                "plans",
                "current_plan",
                "current_disposition",
                "runs",
                "rulings",
                "events",
            )
        },
    }
