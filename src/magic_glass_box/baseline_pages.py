"""Bound an entire comparison as well as each page shown to the operator."""

from __future__ import annotations

import re
from typing import Any

from .domain import ValidationError, content_sha256
from .storage.errors import ConcurrentUpdateError, ConflictError
from .workspace import WorkspaceError

MAX_CHANGED_PATHS = 256
MAX_DIFF_BYTES = 128 * 1024
TOTAL_PATHS = 4096
TOTAL_BYTES = 2 * 1024 * 1024


class ComparisonLimit(WorkspaceError):
    """A complete comparison cannot fit even with paging."""


def capacity(paths: int, raw_bytes: int) -> dict[str, Any]:
    if any(type(n) is not int or n < 0 for n in (paths, raw_bytes)):
        raise ValidationError("provide nonnegative path and raw byte counts")
    if paths > TOTAL_PATHS or raw_bytes > TOTAL_BYTES:
        status = "exceeds_budget"
    elif paths > MAX_CHANGED_PATHS or raw_bytes > MAX_DIFF_BYTES:
        status = "paged"
    elif paths * 5 >= MAX_CHANGED_PATHS * 4 or raw_bytes * 5 >= MAX_DIFF_BYTES * 4:
        status = "near_limit"
    else:
        status = "fits"
    return {
        "status": status,
        "paths": paths,
        "raw_bytes": raw_bytes,
        "remaining_paths": max(0, MAX_CHANGED_PATHS - paths),
        "remaining_bytes": max(0, MAX_DIFF_BYTES - raw_bytes),
        "page_paths": MAX_CHANGED_PATHS,
        "page_bytes": MAX_DIFF_BYTES,
        "max_paths": TOTAL_PATHS,
        "max_bytes": TOTAL_BYTES,
    }


def partition(raw: bytes) -> tuple[list[bytes], dict[str, Any]]:
    """Cut only between whole --raw -z records. Charge both NULs and the header."""
    start = end = count = total = 0
    pages = []
    while end < len(raw):
        header = raw.find(b"\0", end)
        stop = raw.find(b"\0", header + 1) + 1
        if header < 0 or not stop or stop - end > MAX_DIFF_BYTES:
            raise WorkspaceError("invalid diff record")
        total += 1
        if total > TOTAL_PATHS or stop > TOTAL_BYTES:
            raise ComparisonLimit
        if count == MAX_CHANGED_PATHS or stop - start > MAX_DIFF_BYTES:
            pages.append(raw[start:end])
            start = end
            count = 0
        count += 1
        end = stop
    pages.append(raw[start:])
    return pages, capacity(total, len(raw))


def validate_cursor(cursor: str | None) -> None:
    if cursor is not None and (
        not isinstance(cursor, str) or not re.fullmatch("first|[0-9a-f]{64}", cursor)
    ):
        raise ValidationError("page must be first or the preceding page's next value")


def _cursor(digest: str, number: int) -> str:
    return content_sha256(f"baseline-page-v1:{digest}:{number}")


def page_number(preview: dict[str, Any], cursor: str) -> int:
    """Bind a continuation to the entire comparison, actor and authority version."""
    if cursor == "first":
        return 1
    for number in range(2, len(preview["delta"]["pages"]) + 1):
        if _cursor(preview["preview_sha256"], number) == cursor:
            return number
    raise ConcurrentUpdateError("baseline comparison changed, restart at first")


def render_page(preview: dict[str, Any], number: int) -> dict[str, Any]:
    """Only the last page returns the digest for the complete decision."""
    delta = preview["delta"].copy()
    pages = delta.pop("pages", [])
    if not 1 <= number <= len(pages):
        raise ConflictError("no such baseline decision page")
    delta["paths"] = pages[number - 1]
    view = preview | {"delta": delta}
    following = None
    if number < len(pages):
        following = _cursor(view.pop("preview_sha256"), number + 1)
    view["page"] = {"number": number, "count": len(pages), "next": following}
    return view
