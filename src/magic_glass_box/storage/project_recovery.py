"""Project-scoped disaster recovery. No activation or baseline writes here."""

from __future__ import annotations

import sqlite3
from typing import Any

from ..baseline import GitBaselineObserver, Revision
from ..baseline_delta import recovery_evidence
from ..domain import ValidationError, canonical_json, content_sha256, require_string
from .baseline_admission import _project, comparison_inputs
from .errors import ConcurrentUpdateError, ConflictError


def _authority(
    connection: sqlite3.Connection, project_id: str, user_id: str
) -> dict[str, Any]:
    # Only activated generations belong in project_generations. A proposal
    # must never become the current generation simply by being inspected.
    row = connection.execute(
        "SELECT * FROM project_generations WHERE project_id = ? "
        "ORDER BY generation DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    if row is None:
        raise ConflictError("project has no current generation")
    generation = row["generation"]
    grant = connection.execute(
        "SELECT * FROM recovery_authority_versions WHERE project_id = ? "
        "AND generation = ? AND user_id = ? ORDER BY version DESC LIMIT 1",
        (project_id, generation, user_id),
    ).fetchone()
    if grant is not None:
        return dict(grant) | {"enabled": bool(grant["enabled"])}
    return {
        "project_id": project_id,
        "generation": generation,
        "user_id": user_id,
        "version": 0,
        "enabled": False,
    }


def _check_generation(generation: int) -> None:
    if type(generation) is not int or not 1 <= generation < 2**63:
        raise ValidationError("generation must be a positive SQLite integer")


class ProjectRecoveryStorage:
    def recovery_authority(self, project_key: str, user_handle: str) -> dict[str, Any]:
        project_id = self.get_project(project_key)["id"]
        user_id = self.get_user(user_handle)["id"]
        with self._read_snapshot() as connection:
            self._check_schema_version(connection)
            return _authority(connection, project_id, user_id)

    def set_recovery_authority(
        self,
        project_key: str,
        *,
        user_handle: str,
        generation: int,
        enabled: bool,
        expected_version: int,
        changed_by: str,
    ) -> dict[str, Any]:
        _check_generation(generation)
        if type(enabled) is not bool:
            raise ValidationError("enabled must be boolean")
        if type(expected_version) is not int or not 0 <= expected_version < 2**63:
            raise ValidationError(
                "expected version must be a nonnegative SQLite integer"
            )
        project_id = self.get_project(project_key)["id"]
        user_id = self.get_user(user_handle)["id"]
        operator = self.get_user(changed_by)["id"]
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._check_schema_version(connection)
            _project(connection, project_id)
            self._active_user(connection, operator, role="authority operator")
            if enabled:
                self._active_user(connection, user_id, role="recovery operator")
            current = _authority(connection, project_id, user_id)
            if (
                current["generation"] != generation
                or current["version"] != expected_version
            ):
                raise ConcurrentUpdateError(
                    "project generation or recovery authority changed"
                )
            if current["enabled"] != enabled:
                connection.execute(
                    "INSERT INTO recovery_authority_versions "
                    "(project_id, generation, user_id, version, "
                    "enabled, changed_by, changed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        project_id,
                        generation,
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

    def preview_project_recovery(
        self,
        project_key: str,
        *,
        observer: GitBaselineObserver,
        observation: int,
        generation: int,
        recorded_by: str,
        reason: str,
        restoration_attempts: str,
    ) -> dict[str, Any]:
        _check_generation(generation)
        if type(observation) is not int or not 1 <= observation < 2**63:
            raise ValidationError("observation must be a positive SQLite sequence")
        notes = {"reason": reason, "restoration_attempts": restoration_attempts}
        for field, text in notes.items():
            if not require_string(text, field=field, max_bytes=2048).strip():
                raise ValidationError(f"{field} must contain non-whitespace text")
        project_id = self.get_project(project_key)["id"]
        user_id = self.get_user(recorded_by)["id"]

        def inputs() -> dict[str, Any]:
            with self._read_snapshot() as connection:
                self._check_schema_version(connection)
                context = _project(connection, project_id)
                self._active_user(connection, user_id, role="recovery operator")
                grant = _authority(connection, project_id, user_id)
                if grant["generation"] != generation:
                    raise ConcurrentUpdateError("project generation changed")
                if not grant["enabled"]:
                    raise ConflictError("user lacks project recovery authority")
                return {"authority": grant} | comparison_inputs(
                    connection,
                    context,
                    project_id=project_id,
                    source_id=observer.source_id,
                    observation=observation,
                )

        before = inputs()
        if before["prior"] is None:
            raise ConflictError("use ordinary first admission for a new project")
        observed = before["observation"]
        evidence = recovery_evidence(
            observer,
            ref=observed["ref"],
            previous=Revision(**before["prior"]["revision"]),
            proposed=Revision(**observed["remote"]),
        )
        if inputs() != before:
            raise ConcurrentUpdateError("recovery preview inputs changed, review again")
        preview = (
            before
            | notes
            | evidence
            | {
                "proposed": observed["remote"],
                "effects": {
                    "review_only": True,
                    "changes_baseline": False,
                    "archives_project": False,
                    "activates_successor": False,
                    "starts_work": False,
                },
            }
        )
        preview["recovery_preview_sha256"] = content_sha256(canonical_json(preview))
        return preview
