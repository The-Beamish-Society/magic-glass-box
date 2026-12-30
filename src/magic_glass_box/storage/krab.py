"""Local provenance for a shared Krab project. No network I/O under a writer."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from typing import Any

from ..domain import canonical_json, content_sha256, validate_krab_id
from ..krab import (
    COMPLETION_POLICIES,
    IDEMPOTENCY_KEY_RE,
    ITEM_STATUS,
    KRAB_HANDLE_RE,
    KrabError,
)
from ..krab_reconciliation import Assignment, ClaimRead, Route
from .errors import ConcurrentUpdateError, ConflictError, KrabUnsettledError
from .recovery_freeze import check_generation, current_event, require_unfrozen

Record = dict[str, Any]


def current_route(db: sqlite3.Connection, key: str) -> Route | None:
    row = db.execute(
        "SELECT p.id,p.scope_generation,p.krab_instance_id,i.name,"
        "p.krab_project_id,p.krab_project_key FROM current_projects p "
        "JOIN krab_instances i ON i.id=p.krab_instance_id WHERE p.krab_project_key=?",
        (key,),
    ).fetchone()
    return Route(*row) if row else None


def check_route(db: sqlite3.Connection, route: Route) -> None:
    if current_route(db, route.key) != route:
        raise ConcurrentUpdateError("Krab project generation changed")


def latest_inventory(db: sqlite3.Connection, scope: str) -> sqlite3.Row | None:
    return db.execute(
        "SELECT i.*, k.handle FROM krab_inventories i "
        "JOIN krab_identities k ON k.id=i.actor_id WHERE i.project_id=? "
        "ORDER BY i.sequence DESC LIMIT 1",
        (scope,),
    ).fetchone()


def inventory_summary(row: sqlite3.Row) -> Record:
    value = json.loads(row["inventory_json"])
    return (
        {
            k: row[k]
            for k in (
                "sequence",
                "sha256",
                "recorded_by",
                "authority_version",
                "freeze_version",
                "observed_at",
            )
        }
        | {
            k: value[k]
            for k in ("scope", "instance", "project_id", "actor_id", "events", "cursor")
        }
        | {"claims": len(value["claims"])}
    )


def verify_assignment(db: sqlite3.Connection, read: ClaimRead) -> None:
    route, claim = read.route, read.assignment
    check_route(db, route)
    if claim.assignee_id is None:
        raise ConflictError("Krab claim has no assignee")
    if route.generation == 1:
        return
    # A higher version alone can still describe an old assignment. Only
    # a witnessed boundary in this scope, or its exact continuation, suffices.
    encoded = canonical_json(asdict(claim))
    if db.execute(
        "SELECT 1 FROM krab_claim_uses WHERE project_id=? AND claim_id=? AND "
        "claim_json=?",
        (route.scope, claim.claim_id, encoded),
    ).fetchone():
        return
    if db.execute(
        "SELECT 1 FROM krab_operations o JOIN krab_receipts r ON r.operation_id=o.id "
        "WHERE o.project_id=? AND o.target_id=? AND o.operation IN ('submit','review') "
        "AND json_extract(r.metadata_json,'$.result_claim')=?",
        (route.scope, claim.claim_id, encoded),
    ).fetchone():
        return
    snapshot = latest_inventory(db, route.scope)
    if snapshot and claim.status == "claimed":
        prior = json.loads(snapshot["inventory_json"])["claims"].get(claim.claim_id)
        if prior and prior == asdict(claim) | {
            "assignee_id": None,
            "status": "available",
            "version": claim.version - 1,
        }:
            return
    raise ConflictError("Krab assignment requires fresh ownership evidence")


def pin_claim(
    db: sqlite3.Connection,
    scope: str,
    owner: str,
    claim_id: str | None,
    identity: str,
    read: ClaimRead | None,
    *,
    predecessor: str | None = None,
) -> None:
    if claim_id is None:
        return
    if predecessor:
        pin = db.execute(
            "SELECT claim_json FROM krab_claim_uses WHERE owner_id=? AND project_id=? "
            "AND claim_id=?",
            (predecessor, scope, claim_id),
        ).fetchone()
        if pin:
            key = db.execute(
                "SELECT krab_project_key FROM projects WHERE id=?", (scope,)
            ).fetchone()[0]
            read = ClaimRead(current_route(db, key), Assignment(**json.loads(pin[0])))
    if read is None:
        # Old local callers may only have a routing hint. Surface it as an
        # unresolved pin. A successor may never rely on that hint.
        generation = db.execute(
            "SELECT scope_generation FROM projects WHERE id=?", (scope,)
        ).fetchone()[0]
        if generation != 1:
            raise ConflictError("Krab assignment requires fresh ownership evidence")
        return
    claim = read.assignment
    if (
        read.route.scope != scope
        or claim.claim_id != claim_id
        or claim.status not in {"claimed", "active"}
    ):
        raise ConflictError("Krab claim does not match this assignment")
    if not db.execute(
        "SELECT 1 FROM krab_identities WHERE id=? AND krab_instance_id=? AND "
        "krab_user_id=?",
        (identity, read.route.instance, claim.assignee_id),
    ).fetchone():
        raise ConflictError("Krab claim assignee does not match the pinned profile")
    verify_assignment(db, read)
    db.execute(
        "INSERT INTO krab_claim_uses VALUES (?,?,?,?)",
        (owner, scope, claim_id, canonical_json(asdict(claim))),
    )


def record_receipt(
    db: sqlite3.Connection,
    operation_id: str,
    at: str,
    *,
    item_id: str | None = None,
    **metadata: Any,
) -> None:
    prior = db.execute(
        "SELECT item_id,metadata_json FROM krab_receipts WHERE operation_id=?",
        (operation_id,),
    ).fetchone()
    if prior:
        stored = json.loads(prior["metadata_json"])
        # A matching response can arrive after an operator has already
        # verified the inbox cursor. Preserve that independent evidence.
        if (
            "observed_through" in stored
            and item_id is None
            and metadata == {"through": stored["through"]}
        ):
            return
        if (item_id, canonical_json(metadata)) != tuple(prior):
            raise ConflictError("Krab replay differs from the recorded receipt")
        return
    db.execute(
        "INSERT INTO krab_receipts VALUES (?,?,?,?)",
        (operation_id, item_id, canonical_json(metadata), at),
    )


def validate_intent(
    operation: str, key: str, session: str | None, target: str | None, data: Record
) -> None:
    """Validate user-supplied fields before putting them in durable metadata."""
    if not isinstance(key, str) or IDEMPOTENCY_KEY_RE.fullmatch(key) is None:
        raise KrabError("invalid idempotency key")
    if operation not in ("session_create", "ack"):
        validate_krab_id(session, "ses")
    if operation in ("status", "reminder") or (
        operation == "send" and target is not None
    ):
        validate_krab_id(target, "itm")
    if operation in ("submit", "review"):
        validate_krab_id(target, "clm")
    if operation in ("send", "submit"):
        handle = data["recipient_handle"]
        if not isinstance(handle, str) or not KRAB_HANDLE_RE.fullmatch(handle):
            raise KrabError("invalid Krab recipient")
    if operation == "status" and data["status"] not in ITEM_STATUS:
        raise KrabError("invalid Krab item status")
    if operation == "review" and data["action"] not in (
        "approved",
        "changes_requested",
    ):
        raise KrabError("invalid Krab review action")
    if operation == "send" and data["policy"] not in COMPLETION_POLICIES:
        raise KrabError("invalid Krab completion policy")
    for field, minimum in (("expected_version", 1), ("through", 0)):
        if field in data and (type(data[field]) is not int or data[field] < minimum):
            raise KrabError("invalid Krab version or cursor")


class KrabStorage:
    def krab_route(self, key: str) -> Route | None:
        with self._read_snapshot() as db:
            return current_route(db, key)

    def successor_claim_items(self, key: str) -> dict[Assignment, str] | None:
        """After recovery only project an exact, unambiguous current run pin."""
        with self._read_snapshot() as db:
            route = current_route(db, key)
            if route is None:
                return {}
            if route.generation == 1:
                return None
            rows = db.execute(
                "SELECT u.claim_json,MIN(w.work_item_id) AS item "
                "FROM krab_claim_uses u "
                "JOIN runs r ON r.id=u.owner_id "
                "JOIN work_item_versions w ON w.id=r.work_item_version_id "
                "WHERE u.project_id=? GROUP BY u.claim_json "
                "HAVING COUNT(DISTINCT w.work_item_id)=1",
                (route.scope,),
            )
            return {Assignment(**json.loads(row[0])): row[1] for row in rows}

    def observe_recovery_krab(self, key, *, generation, recorded_by, read):
        check_generation(generation)
        public = self.get_project(key)["id"]
        user = self.get_user(recorded_by)["id"]

        def inputs(db):
            context, grant = self._recovery_access(db, public, user, generation)
            route = current_route(db, key)
            prior = latest_inventory(db, context["project_id"])
            version = current_event(db, public, generation)["version"]
            return route, grant["version"], version, prior["sequence"] if prior else 0

        with self._read_snapshot() as db:
            before = inputs(db)
        route, authority, version, _ = before
        actor, observed = read(route)
        raw = canonical_json(observed)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if inputs(db) != before:
                raise ConcurrentUpdateError("Krab inventory scope or authority changed")
            db.execute(
                "INSERT INTO krab_inventories "
                "(project_id,actor_id,recorded_by,authority_version,"
                "freeze_version,observed_at,sha256,inventory_json) VALUES "
                "(?,?,?,?,?,?,?,?)",
                (
                    route.scope,
                    actor,
                    user,
                    authority,
                    version,
                    self.now(),
                    content_sha256(raw),
                    raw,
                ),
            )
            result = inventory_summary(latest_inventory(db, route.scope))
            db.commit()
        return result

    def supervisor_reminder_key(self, escalation: Record) -> str:
        """Keep the escalation identity immutable across scheduled deliveries."""
        original = key = escalation["idempotency_key"]
        # Follow only durable capacity refusals, never attempt numbers alone.
        # An unknown outcome or a lost lease must keep the exact previous key.
        with self._read_snapshot() as db:
            for n in range(2, escalation["attempt_count"] + 1):
                if not db.execute(
                    "SELECT 1 FROM krab_operations o JOIN krab_receipts r "
                    "ON r.operation_id=o.id WHERE o.operation='reminder' "
                    "AND o.key_sha256=? "
                    "AND json_extract(o.metadata_json,'$.interaction_id')=? "
                    "AND json_extract(o.metadata_json,'$.run_id')=? "
                    "AND json_extract(r.metadata_json,'$.refused')=1 "
                    "AND json_extract(r.metadata_json,'$.http_status')=429",
                    (
                        content_sha256(key),
                        escalation["subject_id"],
                        escalation["run_id"],
                    ),
                ).fetchone():
                    break
                key = f"{original}:{n}"
        return key

    def observe_krab_ack(
        self, route: Route, actor_id: str, operation_id: str, cursor: int
    ) -> None:
        """The authenticated monotonic cursor can prove the requested effect."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            check_route(db, route)
            row = db.execute(
                "SELECT o.metadata_json FROM krab_operations o LEFT JOIN "
                "krab_receipts r ON r.operation_id=o.id WHERE o.id=? "
                "AND o.project_id=? AND o.instance_id=? AND o.actor_id=? "
                "AND o.operation='ack' AND r.operation_id IS NULL",
                (operation_id, route.scope, route.instance, actor_id),
            ).fetchone()
            if row is None:
                raise ConflictError("no pending acknowledgement for this Krab inbox")
            through = json.loads(row["metadata_json"])["through"]
            if type(cursor) is not int or cursor < through:
                raise ConflictError(
                    "Krab inbox cursor has not reached this acknowledgement"
                )
            record_receipt(
                db, operation_id, self.now(), through=through, observed_through=cursor
            )
            db.commit()

    def begin_krab_operation(
        self,
        route: Route,
        actor_id: str,
        key: str,
        operation: str,
        *,
        session_id: str | None = None,
        target_id: str | None = None,
        claim: ClaimRead | None = None,
        **metadata: Any,
    ) -> str:
        validate_intent(operation, key, session_id, target_id, metadata)
        ident = self.new_id("kro")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            check_route(db, route)
            require_unfrozen(db, route.scope)
            if route.generation > 1:
                # A shared inbox cursor spans generations. Closing a session
                # could also affect unrelated participants and prior deliveries.
                if operation in ("ack", "session_close"):
                    raise ConflictError("shared Krab route requires reconciliation")
                if (
                    operation in ("status", "send")
                    and target_id is not None
                    and not db.execute(
                        "SELECT 1 FROM krab_operations o JOIN krab_receipts r "
                        "ON r.operation_id=o.id WHERE o.project_id=? "
                        "AND o.session_id=? AND r.item_id=?",
                        (route.scope, session_id, target_id),
                    ).fetchone()
                ):
                    raise ConflictError("Krab item has no current delivery binding")
            prior = db.execute(
                "SELECT o.*,r.operation_id,r.metadata_json AS response "
                "FROM krab_operations o LEFT JOIN "
                "krab_receipts r ON r.operation_id=o.id "
                "WHERE o.instance_id=? AND o.actor_id=? AND o.key_sha256=?",
                (route.instance, actor_id, content_sha256(key)),
            ).fetchone()
            if prior:
                request = json.loads(prior["metadata_json"])
                request.pop("claim", None)
                if prior["operation_id"] is None:
                    raise KrabUnsettledError("unsettled Krab operation uses this key")
                result = json.loads(prior["response"])
                if result.get("refused"):
                    raise ConflictError(
                        "Krab refused this key, correct the request and use a new key"
                    )
                if "observed_through" in result:
                    raise ConflictError(
                        "Krab cursor already verified, key cannot be reused"
                    )
                if result.get("unlinked"):
                    raise KrabUnsettledError("delivered Krab question is on hold")
                if (
                    prior["project_id"],
                    prior["operation"],
                    prior["target_id"],
                    prior["session_id"],
                    request,
                ) != (route.scope, operation, target_id, session_id, metadata):
                    raise ConflictError(
                        "unsettled or different Krab operation uses this key"
                    )
                return prior["id"]
            if claim:
                if claim.route != route:
                    raise ConflictError("Krab claim route changed")
                if operation in ("review", "submit"):
                    row = claim.assignment
                    if (
                        row.version != metadata["expected_version"]
                        or row.kind != metadata["claim_kind"]
                    ):
                        raise ConflictError("Krab claim version or kind changed")
                    if operation == "submit" and row.assignee_id != actor_id:
                        raise ConflictError(
                            "Krab claim belongs to a different assignee"
                        )
                if operation in ("question", "reminder"):
                    pin = db.execute(
                        "SELECT claim_json FROM krab_claim_uses WHERE owner_id=?",
                        (metadata["run_id"],),
                    ).fetchone()
                    if pin and pin[0] != canonical_json(asdict(claim.assignment)):
                        raise ConflictError(
                            "Krab assignment changed since run admission"
                        )
                if claim.assignment.assignee_id is not None or route.generation > 1:
                    verify_assignment(db, claim)
                metadata["claim"] = asdict(claim.assignment)
            if (
                operation == "question"
                and not db.execute(
                    "SELECT 1 FROM runs WHERE project_id=? AND id=? AND "
                    "state='running' AND version=?",
                    (route.scope, target_id, metadata["version"]),
                ).fetchone()
            ):
                raise ConcurrentUpdateError("Krab question run changed")
            if (
                operation == "reminder"
                and not db.execute(
                    "SELECT 1 FROM interactions i JOIN runs r ON r.id=i.run_id "
                    "WHERE r.project_id=? AND i.request_item_id=? AND i.state='open'",
                    (route.scope, target_id),
                ).fetchone()
            ):
                raise ConflictError(
                    "Krab reminder no longer belongs to an open interaction"
                )
            if db.execute(
                "SELECT 1 FROM krab_operations o LEFT JOIN krab_receipts r ON "
                "r.operation_id=o.id "
                "WHERE o.project_id=? AND o.operation=? AND o.target_id IS ? AND "
                "(r.operation_id IS NULL OR "
                "json_extract(r.metadata_json,'$.unlinked')=1) "
                "AND (o.operation != 'send' OR "
                "(o.session_id=? AND o.actor_id=? AND "
                "json_extract(o.metadata_json,'$.recipient_handle')=?))",
                (
                    route.scope,
                    operation,
                    target_id,
                    session_id,
                    actor_id,
                    metadata.get("recipient_handle"),
                ),
            ).fetchone():
                raise KrabUnsettledError(
                    "unsettled Krab operation requires reconciliation"
                )
            try:
                db.execute(
                    "INSERT INTO krab_operations VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        ident,
                        route.scope,
                        route.instance,
                        actor_id,
                        content_sha256(key),
                        operation,
                        session_id,
                        target_id,
                        canonical_json(metadata),
                        self.now(),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError("Krab operation key already used") from exc
            db.commit()
        return ident

    def refuse_krab_operation(self, operation_id: str, status: int) -> None:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            # A refusal during an explicit replay cannot undo a verified effect.
            if not db.execute(
                "SELECT 1 FROM krab_receipts WHERE operation_id=?", (operation_id,)
            ).fetchone():
                record_receipt(
                    db, operation_id, self.now(), refused=True, http_status=status
                )
            db.commit()

    def finish_krab_operation(self, operation_id: str, **metadata: Any) -> None:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            record_receipt(db, operation_id, self.now(), **metadata)
            db.commit()
