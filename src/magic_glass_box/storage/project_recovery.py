"""Project recovery decisions, including a separately authorized activation."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from ..baseline import GitBaselineObserver, Revision
from ..baseline_delta import recovery_evidence
from ..baseline_pages import validate_cursor
from ..domain import ValidationError, canonical_json, content_sha256, require_string
from ..recovery_review import review_page, settlement_counts
from . import recovery_activation
from . import recovery_confirmation as succession
from .baseline_admission import _project, comparison_inputs
from .errors import ConcurrentUpdateError, ConflictError
from .krab import current_route, inventory_summary, latest_inventory
from .recovery_freeze import check_generation, current_event, record_event
from .recovery_records import work_records


def _current_context(connection: sqlite3.Connection, public_id: str) -> sqlite3.Row:
    scope = connection.execute(
        "SELECT id FROM current_projects WHERE public_id=?", (public_id,)
    ).fetchone()
    # A recovery decision needs the current scope in this transaction.
    # A writer between archive and replacement must never fall back to
    # the public ID, which still identifies the original project's row.
    if scope is None:
        raise ConflictError("project has no current scope")
    return _project(connection, scope["id"])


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
        check_generation(generation)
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
            _current_context(connection, project_id)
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

    def _recovery_access(
        self,
        connection: sqlite3.Connection,
        project_id: str,
        user_id: str,
        generation: int,
    ) -> tuple[sqlite3.Row, dict[str, Any]]:
        self._check_schema_version(connection)
        context = _current_context(connection, project_id)
        self._active_user(connection, user_id, role="recovery operator")
        grant = _authority(connection, project_id, user_id)
        if grant["generation"] != generation:
            raise ConcurrentUpdateError("project generation changed")
        if not grant["enabled"]:
            raise ConflictError("user lacks project recovery authority")
        return context, grant

    def recovery_status(
        self, project_key: str, *, generation: int, recorded_by: str
    ) -> dict[str, Any]:
        check_generation(generation)
        project_id = self.get_project(project_key)["id"]
        user_id = self.get_user(recorded_by)["id"]
        with self._read_snapshot() as connection:
            context, _ = self._recovery_access(
                connection, project_id, user_id, generation
            )
            event = current_event(connection, project_id, generation)
            if event["frozen"]:
                if receipt := succession.confirmation(connection, event):
                    event["last_confirmation"] = receipt
                try:
                    records = work_records(connection, context["project_id"])
                except ConflictError:
                    # Growth past the review budget cannot hide the version
                    # needed to abandon the freeze. Null means unavailable.
                    event["settlement"] = None
                else:
                    event["settlement"] = settlement_counts(records)
            return event

    def abandon_project_recovery(
        self,
        project_key: str,
        *,
        generation: int,
        recorded_by: str,
        expected_version: int,
        reason: str,
    ) -> dict[str, Any]:
        check_generation(generation)
        if type(expected_version) is not int or not 1 <= expected_version < 2**63:
            raise ValidationError("expected version must be a positive SQLite integer")
        if not require_string(reason, field="reason", max_bytes=2048).strip():
            raise ValidationError("reason must contain non-whitespace text")
        project_id = self.get_project(project_key)["id"]
        user_id = self.get_user(recorded_by)["id"]
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            _, grant = self._recovery_access(
                connection, project_id, user_id, generation
            )
            event = current_event(connection, project_id, generation)
            if event["version"] != expected_version:
                raise ConcurrentUpdateError("recovery freeze changed")
            if not event["frozen"]:
                raise ConflictError("project is not frozen")
            result = record_event(
                connection,
                grant,
                version=expected_version + 1,
                at=self.now(),
                reason=reason,
            )
            connection.commit()
            return result

    def preview_project_recovery(
        self, project_key: str, **inputs: Any
    ) -> dict[str, Any]:
        return self._evaluate_project_recovery(
            project_key, decision_digest=None, choices=None, **inputs
        )

    def freeze_project_recovery(
        self,
        project_key: str,
        *,
        reconciliation_sha256: str,
        work_page: str,
        **inputs: Any,
    ) -> dict[str, Any]:
        if not isinstance(reconciliation_sha256, str) or not re.fullmatch(
            "[0-9a-f]{64}", reconciliation_sha256
        ):
            raise ValidationError("expected the exact work reconciliation SHA-256")
        if work_page is None:
            raise ValidationError("the final work page is required")
        return self._evaluate_project_recovery(
            project_key,
            decision_digest=reconciliation_sha256,
            choices=None,
            work_page=work_page,
            **inputs,
        )

    def plan_project_recovery(
        self,
        project_key: str,
        *,
        expected_version: int,
        carry: tuple[str, ...] | list[str] = (),
        propose_threads: tuple[str, ...] | list[str] = (),
        **inputs: Any,
    ) -> dict[str, Any]:
        return self._evaluate_project_recovery(
            project_key,
            choices=succession.Choices.parse(expected_version, carry, propose_threads),
            decision_digest=None,
            reason=None,
            restoration_attempts=None,
            **inputs,
        )

    def confirm_project_recovery(
        self,
        project_key: str,
        *,
        expected_version: int,
        plan_sha256: str,
        justification: str,
        carry: tuple[str, ...] | list[str] = (),
        propose_threads: tuple[str, ...] | list[str] = (),
        **inputs: Any,
    ) -> dict[str, Any]:
        if not isinstance(plan_sha256, str) or not re.fullmatch(
            "[0-9a-f]{64}", plan_sha256
        ):
            raise ValidationError("expected the exact successor plan SHA-256")
        if not require_string(
            justification, field="justification", max_bytes=2048
        ).strip():
            raise ValidationError("justification must contain non-whitespace text")
        return self._evaluate_project_recovery(
            project_key,
            choices=succession.Choices.parse(expected_version, carry, propose_threads),
            decision_digest=plan_sha256,
            justification=justification,
            reason=None,
            restoration_attempts=None,
            **inputs,
        )

    def recovery_archive(
        self, project_key: str, *, generation: int, recorded_by: str, page: int = 1
    ) -> dict[str, Any]:
        project = self.get_project(project_key)
        actor = self.get_user(recorded_by)["id"]
        with self._read_snapshot() as db:
            self._recovery_access(db, project["id"], actor, project["generation"])
            return recovery_activation.archive(db, project["id"], generation, page)

    def activate_project_recovery(
        self,
        project_key: str,
        *,
        observer: GitBaselineObserver,
        inventory_reader,
        generation: int,
        recorded_by: str,
        expected_version: int,
        confirmation: int,
        plan_sha256: str,
        authority_version: int,
    ) -> dict[str, Any]:
        request = recovery_activation.Activation(
            project_id=self.get_project(project_key)["id"],
            generation=generation,
            recorded_by=self.get_user(recorded_by)["id"],
            authority_version=authority_version,
            freeze_version=expected_version,
            confirmation_sequence=confirmation,
            plan_sha256=plan_sha256,
            source_id=observer.source_id,
        )
        with self._read_snapshot() as db:
            self._check_schema_version(db)
            self._active_user(db, request.recorded_by, role="recovery operator")
            if receipt := request.replay(db):
                return receipt
            self._recovery_access(
                db, request.project_id, request.recorded_by, generation
            )
            inputs = request.confirmed_inputs(db)
        return self._evaluate_project_recovery(
            project_key,
            request,
            observer=observer,
            inventory_reader=inventory_reader,
            generation=generation,
            recorded_by=recorded_by,
            reason=None,
            restoration_attempts=None,
            **inputs,
        )

    def _evaluate_project_recovery(
        self,
        project_key: str,
        activation: recovery_activation.Activation | None = None,
        /,
        *,
        decision_digest: str | None,
        choices: succession.Choices | None,
        justification: str | None = None,
        observer: GitBaselineObserver,
        observation: int,
        generation: int,
        recorded_by: str,
        reason: str | None,
        restoration_attempts: str | None,
        work_page: str | None = None,
        inventory_reader=None,
    ) -> dict[str, Any]:
        validate_cursor(work_page)
        check_generation(generation)
        if type(observation) is not int or not 1 <= observation < 2**63:
            raise ValidationError("observation must be a positive SQLite sequence")
        notes = {}
        if choices is None:
            notes = {"reason": reason, "restoration_attempts": restoration_attempts}
        elif work_page is None:
            raise ValidationError("a successor plan requires a work page")
        for field, text in notes.items():
            if not require_string(text, field=field, max_bytes=2048).strip():
                raise ValidationError(f"{field} must contain non-whitespace text")
        project_id = self.get_project(project_key)["id"]
        user_id = self.get_user(recorded_by)["id"]

        def inputs(connection: sqlite3.Connection) -> dict[str, Any]:
            context, grant = self._recovery_access(
                connection, project_id, user_id, generation
            )
            event = current_event(connection, project_id, generation)
            if activation:
                if grant["version"] != activation.authority_version:
                    raise ConcurrentUpdateError("activation grant changed")
                confirmed = succession.confirmation(connection, event)
                if (
                    not event["frozen"]
                    or confirmed is None
                    or confirmed["sequence"] != activation.confirmation_sequence
                ):
                    raise ConcurrentUpdateError(
                        "need the latest confirmation on the frozen generation"
                    )
                # The plan digest binds the confirming grant. The operator making
                # the separate activation decision can have a different grant.
                _, grant = self._recovery_access(
                    connection, project_id, confirmed["recorded_by"], generation
                )
            inventory = latest_inventory(connection, context["project_id"])
            snapshot = {
                "krab_inventory": inventory_summary(inventory) if inventory else None,
                "authority": grant,
                "freeze_version": event["version"],
                "frozen": event["frozen"],
            } | comparison_inputs(
                connection,
                context,
                project_id=context["project_id"],
                source_id=observer.source_id,
                observation=observation,
            )
            if snapshot["prior"] is None:
                raise ConflictError("use ordinary first admission for a new project")
            if choices is not None:
                snapshot.update(
                    succession.frozen_inputs(connection, event, snapshot, choices)
                )
                if activation:
                    # Replay the review as it stood just before this exact decision.
                    snapshot["previous_confirmation"] = (
                        activation.confirmation_sequence - 1
                    )
            if work_page is not None:
                snapshot["records"] = work_records(connection, context["project_id"])
            return snapshot

        with self._read_snapshot() as connection:
            if activation and (receipt := activation.replay(connection)):
                return receipt
            before = inputs(connection)
            route = current_route(connection, project_key)
            inventory = latest_inventory(connection, route.scope)

        if choices is None and decision_digest is not None and before["frozen"]:
            raise ConflictError("project is already frozen")
        observed = before["observation"]
        evidence = recovery_evidence(
            observer,
            ref=observed["ref"],
            previous=Revision(**before["prior"]["revision"]),
            proposed=Revision(**observed["remote"]),
            work_paths={
                r["path"]
                for r in before.get("records", [])
                if r["kind"] == "landed_path"
            },
        )
        preflight = before.copy()
        records = preflight.pop("records", [])
        replacements = evidence.pop("replacement_paths", {})
        preview = (
            preflight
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
        if choices is not None:
            records = succession.prepare(preview, records, choices)
        preview["recovery_preview_sha256"] = content_sha256(canonical_json(preview))
        reviewed: dict[str, Any] = {}
        if work_page is not None:
            review = review_page(
                preview["recovery_preview_sha256"],
                records,
                replacements,
                work_page,
                capture=reviewed
                if choices is not None and decision_digest is not None
                else None,
            )
            if decision_digest is None:
                preview["review"] = review
                if choices is not None and review["page"]["next"] is None:
                    preview["plan_sha256"] = review.pop("reconciliation_sha256")
            elif review["page"]["next"] is not None:
                raise ConflictError("finish reviewing all work pages first")
            elif review["reconciliation_sha256"] != decision_digest:
                raise ConcurrentUpdateError("recovery review changed, restart at first")

        if decision_digest is not None and choices is not None:
            if preview["succession"]["counts"].get("settle"):
                raise ConflictError(
                    "settle active work and outstanding effects before confirmation"
                )
            if not activation:
                # Serialize the bounded evidence outside the writer transaction.
                preview_json = canonical_json(preview)
                evidence_json = canonical_json(reviewed)

        # Recheck the shared route before the last Git read on activation.
        if activation:
            self._recheck_inventory(inventory_reader, route, inventory)

        if decision_digest is not None:
            # Rendering can be slow. Recheck the branch and evidence gap again
            # before acquiring the writer lock, without rereading work blobs.
            recovery_evidence(
                observer,
                ref=observed["ref"],
                previous=Revision(**before["prior"]["revision"]),
                proposed=Revision(**observed["remote"]),
            )

        # A prior offline freeze stays reviewable. Only a new, witnessed
        # inventory can establish whether the shared route was actually empty.
        if not activation and inventory and work_page is not None:
            self._recheck_inventory(inventory_reader, route, inventory)

        # No Git commands inside the write transaction. Serialize the complete
        # authority and inventory recheck with all starts and dispatch decisions.
        with self._connection() as connection:
            connection.execute(
                "BEGIN" if decision_digest is None else "BEGIN IMMEDIATE"
            )
            if activation and (receipt := activation.replay(connection)):
                return receipt
            if inputs(connection) != before:
                raise ConcurrentUpdateError(
                    "recovery preview inputs changed, review again"
                )
            if decision_digest is None:
                return preview
            if activation:
                result = activation.apply(
                    connection, preview, at=self.now(), new_id=self.new_id
                )
                connection.commit()
                return result
            if choices is not None:
                result = succession.record_confirmation(
                    connection,
                    preview,
                    plan_sha256=decision_digest,
                    justification=justification,
                    at=self.now(),
                    preview_json=preview_json,
                    evidence_json=evidence_json,
                )
                connection.commit()
                return result
            result = record_event(
                connection,
                before["authority"],
                version=before["freeze_version"] + 1,
                at=self.now(),
                reason=reason,
                preview=preview,
                digest=decision_digest,
            )
            connection.commit()
            return result

    @staticmethod
    def _recheck_inventory(inventory_reader, route, inventory):
        if inventory_reader is None:
            raise ConflictError("Krab inventory needs an authenticated recheck")
        actor, fresh = inventory_reader(route, inventory["handle"])
        if (
            actor != inventory["actor_id"]
            or content_sha256(canonical_json(fresh)) != inventory["sha256"]
        ):
            raise ConcurrentUpdateError(
                "Krab inventory changed, observe and review again"
            )
