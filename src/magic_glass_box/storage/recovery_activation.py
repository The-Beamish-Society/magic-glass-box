"""Apply a confirmed plan in one SQLite transaction. No Git or Krab writes."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from ..domain import ValidationError, WorkItemEnvelope, canonical_json
from ..recovery_review import review_cursor
from .errors import ConcurrentUpdateError, ConflictError
from .recovery_confirmation import Choices
from .recovery_freeze import check_generation
from .work_items import WorkItemStorage

Record = dict[str, Any]

_ACTIVATION = """
    SELECT a.*, c.plan_sha256, c.preview_json
    FROM project_recovery_activations a
    JOIN project_recovery_confirmations c
      ON (c.project_id,c.generation,c.freeze_version,c.sequence)
       = (a.project_id,a.generation,a.freeze_version,a.confirmation_sequence)
"""


def _receipt(row: sqlite3.Row) -> Record:
    result = dict(row)
    preview = json.loads(result.pop("preview_json"))
    proposals = json.loads(result.pop("proposals_json"))
    return result | {
        "successor_generation": result["generation"] + 1,
        "baseline": preview["proposed"],
        "source_id": preview["observation"]["source_id"],
        "knowledge": preview["succession"]["knowledge"],
        "proposals": proposals,
    }


def initial_baseline(db: sqlite3.Connection, scope: str) -> Record | None:
    """A recovery activation supplies an anchor without creating an admission grant."""
    row = db.execute(_ACTIVATION + " WHERE a.successor_scope_id=?", (scope,)).fetchone()
    if row is None:
        return None
    preview = json.loads(row["preview_json"])
    return {
        "decision": "recover",
        "project_id": scope,
        "sequence": None,
        "activation": _receipt(row),
        "preview": {
            "observation": preview["observation"],
            "proposed": preview["proposed"],
        },
    }


def archive(
    db: sqlite3.Connection, project_id: str, generation: int, page: int
) -> Record:
    check_generation(generation)
    if type(page) is not int or not 1 <= page < 2**63:
        raise ValidationError("expected a positive archive page")
    row = db.execute(
        _ACTIVATION + " WHERE a.project_id=? AND a.generation=?",
        (project_id, generation),
    ).fetchone()
    if row is None:
        raise ConflictError("no archived recovery generation")
    record = db.execute(
        "SELECT project_id,generation,freeze_version,sequence,recorded_by,"
        "authority_version,recorded_at,plan_sha256,justification,"
        "json_array_length(evidence_json,'$.pages') AS pages,"
        "json_extract(evidence_json,?) AS records FROM project_recovery_confirmations "
        "WHERE project_id=? AND generation=? AND freeze_version=? AND sequence=?",
        (
            f"$.pages[{page - 1}]",
            project_id,
            generation,
            row["freeze_version"],
            row["confirmation_sequence"],
        ),
    ).fetchone()
    confirmation = dict(record)
    count = confirmation.pop("pages")
    if page > count:
        raise ConflictError("no such archive page")
    records = json.loads(confirmation.pop("records"))
    return {
        "activation": _receipt(row),
        "confirmation": confirmation,
        "records": records,
        "page": {"number": page, "count": count},
    }


@dataclass(frozen=True)
class Activation:
    project_id: str
    generation: int
    recorded_by: str
    authority_version: int
    freeze_version: int
    confirmation_sequence: int
    plan_sha256: str
    source_id: str

    def __post_init__(self) -> None:
        check_generation(self.generation)
        for name in ("authority_version", "freeze_version", "confirmation_sequence"):
            n = getattr(self, name)
            if type(n) is not int or not 1 <= n < 2**63:
                raise ValidationError(f"expected a positive {name}")
        if not isinstance(self.plan_sha256, str) or not re.fullmatch(
            "[0-9a-f]{64}", self.plan_sha256
        ):
            raise ValidationError("expected the exact confirmed plan SHA-256")

    def replay(self, db: sqlite3.Connection) -> Record | None:
        row = db.execute(
            _ACTIVATION + " WHERE a.project_id=? AND a.generation=?",
            (self.project_id, self.generation),
        ).fetchone()
        if row is None:
            return None
        result = _receipt(row)
        if any(result[k] != v for k, v in vars(self).items()):
            raise ConcurrentUpdateError(
                "generation already archived by a different decision"
            )
        return result

    def confirmed_inputs(self, db: sqlite3.Connection) -> Record:
        # Only the immutable confirmation can supply the observation and choices.
        # Its position as the last decision is checked again under the writer.
        row = db.execute(
            "SELECT preview_json,json_array_length(evidence_json,'$.pages') AS pages "
            "FROM project_recovery_confirmations WHERE project_id=? AND generation=? "
            "AND freeze_version=? AND sequence=? AND plan_sha256=?",
            (
                self.project_id,
                self.generation,
                self.freeze_version,
                self.confirmation_sequence,
                self.plan_sha256,
            ),
        ).fetchone()
        if row is None:
            raise ConcurrentUpdateError("need the exact recovery confirmation")
        preview = json.loads(row["preview_json"])
        # Confirmations made before schema 66 omit the inventory entirely.
        if preview.get("krab_inventory") is None:
            raise ConflictError(
                "record a Krab inventory and confirm a new plan before activation"
            )
        if preview["observation"]["source_id"] != self.source_id:
            raise ConflictError("use the confirmed replacement source")
        plan = preview["succession"]
        return {
            "observation": preview["observation"]["sequence"],
            "choices": Choices.parse(
                self.freeze_version,
                [r["id"] for r in plan["knowledge"]],
                [r["thread_id"] for r in plan["proposals"]],
            ),
            "work_page": review_cursor(self.plan_sha256, row["pages"]),
            "decision_digest": self.plan_sha256,
        }

    def apply(
        self, db: sqlite3.Connection, preview: Record, *, at: str, new_id
    ) -> Record:
        original = preview["observation"]["project_id"]
        successor = new_id("boxp")
        context = new_id("ctx")
        number = self.generation + 1
        db.execute(
            "INSERT INTO project_generations (project_id,generation,started_at) "
            "VALUES (?,?,?)",
            (self.project_id, number, at),
        )
        db.execute(
            "UPDATE projects SET active=0, archived_at=?,updated_at=? WHERE id=?",
            (at, at, original),
        )
        db.execute(
            "INSERT INTO projects (id,root_id,scope_generation,krab_instance_id,"
            "krab_project_id,krab_project_key,display_name,created_at,updated_at) "
            "SELECT ?,?,?,krab_instance_id,krab_project_id,krab_project_key,"
            "display_name,?,? FROM projects WHERE id=?",
            (successor, self.project_id, number, at, at, original),
        )
        db.execute(
            "INSERT INTO project_context_versions "
            "(id,project_id,version,context_json,content_sha256,created_by,created_at) "
            "SELECT ?,?,1,context_json,content_sha256,?,? "
            "FROM project_context_versions WHERE id=?",
            (
                context,
                successor,
                self.recorded_by,
                at,
                preview["observation"]["context_version_id"],
            ),
        )
        proposals = []
        for item in preview["succession"]["proposals"]:
            row = db.execute(
                "SELECT i.source,i.external_id,i.source_updated_at,v.content_json "
                "FROM work_item_versions v JOIN work_items i ON i.id=v.work_item_id "
                "WHERE v.id=?",
                (item["work_item_version_id"],),
            ).fetchone()
            envelope = WorkItemEnvelope.from_mapping(
                json.loads(row["content_json"])
                | {k: row[k] for k in ("source", "external_id", "source_updated_at")}
            )
            work_id, version_id, thread_id = new_id("wki"), new_id("wiv"), new_id("wth")
            WorkItemStorage._import_work_item_in_transaction(
                db,
                project_id=successor,
                envelope=envelope,
                imported_by=self.recorded_by,
                work_item_id=work_id,
                version_id=version_id,
                thread_id=thread_id,
                now=at,
            )
            proposals.append(
                item
                | {
                    "new_work_item_id": work_id,
                    "new_work_item_version_id": version_id,
                    "new_thread_id": thread_id,
                }
            )
        db.execute(
            "INSERT INTO project_recovery_activations "
            "(project_id,generation,freeze_version,confirmation_sequence,recorded_by,"
            "authority_version,activated_at,original_scope_id,successor_scope_id,"
            "context_version_id,proposals_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                self.project_id,
                self.generation,
                self.freeze_version,
                self.confirmation_sequence,
                self.recorded_by,
                self.authority_version,
                at,
                original,
                successor,
                context,
                canonical_json(proposals),
            ),
        )
        return self.replay(db)
