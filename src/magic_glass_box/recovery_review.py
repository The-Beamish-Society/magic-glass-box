"""Read-only recovery evidence. Historical completion and current file state differ."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Any

from .domain import canonical_json, content_sha256
from .storage.errors import ConcurrentUpdateError, ConflictError
from .workspace import MAX_TREE_BYTES, GitSnapshotter, WorkspaceError

MAX_RECORDS = 4096
MAX_BYTES = 4 * 1024 * 1024
PAGE_RECORDS = 64
PAGE_BYTES = 128 * 1024
MAX_BLOBS = 128
MAX_BLOB_BYTES = 8 * 1024 * 1024

Record = dict[str, Any]
Evidence = dict[str, Record | None]


def replacement_paths(
    read: Callable[..., bytes], tree: str, paths: set[str]
) -> Evidence:
    """Measure literal paths without checking out, interpreting or following links."""
    if not paths:
        return {}
    raw = read(
        "ls-tree", "-r", "-t", "-z", "-l", "--full-tree", tree, limit=MAX_TREE_BYTES
    )
    entries = {entry.path: entry for entry in GitSnapshotter._tree_listing(raw, tree)}
    evidence: Evidence = {}
    hashes: dict[str, str] = {}
    remaining = MAX_BLOB_BYTES
    for path in sorted(paths):
        key = PurePosixPath(path)
        entry = entries.get(key)
        if entry is None:
            # An opaque submodule cannot prove deletion of a path inside it.
            if any(p in entries and entries[p].mode == "160000" for p in key.parents):
                evidence[path] = {"unavailable": "inside_submodule"}
            else:
                evidence[path] = None
            continue
        facts: Record = {"mode": entry.mode, "oid": entry.oid}
        evidence[path] = facts
        if entry.mode in ("040000", "160000"):
            continue
        facts["size"] = entry.size
        if entry.oid not in hashes:
            if entry.size > remaining or len(hashes) >= MAX_BLOBS:
                facts["unavailable"] = "over_budget"
                continue
            data = read("cat-file", "blob", entry.oid, limit=entry.size)
            digest = hashlib.new("sha1" if len(tree) == 40 else "sha256")
            digest.update(f"blob {entry.size}\0".encode())
            digest.update(data)
            if len(data) != entry.size or digest.hexdigest() != entry.oid:
                raise WorkspaceError("incomplete replacement blob")
            hashes[entry.oid] = hashlib.sha256(data).hexdigest()
            remaining -= entry.size
        facts["sha256"] = hashes[entry.oid]
    return evidence


def _disposition(expected: Record | None, actual: Record | None) -> str:
    if actual is not None and "unavailable" in actual:
        # An opaque ancestor supplies no evidence about this path. A listed
        # blob still proves existence, mode and length without reading bytes.
        if "mode" in actual and (
            expected is None
            or expected["mode"] != actual["mode"]
            or expected["size"] != actual["size"]
        ):
            return "contradicted"
        return "unknown"
    if expected is None or actual is None:
        matches = expected is actual
    else:
        matches = all(actual.get(k) == v for k, v in expected.items())
    return "confirmed" if matches else "contradicted"


def _attention(record: Record) -> str | None:
    kind, state = record["kind"], record.get("state")
    if (kind, state) in (
        ("krab_operation", "uncertain"),
        ("krab_operation", "unlinked"),
        ("krab_pin", "unresolved"),
        ("krab_reply_hold", "held"),
    ):
        return "krab_reconciliation"
    if kind == "landed_path" and record["disposition"] != "confirmed":
        return "inspect_paths"
    if kind == "escalation" and state in ("pending", "claimed", "exhausted"):
        return "outstanding_reminders"
    if kind == "thread" and state == "active":
        return "open_work"
    if (
        (
            kind in ("interaction", "planning_ruling", "workflow_ruling")
            and state == "open"
        )
        or (kind == "manual_wake" and state in ("requested", "delivered", "escalated"))
        or (kind == "selection" and state == "planned")
    ):
        return "pending_decisions"
    if (kind == "supervisor_action" and state in ("pending", "claimed")) or (
        kind == "provider_recovery" and state == "active"
    ):
        return "scheduled_work"
    if kind == "run" and state in (
        "queued",
        "preparing",
        "running",
        "waiting_for_input",
        "paused",
    ):
        return "unfinished_runs"
    if kind == "queue" and state not in ("cancelled", "landed"):
        return "unfinished_landings"
    if kind in ("closeout", "target_hold") and state == "open":
        return "open_obligations"
    if kind in ("provider_reservation", "worker_storage") or (
        kind == "invocation" and record["outcome"] in ("dispatching", "ambiguous")
    ):
        return "unsettled_resources"
    if kind in (
        "service_operation",
        "provider_effect",
        "landing_plan",
        "provider_landing",
    ) and state in (
        "pending",
        "dispatching",
        "uncertain",
        "retryable",
        "throttled",
    ):
        return "unsettled_effects"
    return None


def settlement_counts(records: list[Record]) -> dict[str, int]:
    """Summarize outstanding records, never infer permission to activate."""
    counts: Counter[str] = Counter()
    for record in records:
        # A status check has no Git evidence. File applicability is only
        # assessed in a full recovery preview.
        if record["kind"] == "landed_path":
            continue
        if record["kind"] == "assignment" and record["state"] == "claimed":
            counts["claimed_assignments"] += 1
        if category := _attention(record):
            counts[category] += 1
        if record["kind"] == "attempt" and record["state"] in ("preparing", "running"):
            counts["active_attempts"] += 1
        if record["kind"] == "supervisor_action" and record["state"] == "claimed":
            counts["claimed_actions"] += 1
    return dict(counts)


def _pages(records: list[Record]) -> list[list[Record]]:
    pages: list[list[Record]] = [[]]
    total = used = 2  # JSON array delimiters
    for row in records:
        size = len(canonical_json(row).encode("utf-8"))
        if size + 2 > PAGE_BYTES:
            raise ConflictError("one work record exceeds the review page limit")
        if len(pages[-1]) >= PAGE_RECORDS or used + size + bool(pages[-1]) > PAGE_BYTES:
            pages.append([])
            used = 2
            total += 2
        cost = size + bool(pages[-1])
        used += cost
        total += cost
        if total > MAX_BYTES:
            raise ConflictError(
                f"work inventory exceeds {MAX_BYTES} bytes after comparison"
            )
        pages[-1].append(row)
    return pages


def review_cursor(digest: str, number: int) -> str:
    if number == 1:
        return "first"
    return content_sha256(f"recovery-page-v1:{digest}:{number}")


def review_page(
    preflight_sha256: str,
    records: list[Record],
    evidence: Evidence,
    cursor: str,
    *,
    capture: Record | None = None,
) -> Record:
    """Recompute the complete review before disclosing even the first page."""
    counts = {"confirmed": 0, "contradicted": 0, "unknown": 0}
    attention: Counter[str] = Counter()
    rows = []
    for record in records:
        if record["kind"] == "landed_path":
            actual = evidence[record["path"]]
            disposition = _disposition(record["expected"], actual)
            record = record | {"actual": actual, "disposition": disposition}
            counts[disposition] += 1
        else:
            # Human statements and historical decisions have no automatic
            # proof of applicability to the replacement, even on a file match.
            record = record | {"disposition": "unknown"}
        action = _attention(record)
        if action:
            attention[action] += 1
            record["attention"] = action
        rows.append(record)

    pages = _pages(rows)
    summary = {
        "preflight_sha256": preflight_sha256,
        "record_count": len(rows),
        "attention": dict(attention),
        "path_counts": counts,
        "scope": (
            "Compare captured file states from landed work only. Keep historical "
            "outcomes. A maintainer must assess discrepancies, prior decisions "
            "and behavior before proposing repairs or continuing work."
        ),
    }
    reviewed = {"reconciliation_v1": summary, "pages": pages}
    digest = content_sha256(canonical_json(reviewed))

    number = 1
    if cursor != "first":
        for number in range(2, len(pages) + 1):
            if review_cursor(digest, number) == cursor:
                break
        else:
            raise ConcurrentUpdateError("work review changed, restart at first")
    final = number == len(pages)
    view = summary | {
        "records": pages[number - 1],
        "page": {
            "number": number,
            "count": len(pages),
            "next": None if final else review_cursor(digest, number + 1),
        },
    }
    if final:
        view["reconciliation_sha256"] = digest
        if capture is not None:
            capture.update(reviewed)
    return view
