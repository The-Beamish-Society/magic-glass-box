"""Project baseline decisions. Observation, admission and execution are separate."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from ..baseline import GitBaselineObserver, Revision
from ..baseline_delta import describe_baseline
from ..baseline_pages import page_number, render_page, validate_cursor
from ..domain import ValidationError, canonical_json, content_sha256
from ..git_refs import normalize_branch_ref
from .baseline import _record as observation_record
from .baseline_dispatch import notify_affected_runs
from .baseline_review import align_integration
from .errors import ConcurrentUpdateError, ConflictError
from .recovery_activation import initial_baseline
from .recovery_freeze import check_generation, require_unfrozen


def _project(connection: sqlite3.Connection, project_id: str) -> sqlite3.Row:
    row = connection.execute(
        "SELECT c.id, c.project_id, c.context_json, p.scope_generation "
        "FROM project_context_versions c "
        "JOIN current_projects p ON p.id = c.project_id "
        "WHERE p.id = ? AND p.active = 1 ORDER BY c.version DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    if row is None:
        raise ConflictError("project is inactive")
    return row


def _authority(
    connection: sqlite3.Connection, project_id: str, user_id: str
) -> dict[str, Any]:
    row = connection.execute(
        "SELECT * FROM baseline_authority_versions WHERE project_id = ? "
        "AND user_id = ? ORDER BY version DESC LIMIT 1",
        (project_id, user_id),
    ).fetchone()
    if row is None:
        return {
            "project_id": project_id,
            "user_id": user_id,
            "enabled": False,
            "version": 0,
        }
    return dict(row) | {"enabled": bool(row["enabled"])}


def _decision(row: sqlite3.Row, page: int | None = None) -> dict[str, Any]:
    result = dict(row)
    preview = json.loads(result.pop("preview_json"))
    if page is not None:
        preview = render_page(preview, page)
    elif "pages" in preview["delta"]:
        preview = render_page(preview, len(preview["delta"]["pages"]))
    result["preview"] = preview
    return result


def _admitted(connection: sqlite3.Connection, project_id: str) -> dict[str, Any] | None:
    row = connection.execute(
        "SELECT * FROM baseline_decisions WHERE project_id = ? AND decision = 'admit' "
        "ORDER BY sequence DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    return initial_baseline(connection, project_id) if row is None else _decision(row)


def _integration_target(
    connection: sqlite3.Connection, project_id: str, ref: str
) -> tuple[str, int] | None:
    row = connection.execute(
        "SELECT id,version FROM integration_refs "
        "WHERE project_id=? AND integration_ref=?",
        (project_id, ref),
    ).fetchone()
    return None if row is None else (row["id"], row["version"])


def comparison_inputs(
    connection: sqlite3.Connection,
    context: sqlite3.Row,
    *,
    project_id: str,
    source_id: str,
    observation: int,
) -> dict[str, Any]:
    """Evidence shared by normal admission and read-only recovery inspection."""
    ref = normalize_branch_ref(
        json.loads(context["context_json"])["default_branch"],
        field="default_branch",
        allow_short=True,
    )
    row = connection.execute(
        "SELECT * FROM project_observations "
        "WHERE project_id = ? AND source_id = ? AND ref = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (project_id, source_id, ref),
    ).fetchone()
    if (
        row is None
        or row["sequence"] != observation
        or row["context_version_id"] != context["id"]
    ):
        raise ConcurrentUpdateError(
            "need the latest observation for this context and source"
        )
    observed = observation_record(row)
    if observed["classification"] == "unknown":
        raise ConflictError("cannot decide on an incomplete observation")
    last = connection.execute(
        "SELECT MAX(sequence) FROM baseline_decisions WHERE project_id = ?",
        (project_id,),
    ).fetchone()[0]
    admitted = _admitted(connection, project_id)
    prior = None
    if admitted is not None:
        old = admitted["preview"]["observation"]
        prior = {
            "sequence": admitted["sequence"],
            "revision": old["remote"],
            "source_id": old["source_id"],
            "ref": old["ref"],
            "context_version_id": admitted.get("activation", old)["context_version_id"],
        }
    return {
        "observation": observed,
        "prior": prior,
        "last_decision": last,
    }


class BaselineAdmissionStorage:
    def baseline_authority(self, project_key: str, user_handle: str) -> dict[str, Any]:
        project_id = self.get_project(project_key)["scope_id"]
        user_id = self.get_user(user_handle)["id"]
        with self._read_snapshot() as connection:
            self._check_schema_version(connection)
            return _authority(connection, project_id, user_id)

    def set_baseline_authority(
        self,
        project_key: str,
        *,
        user_handle: str,
        enabled: bool,
        expected_version: int,
        changed_by: str,
        generation: int = 1,
    ) -> dict[str, Any]:
        if type(expected_version) is not int or expected_version < 0:
            raise ValidationError("expected version must be a nonnegative integer")
        if type(enabled) is not bool:
            raise ValidationError("enabled must be boolean")
        project_id = self.get_project(project_key)["scope_id"]
        user_id = self.get_user(user_handle)["id"]
        operator = self.get_user(changed_by)["id"]
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._check_schema_version(connection)
            context = _project(connection, project_id)
            check_generation(generation, current=context["scope_generation"])
            self._active_user(connection, operator, role="authority operator")
            if enabled:
                self._active_user(connection, user_id, role="baseline decision maker")
            current = _authority(connection, project_id, user_id)
            if current["version"] != expected_version:
                raise ConcurrentUpdateError("baseline authority changed")
            if current["enabled"] != enabled:
                connection.execute(
                    "INSERT INTO baseline_authority_versions "
                    "(project_id,user_id,version,enabled,changed_by,changed_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (
                        project_id,
                        user_id,
                        expected_version + 1,
                        enabled,
                        operator,
                        self.now(),
                    ),
                )
                current = _authority(connection, project_id, user_id)
            connection.commit()
        return current

    def project_baseline(self, project_key: str) -> dict[str, Any]:
        project_id = self.get_project(project_key)["scope_id"]
        with self._read_snapshot() as connection:
            self._check_schema_version(connection)
            rows = connection.execute(
                "SELECT * FROM baseline_decisions WHERE project_id = ? "
                "ORDER BY sequence DESC LIMIT 20",
                (project_id,),
            )
            return {
                "admitted": _admitted(connection, project_id),
                "decisions": [_decision(row) for row in rows],
            }

    def baseline_anchor(self, project_id: str) -> dict[str, str] | None:
        """Only admitted revisions anchor capacity measurements."""
        with self._read_snapshot() as connection:
            self._check_schema_version(connection)
            admitted = _admitted(connection, project_id)
            return admitted["preview"]["proposed"] if admitted else None

    def baseline_decision_page(
        self, project_key: str, sequence: int, page: int
    ) -> dict[str, Any]:
        if any(type(n) is not int or not 1 <= n < 2**63 for n in (sequence, page)):
            raise ValidationError("provide a positive decision sequence and page")
        project_id = self.get_project(project_key)["scope_id"]
        with self._read_snapshot() as connection:
            self._check_schema_version(connection)
            row = connection.execute(
                "SELECT * FROM baseline_decisions "
                "WHERE project_id = ? AND sequence = ?",
                (project_id, sequence),
            ).fetchone()
            if row is None:
                raise ConflictError("no such baseline decision")
            return _decision(row, page)

    def _baseline_inputs(
        self,
        connection: sqlite3.Connection,
        *,
        project_id: str,
        user_id: str,
        source_id: str,
        observation: int,
    ) -> dict[str, Any]:
        self._check_schema_version(connection)
        context = _project(connection, project_id)
        self._active_user(connection, user_id, role="baseline decision maker")
        authority = _authority(connection, project_id, user_id)
        if not authority["enabled"]:
            raise ConflictError("user lacks project baseline authority")
        return {"authority": authority} | comparison_inputs(
            connection,
            context,
            project_id=project_id,
            source_id=source_id,
            observation=observation,
        )

    def review_project_baseline(
        self,
        project_key: str,
        *,
        observer: GitBaselineObserver,
        observation: int,
        recorded_by: str,
        decision: str | None = None,
        preview_sha256: str | None = None,
        page: str | None = None,
    ) -> dict[str, Any]:
        validate_cursor(page)
        if type(observation) is not int or not 1 <= observation < 2**63:
            raise ValidationError("observation must be a positive SQLite sequence")
        if decision is not None or preview_sha256 is not None:
            if decision not in ("admit", "decline"):
                raise ValidationError("choose admit or decline")
            if not isinstance(preview_sha256, str) or not re.fullmatch(
                "[0-9a-f]{64}", preview_sha256
            ):
                raise ValidationError("expected the exact preview SHA-256")
        keys = dict(
            project_id=self.get_project(project_key)["scope_id"],
            user_id=self.get_user(recorded_by)["id"],
            source_id=observer.source_id,
            observation=observation,
        )
        with self._read_snapshot() as connection:
            inputs = self._baseline_inputs(connection, **keys)
            observed = inputs["observation"]
            if decision == "admit":
                target = _integration_target(
                    connection, keys["project_id"], observed["ref"]
                )

        # Never hold a SQLite lock while reading the repository. Rebuild even
        # on confirmation so disappeared evidence cannot authorize admission.
        prior = inputs["prior"]
        if page is not None and prior is None:
            raise ConflictError("first admission has no comparison to page")
        delta = describe_baseline(
            observer,
            ref=observed["ref"],
            previous=None if prior is None else Revision(**prior["revision"]),
            proposed=Revision(**observed["remote"]),
            paged=page is not None,
        )
        preview = inputs | {
            "proposed": observed["remote"],
            "delta": delta,
            "effects": {
                "admit": "select_proposed_baseline",
                "decline": "retain_current_baseline",
                "changes_running_workspaces": False,
                "authorizes_execution": False,
            },
        }
        preview["preview_sha256"] = content_sha256(canonical_json(preview))
        if page is not None:
            view = render_page(preview, page_number(preview, page))
            if decision is None:
                return view
            if view["page"]["next"] is not None:
                raise ConflictError("finish reviewing all baseline pages first")
        if decision is None:
            return preview
        if preview["preview_sha256"] != preview_sha256:
            raise ConcurrentUpdateError("baseline preview changed, review again")

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if self._baseline_inputs(connection, **keys) != inputs:
                raise ConcurrentUpdateError("baseline decision inputs changed")
            # A concurrent receipt can advance the ref after Git confirmed
            # the tip. Compare its identity and version (including absence)
            # under the writer lock before recording any admission effects.
            if decision == "admit" and target != _integration_target(
                connection, keys["project_id"], observed["ref"]
            ):
                raise ConcurrentUpdateError("integration target changed, observe again")
            require_unfrozen(connection, keys["project_id"])
            row = connection.execute(
                "INSERT INTO baseline_decisions "
                "(project_id, observation_sequence, recorded_by, authority_version, "
                "decision, preview_json, decided_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "RETURNING *",
                (
                    keys["project_id"],
                    observation,
                    keys["user_id"],
                    inputs["authority"]["version"],
                    decision,
                    canonical_json(preview),
                    self.now(),
                ),
            ).fetchone()
            if decision == "admit":
                align_integration(connection, row)
                notify_affected_runs(
                    connection, keys["project_id"], row["sequence"], preview
                )
            connection.commit()
        return _decision(row)
