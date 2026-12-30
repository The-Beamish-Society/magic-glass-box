"""Krab observations. Neither receipts nor activity cursors prove ownership."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Any

from .domain import canonical_json, content_sha256
from .krab import KrabClient, KrabError, KrabHTTPError, WorkClaim
from .storage.errors import ConflictError

MAX_CLAIMS = 4096
MAX_PAGES = 64
PAGE_SIZE = 100
_CAPACITY_REFUSALS = {
    "queue_limit",
    "session_limit",
    "claim_limit",
    "event_limit",
    "rate_limit",
    "reminder_rate_limit",
}


class PreparedWrite:
    """Reserve once, after local validation but before any possible effect."""

    def __init__(self, client: KrabClient, reserve: Callable[[], str] | None = None):
        self.client = client
        self._managed = reserve is not None
        self._operation_id: str | None = None
        if reserve is None:
            return

        def before_send() -> None:
            if self._operation_id is not None:
                raise ConflictError("Krab write already reserved")
            self._operation_id = reserve()

        # The built-in HTTP transport can defer until after serialization.
        # For other transports the method call is the last safe boundary.
        if type(client) is KrabClient:
            self.client = client.for_write(before_send)
        else:
            before_send()

    @contextmanager
    def sending(self, refuse: Callable[[str, int], None]) -> Iterator[KrabClient]:
        """Only a structured, definitive Krab refusal can settle a failed call."""
        try:
            yield self.client
        except KrabHTTPError as exc:
            # A timeout, a server error or a conflicting previous request
            # does not rule out an effect. Never store server-provided text.
            if (
                self._operation_id is not None
                and (
                    exc.status in {400, 401, 403, 404, 405, 409, 412, 413, 415, 422}
                    or (exc.status == 429 and exc.code in _CAPACITY_REFUSALS)
                )
                and re.fullmatch("[a-z][a-z0-9_]*", exc.code)
                and exc.code != "http_error"
                and "idempoten" not in exc.code
            ):
                refuse(self._operation_id, exc.status)
            raise

    @property
    def operation_id(self) -> str | None:
        if self._managed and self._operation_id is None:
            raise ConflictError("Krab write has no reservation")
        return self._operation_id


@dataclass(frozen=True)
class Route:
    scope: str
    generation: int
    instance: str
    instance_name: str
    project_id: str
    key: str


@dataclass(frozen=True)
class Assignment:
    claim_id: str
    kind: str
    reference_sha256: str
    status: str
    version: int
    review_round: int
    assignee_id: str | None

    @classmethod
    def from_claim(cls, claim: WorkClaim) -> Assignment:
        return cls(
            claim.claim_id,
            claim.kind,
            content_sha256(claim.external_id),
            claim.status,
            claim.version,
            claim.review_round,
            claim.assignee.user_id if claim.assignee else None,
        )


@dataclass(frozen=True)
class ClaimRead:
    route: Route
    assignment: Assignment


def verify_project(
    client: KrabClient, route: Route, *, inventory: bool = False
) -> None:
    projects = [p for p in client.projects() if p.project_key == route.key]
    if len(projects) != 1 or projects[0].project_id != route.project_id:
        raise KrabError("Krab project identity changed or is unavailable")
    if inventory and projects[0].role not in ("coordinator", "admin"):
        raise KrabError("Krab reconciliation requires a coordinator or admin")


def assignments(client: KrabClient, route: Route) -> dict[str, Assignment]:
    result: dict[str, Assignment] = {}
    for kind in ("issue", "pull_request"):
        page = client.work_claims(route.key, kind=kind)
        if (page.project_key, page.kind) != (route.key, kind):
            raise KrabError("Krab claim list belongs to another route")
        if len(result) + len(page.claims) > MAX_CLAIMS:
            raise KrabError("Krab claim inventory exceeds the review limit")
        for claim in page.claims:
            if (claim.project_key, claim.kind) != (
                route.key,
                kind,
            ) or claim.claim_id in result:
                raise KrabError("ambiguous Krab claim inventory")
            result[claim.claim_id] = Assignment.from_claim(claim)
    return result


def read_claim(client: KrabClient, route: Route, claim_id: str) -> ClaimRead:
    assignment = assignments(client, route).get(claim_id)
    if assignment is None:
        raise ConflictError("Krab claim unavailable for the registered project")
    return ClaimRead(route, assignment)


def inventory(client: KrabClient, route: Route, actor_id: str) -> dict[str, Any]:
    """Read to an empty page, even after a short page. Never retain display text."""
    verify_project(client, route, inventory=True)
    before = assignments(client, route)
    cursor = 0
    deliveries: dict[str, str] = {}
    events = []
    for _ in range(MAX_PAGES):
        page = client.activity(route.key, after=cursor, limit=PAGE_SIZE, wait=0)
        if (
            page.project_key != route.key
            or page.after != cursor
            or len(page.events) > PAGE_SIZE
        ):
            raise KrabError("invalid Krab activity page")
        for event in page.events:
            if event.event_seq <= cursor or event.project_key != route.key:
                raise KrabError("invalid Krab activity sequence")
            cursor = event.event_seq
            deliveries[str(cursor)] = delivery_digest(
                event.kind,
                event.session_id,
                event.item_id,
                event.actor.user_id,
                event.recipient.user_id,
                event.work_claim.claim_id if event.work_claim else None,
            )
            events.append(
                (
                    cursor,
                    event.kind,
                    event.session_id,
                    event.item_id,
                    event.creator.user_id,
                    event.recipient.user_id,
                    event.actor.user_id,
                    event.work_claim.claim_id if event.work_claim else None,
                    event.current_status,
                    event.version,
                    event.completion_policy,
                )
            )
        if page.next_cursor != cursor:
            raise KrabError("incomplete Krab activity cursor")
        if not page.events:
            break
    else:
        raise KrabError("Krab activity exceeds the review limit")
    if assignments(client, route) != before:
        raise KrabError("Krab assignments changed while reading activity")
    verify_project(client, route, inventory=True)
    return {
        "scope": route.scope,
        "instance": route.instance,
        "project_id": route.project_id,
        "actor_id": actor_id,
        "claims": {key: asdict(value) for key, value in before.items()},
        "events": len(events),
        "cursor": cursor,
        "activity_sha256": content_sha256(canonical_json(events)),
        "deliveries": deliveries,
    }


def delivery_digest(kind, session, item, actor, recipient, claim):
    return content_sha256(
        canonical_json([kind, session, item, actor, recipient, claim])
    )


def _delivered(row: dict[str, Any], observed: dict[str, Any]) -> bool:
    operation = row["operation"]
    if operation in ("session_create", "session_close", "ack"):
        return True
    kind = {"reminder": "item.reminded", "status": "status.changed"}.get(
        operation, "item.created"
    )
    claim = row.get("claim")
    expected = delivery_digest(
        kind,
        row["session_id"],
        row["item_id"],
        row["actor_id"],
        row["recipient_id"],
        claim["claim_id"] if claim else row.get("linked_claim_id"),
    )
    return observed["deliveries"].get(str(row["event_seq"])) == expected


def reconcile_records(
    records: Iterable[dict[str, Any]],
    observed: dict[str, Any],
    transition_rows: Iterable[dict[str, Any]],
) -> Iterator[dict[str, Any]]:
    """Verify every delivery before reducing older receipts to a digest."""
    claims = observed["claims"]
    # Build a version chain only from witnessed submissions and reviews.
    # Ordinary messages and reminders can then be verified one at a time.
    transitions = {
        Assignment(**row["claim"]): Assignment(**row["result_claim"])
        for row in transition_rows
        if row["state"] == "received" and _delivered(row, observed)
    }

    def matches(claim: Assignment) -> bool:
        while claim in transitions:
            after = transitions[claim]
            if after.version != claim.version + 1:
                return False
            claim = after
        return asdict(claim) == claims.get(claim.claim_id)

    for row in records:
        if row["kind"] == "krab_pin":
            current = claims.get(row["claim_id"])
            row["observed_version"] = current["version"] if current else None
            if row["state"] == "verified" and not matches(
                Assignment(
                    row["claim_id"],
                    row["claim_kind"],
                    row["reference_sha256"],
                    row["claim_status"],
                    row["claim_version"],
                    row["review_round"],
                    row["assignee_id"],
                )
            ):
                row["state"] = "unresolved"
        elif row["kind"] == "krab_operation" and row["state"] == "received":
            if not _delivered(row, observed) or (
                row.get("claim") and not matches(Assignment(**row["claim"]))
            ):
                row["state"] = "uncertain"
        yield row
