"""Human judgments about one admitted change. None of these operations run Git."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..domain import (
    ProjectContext,
    ValidationError,
    canonical_json,
    content_sha256,
    require_string,
)
from .baseline_admission import _authority, _project
from .errors import ConcurrentUpdateError, ConflictError, NotFoundError
from .recovery_freeze import require_unfrozen

DISPOSITIONS = (
    "unaffected",
    "context_refresh_required",
    "candidate_refresh_required",
    "stop",
    "owner_ruling_required",
)
Record = dict[str, Any]


def _reason(value: str) -> str:
    value = require_string(value, field="reason", max_bytes=2048)
    if not value.strip():
        raise ValidationError("a reason is required")
    return value


def _current(db: sqlite3.Connection, project: str, sequence: int) -> Record:
    if type(sequence) is not int or not 1 <= sequence < 2**63:
        raise ValidationError("provide a positive admission sequence")
    row = db.execute(
        """
        SELECT d.sequence, d.observation_sequence,
            json_extract(o.facts_json,'$.remote') AS admitted
        FROM baseline_decisions d JOIN project_observations o ON
            o.sequence=d.observation_sequence
        WHERE d.project_id=? AND d.decision='admit' ORDER BY d.sequence DESC LIMIT 1
    """,
        (project,),
    ).fetchone()
    if not row or row["sequence"] != sequence:
        raise ConcurrentUpdateError("the admitted baseline changed")
    return {
        "decision_sequence": sequence,
        "observation_sequence": row["observation_sequence"],
        "admitted": json.loads(row["admitted"]),
    }


def _proposal(db: sqlite3.Connection, project: str, digest: str) -> Record:
    row = db.execute(
        "SELECT proposal_json, created_at FROM baseline_amendments WHERE "
        "project_id=? AND proposal_sha256=?",
        (project, digest),
    ).fetchone()
    if row is None:
        raise ConflictError("no matching amendment for this project")
    resolved = db.execute(
        "SELECT * FROM baseline_amendment_decisions WHERE proposal_sha256=?", (digest,)
    ).fetchone()
    return json.loads(row["proposal_json"]) | {
        "proposal_sha256": digest,
        "created_at": row["created_at"],
        "resolution": dict(resolved) if resolved else None,
    }


def _target(db: sqlite3.Connection, policy_id: str) -> sqlite3.Row:
    row = db.execute(
        "SELECT project_id,work_thread_id FROM integration_gate_policies WHERE id=?",
        (policy_id,),
    ).fetchone()
    if row is None:
        raise NotFoundError("gate policy not found")
    return row


class BaselineRulings:
    def _baseline_actor(
        self, db: sqlite3.Connection, project: str, user: str
    ) -> tuple[sqlite3.Row, int]:
        self._active_user(db, user, role="baseline reviewer")
        context = _project(db, project)
        grant = _authority(db, project, user)
        if not grant["enabled"]:
            raise ConflictError("user lacks project baseline authority")
        require_unfrozen(db, project)
        return context, grant["version"]

    def record_baseline_disposition(
        self,
        policy_id: str,
        *,
        decision_sequence: int,
        expected_version: int,
        disposition: str,
        reason: str,
        recorded_by: str,
    ) -> Record:
        if disposition not in DISPOSITIONS:
            raise ValidationError("unknown baseline disposition")
        if type(expected_version) is not int or not 0 <= expected_version < 2**63 - 1:
            raise ValidationError("provide a nonnegative disposition version")
        user = self.get_user(recorded_by)["id"]
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            target = _target(db, policy_id)
            thread = target["work_thread_id"]
            project = target["project_id"]
            context, grant = self._baseline_actor(db, project, user)
            _current(db, project, decision_sequence)
            current = db.execute(
                "SELECT COALESCE(MAX(version),0) FROM baseline_dispositions "
                "WHERE work_thread_id=?",
                (thread,),
            ).fetchone()[0]
            if current != expected_version:
                raise ConcurrentUpdateError("baseline disposition changed")
            row = db.execute(
                """INSERT INTO baseline_dispositions
                (work_thread_id,version,policy_id,decision_sequence,
                 context_version_id,disposition,reason,recorded_by,
                 authority_version,recorded_at)
                VALUES (?,?,?,?,?,?,?,?,?,?) RETURNING *""",
                (
                    thread,
                    current + 1,
                    policy_id,
                    decision_sequence,
                    context["id"],
                    disposition,
                    _reason(reason),
                    user,
                    grant,
                    self.now(),
                ),
            ).fetchone()
            db.commit()
            return dict(row)

    def baseline_dispositions(self, policy_id: str) -> list[Record]:
        with self._read_snapshot() as db:
            thread = _target(db, policy_id)["work_thread_id"]
            return [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM baseline_dispositions WHERE work_thread_id=? "
                    "ORDER BY version DESC LIMIT 100",
                    (thread,),
                )
            ]

    def propose_baseline_amendment(
        self,
        project_key: str,
        *,
        decision_sequence: int,
        context_version_id: str,
        amendment: dict[str, Any],
        reason: str,
        recorded_by: str,
    ) -> Record:
        """Amend prose while keeping repository and execution settings pinned."""
        if (
            not isinstance(amendment, dict)
            or not amendment
            or amendment.keys() - {"purpose", "instructions"}
        ):
            raise ValidationError("amend purpose or instructions only")
        project = self.get_project(project_key)["scope_id"]
        user = self.get_user(recorded_by)["id"]
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            context, grant = self._baseline_actor(db, project, user)
            anchor = _current(db, project, decision_sequence)
            if context_version_id != context["id"]:
                raise ConcurrentUpdateError("project context changed")
            original = json.loads(context["context_json"])
            proposed = ProjectContext.from_mapping(original | amendment)
            if proposed.to_dict() == original:
                raise ValidationError("amendment must change the project context")
            payload = canonical_json(
                anchor
                | {
                    "project_id": project,
                    "source_context_id": context_version_id,
                    "recorded_by": user,
                    "authority_version": grant,
                    "reason": _reason(reason),
                    "context": proposed.to_dict(),
                }
            )
            digest = content_sha256(payload)
            db.execute(
                """INSERT INTO baseline_amendments
                (proposal_sha256,project_id,decision_sequence,source_context_id,
                 proposal_json,created_at)
                VALUES (?,?,?,?,?,?) ON CONFLICT(proposal_sha256) DO NOTHING""",
                (
                    digest,
                    project,
                    decision_sequence,
                    context_version_id,
                    payload,
                    self.now(),
                ),
            )
            result = _proposal(db, project, digest)
            db.commit()
            return result

    def baseline_amendments(
        self, project_key: str, *, proposal_sha256: str | None = None
    ) -> list[Record]:
        project = self.get_project(project_key)["scope_id"]
        with self._read_snapshot() as db:
            if proposal_sha256 is not None:
                return [_proposal(db, project, proposal_sha256)]
            rows = db.execute(
                "SELECT proposal_sha256 FROM baseline_amendments WHERE "
                "project_id=? ORDER BY rowid DESC LIMIT 20",
                (project,),
            )
            return [_proposal(db, project, row[0]) for row in rows]

    def resolve_baseline_amendment(
        self,
        project_key: str,
        *,
        proposal_sha256: str,
        decision: str,
        reason: str,
        recorded_by: str,
    ) -> Record:
        if decision not in ("accept", "decline"):
            raise ValidationError("choose accept or decline")
        project = self.get_project(project_key)["scope_id"]
        user = self.get_user(recorded_by)["id"]
        reason = _reason(reason)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            context, grant = self._baseline_actor(db, project, user)
            proposal = _proposal(db, project, proposal_sha256)
            previous = proposal["resolution"]
            if previous:
                if (
                    previous["decision"],
                    previous["recorded_by"],
                    previous["reason"],
                ) != (decision, user, reason):
                    raise ConflictError("amendment already resolved")
                return proposal
            _current(db, project, proposal["decision_sequence"])
            if context["id"] != proposal["source_context_id"]:
                raise ConcurrentUpdateError("project context changed")
            now = self.now()
            revision = None
            if decision == "accept":
                revision = self.new_id("ctx")
                proposed = ProjectContext.from_mapping(proposal["context"])
                try:
                    self._insert_project_context(
                        db, project, revision, proposed, user, now
                    )
                except sqlite3.IntegrityError as exc:
                    raise ConflictError(
                        "identical project context already exists"
                    ) from exc
            db.execute(
                """INSERT INTO baseline_amendment_decisions
                (proposal_sha256,decision,context_version_id,reason,
                 recorded_by,authority_version,recorded_at)
                VALUES (?,?,?,?,?,?,?)""",
                (proposal_sha256, decision, revision, reason, user, grant, now),
            )
            result = _proposal(db, project, proposal_sha256)
            db.commit()
            return result
