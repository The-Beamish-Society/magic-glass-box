"""Owner decisions for a recorded landing. No authority to perform a landing."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any

from ..domain import ValidationError, require_string
from ..workflow_closeout import WorkflowCloseoutDeclaration
from .errors import ConcurrentUpdateError, ConflictError
from .workflow_plans import workflow_plan_binding, workflow_plan_blocker


@dataclass(frozen=True)
class LandedReconciliation:
    receipt_id: str
    resolved_by: str
    reason: str
    declaration: WorkflowCloseoutDeclaration | None

    def __post_init__(self) -> None:
        require_string(self.receipt_id, field="receipt_id", max_bytes=64)
        require_string(self.resolved_by, field="resolved_by", max_bytes=64)
        if not require_string(self.reason, field="reason", max_bytes=1024).strip():
            raise ValidationError("reason must not be blank")
        if self.declaration is not None and not isinstance(
            self.declaration, WorkflowCloseoutDeclaration
        ):
            raise ValidationError("declaration must be a WorkflowCloseoutDeclaration")

    def authorize(
        self, connection: sqlite3.Connection, source: sqlite3.Row, expected_version: int
    ) -> dict[str, Any] | None:
        """Return audit metadata, or None for an exact replay of a sealed decision."""
        execution_id = source["id"]
        activated = source["workflow_activation_version_id"] is not None
        owner = source["activation_owner"] if activated else source["requested_by"]
        if self.resolved_by != owner:
            raise ConflictError("landed reconciliation requires the workflow owner")
        request = {
            "receipt_id": self.receipt_id,
            "expected_version": expected_version,
            "resolved_by": self.resolved_by,
            "reason": self.reason,
            "declaration_sha256": self.declaration.digest if self.declaration else None,
        }
        if source["state"] == "completed":
            event = connection.execute(
                "SELECT metadata_json FROM workflow_execution_events "
                "WHERE execution_id = ? AND kind = 'workflow.completed'",
                (execution_id,),
            ).fetchone()
            if (
                event
                and json.loads(event[0]).get("reconciliation", {}).get("request")
                == request
            ):
                return None
            raise ConcurrentUpdateError(
                "workflow already completed with another decision"
            )
        if source["version"] != expected_version:
            raise ConcurrentUpdateError("workflow execution version changed")
        if source["state"] != "active" or source["stage"] not in (
            "landing",
            "completion",
        ):
            raise ConflictError("workflow is not awaiting landed closeout")
        if source["receipt_id"] != self.receipt_id:
            raise ConflictError("workflow has no matching landed receipt")
        if not activated and self.declaration is not None:
            raise ConflictError("a closeout declaration requires an activation")
        if activated and self.declaration is None:
            raise ConflictError(
                "activated workflow requires an owner closeout declaration"
            )
        if connection.execute(
            "SELECT 1 FROM workflow_rulings WHERE execution_id = ? AND state = 'open'",
            (execution_id,),
        ).fetchone():
            raise ConflictError("workflow still has an open ruling")
        binding = workflow_plan_binding(connection, execution_id)
        if binding is None or not source["project_active"]:
            raise ConflictError(
                "reconciliation requires an active project and bound plan"
            )
        blocker = workflow_plan_blocker(connection, execution_id, source["state"])
        if blocker is None:
            raise ConflictError("workflow plan is current, use ordinary completion")

        # A changed item and a replacement selection may share the old thread.
        # An owner can attest to the old delivery without closing newer work.
        item = connection.execute(
            "SELECT id FROM work_item_versions WHERE work_item_id = ? "
            "ORDER BY version DESC LIMIT 1",
            (source["work_item_id"],),
        ).fetchone()
        latest = connection.execute(
            "SELECT s.id FROM work_planning_selections s JOIN work_planning_events e "
            "ON e.selection_id = s.id AND e.kind = 'work_planning.selected' "
            "WHERE s.work_thread_id = ? ORDER BY e.id DESC LIMIT 1",
            (source["work_thread_id"],),
        ).fetchone()
        return {
            "request": request,
            "plan_blocker": blocker,
            "work_item_version_id": source["work_item_version_id"],
            "current_work_item_version_id": item["id"],
            "current_selection_id": latest["id"],
            "thread_retained": item["id"] != source["work_item_version_id"]
            or latest["id"] != binding["selection_id"],
        }
