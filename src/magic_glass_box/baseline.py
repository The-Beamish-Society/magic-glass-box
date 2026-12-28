"""Read immutable repository identities without granting execution authority."""

from __future__ import annotations

import os
import re
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .domain import ValidationError, content_sha256, require_string
from .git_refs import normalize_branch_ref
from .workspace import (
    COMMIT_RE,
    GitObjectMissing,
    GitSnapshotter,
    WorkspaceError,
    validate_git_source,
)


@dataclass(frozen=True)
class Revision:
    head: str
    tree: str


@dataclass(frozen=True)
class Observation:
    baseline_head: str
    baseline_tree: str | None
    previous_remote: Revision | None
    remote: Revision | None
    classification: str
    unavailable: str | None


class BaselineObserver(Protocol):
    source_id: str

    def observe(
        self, *, ref: str, baseline: str, previous: Revision | None
    ) -> Observation: ...


def revision_width(pair: Revision) -> int:
    """Require a canonical commit and tree in the same Git object format."""
    if (
        not isinstance(pair.head, str)
        or not isinstance(pair.tree, str)
        or not COMMIT_RE.fullmatch(pair.head)
        or not COMMIT_RE.fullmatch(pair.tree)
        or len(pair.head) != len(pair.tree)
    ):
        raise WorkspaceError("invalid revision pair")
    return len(pair.head)


def confirm_object_absent(read: Callable[..., str | bytes], head: str) -> None:
    # --ignore-missing can also count a damaged loose object as zero.
    # cat-file -e checks presence without walking the object's parents.
    try:
        read("cat-file", "-e", head)
    except GitObjectMissing:
        return
    raise WorkspaceError("expected a missing Git object")


def _relation(
    read: Callable[..., str], left: str, right: str, *, prior_tip: bool = False
) -> str:
    if left == right:
        return "in_sync"
    try:
        counts = read("rev-list", "--left-right", "--count", f"{left}...{right}")
    except WorkspaceError:
        if not prior_tip:
            raise
        # A failed comparison proves nothing. Confirm the old tip is absent,
        # then require a complete walk from the new tip without ignoring any
        # missing parents. Counting in Git keeps both replies bounded.
        prior = read("rev-list", "--ignore-missing", "--no-walk", "--count", left, "--")
        if prior != "0":
            raise
        confirm_object_absent(read, left)
        reachable = read("rev-list", "--count", right, "--")
        if not re.fullmatch(r"[1-9][0-9]*", reachable):
            raise WorkspaceError("invalid ancestry count") from None
        return "rewritten"
    if not re.fullmatch(r"[0-9]+\t[0-9]+", counts) or counts == "0\t0":
        raise WorkspaceError("invalid ancestry result")
    ahead, behind = counts.split("\t")
    if ahead == "0":
        return "remote_ahead"
    if behind == "0":
        return "local_ahead"
    return "diverged"


class GitBaselineObserver:
    """Observe one explicitly designated bare repository on the controller."""

    def __init__(self, source: Path):
        name = require_string(str(source), field="source", max_bytes=4096)
        # Parent traversal would give one source multiple history streams.
        if not source.is_absolute() or ".." in source.parts:
            raise ValidationError(
                "source must be an absolute repository path without '..' components"
            )
        self.source = source
        self.source_id = "local-git:" + content_sha256(name)

    def observe(
        self, *, ref: str, baseline: str, previous: Revision | None
    ) -> Observation:
        ref = normalize_branch_ref(ref, field="ref")
        if not isinstance(baseline, str) or not COMMIT_RE.fullmatch(baseline):
            raise ValidationError("baseline must be a full lowercase Git object ID")
        remote = None
        baseline_tree = None
        stage = "source"
        try:
            git = GitSnapshotter()
            deadline = time.monotonic() + git.timeout
            validate_git_source(self.source, deadline=deadline)
            with tempfile.TemporaryDirectory(prefix="mgb-observe-") as scratch:
                env = git._environment(Path(scratch))
                # Read parent links from commits. Local grafts or a stale commit
                # graph could otherwise change the reported ancestry.
                env["GIT_GRAFT_FILE"] = os.devnull

                def read(*args: str) -> str:
                    data = git._run(
                        [
                            f"--git-dir={self.source}",
                            "-c",
                            "core.commitGraph=false",
                            *args,
                        ],
                        environment=env,
                        operation="observe project branch",
                        limit=256,
                        deadline=deadline,
                    )
                    return data.removesuffix(b"\n").decode("ascii")

                info = read(
                    "rev-parse",
                    "--is-bare-repository",
                    "--is-shallow-repository",
                    "--show-object-format",
                )
                if info not in ("true\nfalse\nsha1", "true\nfalse\nsha256"):
                    raise WorkspaceError("need a complete bare repository")
                width = 40 if info.endswith("sha1") else 64

                def tree(head: str) -> str:
                    if len(head) != width or not COMMIT_RE.fullmatch(head):
                        raise WorkspaceError("invalid head")
                    if read("cat-file", "-t", head) != "commit":
                        raise WorkspaceError("expected a commit")
                    value = read("rev-parse", "--verify", f"{head}^{{tree}}")
                    if len(value) != width or not COMMIT_RE.fullmatch(value):
                        raise WorkspaceError("invalid tree")
                    return value

                # Read the moving ref once. All other reads use exact object IDs.
                stage = "remote"
                try:
                    head = read("show-ref", "--verify", "--hash", ref)
                    remote = Revision(head, tree(head))
                except (WorkspaceError, UnicodeError):
                    # A deleted ref can leave the comparison commit intact.
                    return Observation(
                        baseline, tree(baseline), previous, None, "unknown", stage
                    )
                stage = "baseline"
                baseline_tree = remote.tree if baseline == head else tree(baseline)
                stage = "history"
                classification = _relation(read, baseline, head)
                if previous is not None and revision_width(previous) != width:
                    # Both current identities are verified. Ancestry across
                    # object formats cannot be inferred from their hashes.
                    return Observation(
                        baseline,
                        baseline_tree,
                        previous,
                        remote,
                        "unknown",
                        "object_format",
                    )
                if (
                    previous is not None
                    and previous.head != head
                    and _relation(read, previous.head, head, prior_tip=True)
                    != "remote_ahead"
                ):
                    classification = "rewritten"
        except (WorkspaceError, OSError, UnicodeError):
            # Git diagnostics may contain repository content and private paths.
            return Observation(
                baseline, baseline_tree, previous, remote, "unknown", stage
            )
        return Observation(
            baseline, baseline_tree, previous, remote, classification, None
        )
