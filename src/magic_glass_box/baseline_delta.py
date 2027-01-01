"""Bounded metadata for a human baseline decision. Never check out either tree."""

from __future__ import annotations

import os
import re
import tempfile
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .baseline import (
    GitBaselineObserver,
    Revision,
    confirm_object_absent,
    revision_width,
)
from .baseline_pages import (
    MAX_CHANGED_PATHS,
    MAX_DIFF_BYTES,
    TOTAL_BYTES,
    ComparisonLimit,
    partition,
)
from .git_refs import normalize_branch_ref
from .recovery_review import replacement_paths
from .storage.errors import ConflictError
from .workspace import (
    COMMIT_RE,
    GitOutputLimitError,
    GitSnapshotter,
    WorkspaceError,
    validate_git_source,
)

MAX_FACT_BYTES = 512 * 1024
_ROOT_FILES = ("pyproject.toml", "uv.lock", ".python-version", "Dockerfile")
_Read = Callable[..., bytes]


class _PathLimitError(WorkspaceError):
    """The complete change list would exceed the review budget."""


def _field(value: object, pattern: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) > 160
        or not re.fullmatch(pattern, value)
    ):
        raise ValueError
    return value


def _items(value: object) -> list:
    if not isinstance(value, list) or len(value) > 512:
        raise ValueError
    return value


def _requirements(values: object) -> list[str]:
    # Preserve simple version conditions verbatim. The controller's Python
    # is not the runtime that will resolve the project's dependencies.
    return [
        _field(
            item,
            r"[a-zA-Z0-9][a-zA-Z0-9._+*<=>!~, \[\]-]*"
            r"""(?:; *python_version *[<>=!]+ *['"][0-9.]+['"])?""",
        )
        for item in _items(values)
    ]


def _images(text: str) -> list[str]:
    """Read simple FROM instructions, never a stage alias or embedded script."""
    images = []
    stages = set()
    for line in text.split("\n"):
        line = line.strip(" \t\r")
        if not line or line.startswith("#"):
            continue
        # A later FROM may be data in an unfinished instruction or heredoc.
        # Both Dockerfile escape characters are possible. Do not guess.
        if line.endswith(("\\", "`")) or "<<" in line:
            raise ValueError
        tokens = line.split()
        if not tokens or tokens[0].lower() != "from":
            continue
        if len(tokens) != 2 and (len(tokens) != 4 or tokens[2].lower() != "as"):
            raise ValueError
        image = _field(
            tokens[1],
            r"[a-zA-Z0-9][a-zA-Z0-9._:/-]*(?:@sha256:[0-9a-f]{64})?",
        )
        if "://" in image:
            raise ValueError
        if image.lower() not in stages:
            images.append(image)
        if len(tokens) == 4:
            stages.add(_field(tokens[3], r"[a-zA-Z][a-zA-Z0-9_.-]*").lower())
    if not images:
        raise ValueError
    return _items(images)


def _facts(name: str, raw: bytes) -> dict[str, Any]:
    """Project only simple static declarations. Omit URLs, scripts and raw text."""
    text = raw.decode("utf-8")
    if name == ".python-version":
        return {"python": _field(text.strip(), r"[0-9]+(?:\.[0-9]+){0,2}")}
    if name == "Dockerfile":
        return {"images": _images(text)}
    doc = tomllib.loads(text)
    if name == "uv.lock":
        return {
            "packages": [
                {
                    "name": _field(pkg["name"], r"[a-zA-Z0-9._-]+"),
                    "version": _field(pkg["version"], r"[a-zA-Z0-9.+!_-]+"),
                }
                for pkg in _items(doc["package"])
            ]
        }
    project = doc["project"]
    if {"dependencies", "optional-dependencies", "requires-python"}.intersection(
        _items(project.get("dynamic", []))
    ):
        raise ValueError
    optional = project.get("optional-dependencies", {})
    if not isinstance(optional, dict) or len(optional) > 32:
        raise ValueError
    return {
        "requires_python": _field(project["requires-python"], r"[0-9.*<=>!~, ]+")
        if "requires-python" in project
        else None,
        "dependencies": _requirements(project.get("dependencies", [])),
        "optional_dependencies": {
            _field(group, r"[a-zA-Z0-9._-]+"): _requirements(requirements)
            for group, requirements in optional.items()
        },
    }


def _metadata(read: _Read, tree: str) -> dict[str, Any]:
    listing = read("ls-tree", "-z", "-l", tree, "--", *_ROOT_FILES, limit=4096)
    result = {}
    for entry in GitSnapshotter._tree_listing(listing, tree):
        name = entry.path.as_posix()
        if name not in _ROOT_FILES:
            raise WorkspaceError("unexpected metadata path")
        facts: dict[str, Any] = {"oid": entry.oid}
        if entry.mode not in ("100644", "100755"):
            facts["unavailable"] = "not_regular"
        elif entry.size > MAX_FACT_BYTES:
            facts["unavailable"] = "too_large"
        else:
            raw = read("cat-file", "blob", entry.oid, limit=entry.size)
            if len(raw) != entry.size:
                raise WorkspaceError("incomplete metadata")
            try:
                facts.update(_facts(name, raw))
            except (
                ValueError,
                TypeError,
                KeyError,
                IndexError,
                AttributeError,
                RecursionError,
                OverflowError,
            ):
                facts["unavailable"] = "unsupported"
        result[name] = facts
    return result


def _paths(raw: bytes, width: int) -> list[dict[str, Any]]:
    if not raw:
        return []
    records = raw.split(b"\0")
    if records.pop() or len(records) % 2:
        raise WorkspaceError("invalid diff")
    if len(records) > 2 * MAX_CHANGED_PATHS:
        raise _PathLimitError("too many changed paths")
    paths = []
    for header, path in zip(records[::2], records[1::2], strict=True):
        old, new, left, right, status = header.decode("ascii").split(" ")
        if not old.startswith(":") or status not in ("A", "D", "M", "T"):
            raise WorkspaceError("unexpected Git change")
        row = {"path": str(GitSnapshotter._member_path(path)), "status": status}
        for side, mode, oid, missing in (
            ("before", old[1:], left, status == "A"),
            ("after", new, right, status == "D"),
        ):
            if missing:
                if mode != "000000" or oid != "0" * width:
                    raise WorkspaceError("unexpected missing side")
                row[side] = None
            else:
                if (
                    mode not in ("100644", "100755", "120000", "160000")
                    or len(oid) != width
                    or not COMMIT_RE.fullmatch(oid)
                    or oid == "0" * width
                ):
                    raise WorkspaceError("invalid changed object")
                row[side] = {"mode": mode, "oid": oid}
        paths.append(row)
    return paths


def _raw_diff(read: _Read, prior_tree: str, proposed_tree: str, limit: int) -> bytes:
    return read(
        "diff-tree",
        "-r",
        "--raw",
        "--no-commit-id",
        "--no-abbrev",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        "-z",
        prior_tree,
        proposed_tree,
        "--",
        limit=limit,
    )


def _comparison(
    read: _Read, previous: Revision, proposed: Revision, *, paged: bool
) -> dict[str, Any]:
    width = len(proposed.head)
    if not paged:
        raw = _raw_diff(read, previous.tree, proposed.tree, MAX_DIFF_BYTES)
        return {"paths": _paths(raw, width)}
    try:
        raw = _raw_diff(read, previous.tree, proposed.tree, TOTAL_BYTES)
    except GitOutputLimitError:
        raise ComparisonLimit from None
    parts, usage = partition(raw)
    # Validate every path before returning even the first page.
    return {"pages": [_paths(part, width) for part in parts], "capacity": usage}


def _reader(
    git: GitSnapshotter, repository: Path, scratch: str, deadline: float
) -> _Read:
    env = git._environment(Path(scratch))
    # Keep the observer's object view for commit resolution. No
    # comparisons here need grafts or a cached ancestry graph.
    env["GIT_GRAFT_FILE"] = os.devnull

    def read(*args: str, limit: int = 256) -> bytes:
        return git._run(
            [
                f"--git-dir={repository}",
                "-c",
                "core.commitGraph=false",
                *args,
            ],
            environment=env,
            operation="describe baseline",
            limit=limit,
            deadline=deadline,
        )

    return read


def measure_trees(
    git: GitSnapshotter,
    repository: Path,
    admitted: dict[str, str],
    proposed: dict[str, str],
) -> dict[str, Any]:
    """Advisory only. Compare exact trees already in the private candidate cache."""
    pins = {"admitted": admitted, "proposed": proposed}
    try:
        previous = Revision(**admitted)
        candidate = Revision(**proposed)
        if len(previous.tree) != len(candidate.tree):
            raise WorkspaceError("different Git object formats")
        deadline = time.monotonic() + git.timeout
        with tempfile.TemporaryDirectory(prefix="mgb-capacity-") as scratch:
            read = _reader(git, repository, scratch, deadline)
            usage = _comparison(read, previous, candidate, paged=True)["capacity"]
        return pins | usage | {"basis": "measured"}
    except ComparisonLimit:
        return pins | {"basis": "incomplete", "status": "exceeds_budget"}
    except (WorkspaceError, OSError, ValueError):
        return pins | {"basis": "incomplete", "status": "unavailable"}


def _object_width(read: _Read) -> int:
    # Recheck the repository on every visit, including after observation.
    info = read(
        "rev-parse",
        "--is-bare-repository",
        "--is-shallow-repository",
        "--show-object-format",
    )
    return {b"true\nfalse\nsha1\n": 40, b"true\nfalse\nsha256\n": 64}[info]


def _verify_revision(read: _Read, pair: Revision, width: int) -> None:
    if (
        revision_width(pair) != width
        or read("cat-file", "-t", pair.head) != b"commit\n"
        or read("rev-parse", "--verify", f"{pair.head}^{{tree}}")
        != (pair.tree + "\n").encode()
    ):
        raise WorkspaceError("unverified revision")


def _confirm_tip(read: _Read, ref: str, head: str) -> None:
    if read("show-ref", "--verify", "--hash", ref) != (head + "\n").encode():
        raise ConflictError("branch changed, observe again")


def recovery_evidence(
    observer: GitBaselineObserver,
    *,
    ref: str,
    previous: Revision,
    proposed: Revision,
    work_paths: set[str] | None = None,
) -> dict[str, Any]:
    """Only report a specific gap at this source, never infer global loss."""
    ref = normalize_branch_ref(ref, field="ref")
    reason = "cannot verify prior admission identifiers"
    try:
        previous_width = revision_width(previous)
        reason = "recovery source unavailable, check the complete bare repository"
        git = GitSnapshotter()
        deadline = time.monotonic() + git.timeout
        validate_git_source(observer.source, deadline=deadline)
        with tempfile.TemporaryDirectory(prefix="mgb-recovery-") as scratch:
            read = _reader(git, observer.source, scratch, deadline)
            width = _object_width(read)
            reason = "cannot verify proposed commit, tree or metadata"
            _verify_revision(read, proposed, width)
            metadata = _metadata(read, proposed.tree)
            reason = (
                "cannot verify prior admission. Check Git diagnostics and "
                "temporary directory access before source repair"
            )
            if previous_width != width:
                gap = "object_format_changed"
            else:
                # A failed diff might mean a timeout, a size limit or a broken
                # source. Require the same explicit absence signal as M21A.
                present = read(
                    "rev-list",
                    "--ignore-missing",
                    "--no-walk",
                    "--count",
                    previous.head,
                    "--",
                )
                if present == b"1\n":
                    raise ConflictError(
                        "prior commit present, use ordinary review or repair the source"
                    )
                if present != b"0\n":
                    raise WorkspaceError("invalid prior commit count")
                confirm_object_absent(read, previous.head)
                gap = "admitted_commit_unavailable"
            evidence = {"evidence_gap": gap, "proposed_metadata": metadata}
            if work_paths:
                reason = (
                    "cannot verify replacement work paths, check the source "
                    "and tree limits. Retry only transient failures"
                )
                try:
                    evidence["replacement_paths"] = replacement_paths(
                        read, proposed.tree, work_paths
                    )
                except GitOutputLimitError:
                    raise ConflictError(
                        "replacement work paths exceeded a Git output limit, "
                        "check the mirror and escalate to the project owner"
                    ) from None
            reason = "branch unavailable, check the ref and observe again"
            _confirm_tip(read, ref, proposed.head)
            return evidence
    except (WorkspaceError, OSError, KeyError, ValueError):
        raise ConflictError(reason) from None


def describe_baseline(
    observer: GitBaselineObserver,
    *,
    ref: str,
    previous: Revision | None,
    proposed: Revision,
    paged: bool = False,
) -> dict[str, Any]:
    """Compare with the last admission, regardless of the observation's pin."""
    ref = normalize_branch_ref(ref, field="ref")
    deadline = None
    # Report the failed step without exposing Git diagnostics or repository data.
    reason = "baseline source unavailable, check the complete bare repository"
    try:
        git = GitSnapshotter()
        deadline = time.monotonic() + git.timeout
        validate_git_source(observer.source, deadline=deadline)
        with tempfile.TemporaryDirectory(prefix="mgb-delta-") as scratch:
            read = _reader(git, observer.source, scratch, deadline)
            width = _object_width(read)
            for pair, failure in (
                (
                    previous,
                    "cannot verify prior admission, restore the admitted objects",
                ),
                (
                    proposed,
                    "cannot verify proposed revision, check source and observe again",
                ),
            ):
                if pair is None:
                    continue
                reason = failure
                _verify_revision(read, pair, width)
            comparison: dict[str, Any] = {"paths": None}
            before = None
            if previous is not None:
                reason = (
                    "baseline diff unavailable, verify both trees and changed paths"
                )
                comparison = _comparison(read, previous, proposed, paged=paged)
                reason = (
                    "prior admission metadata unavailable, verify the admitted objects"
                )
                before = _metadata(read, previous.tree)
            reason = "proposed metadata unavailable, verify the proposed objects"
            after = _metadata(read, proposed.tree)
            # This is a local freshness check, not a lease on the remote branch.
            reason = "branch unavailable, check the ref and observe again"
            _confirm_tip(read, ref, proposed.head)
            return {
                "before": before,
                "after": after,
                **comparison,
                "runtime": "unmeasured",
            }
    except ComparisonLimit:
        raise ConflictError(
            "baseline comparison exceeds the aggregate review budget"
        ) from None
    except _PathLimitError:
        raise ConflictError("baseline change exceeds the path limit") from None
    except GitOutputLimitError:
        raise ConflictError(
            "baseline comparison exceeds the Git output limit"
        ) from None
    except (WorkspaceError, OSError, KeyError, ValueError):
        if deadline is not None and time.monotonic() >= deadline:
            reason = "baseline comparison timed out, retry the preview"
        raise ConflictError(reason) from None


# Only a hint for reviewers. Unrecognized paths can also affect behavior.
def validation_path(path: str) -> bool:
    parts = path.lower().split("/")
    leaf = parts[-1]
    return (
        bool(set(parts[:-1]) & {"test", "tests", "spec", "__tests__"})
        or leaf.startswith(("test_", "conftest.", "pytest.", "dockerfile"))
        or leaf.endswith(("_test.py", ".test.js", ".test.ts", ".spec.js", ".spec.ts"))
        or path.startswith((".github/workflows/", ".github/actions/"))
        or leaf
        in {
            "tox.ini",
            "pyproject.toml",
            "setup.cfg",
            "makefile",
            "noxfile.py",
            "package.json",
            "uv.lock",
            ".coveragerc",
            "requirements-development.lock",
            "go.mod",
            "cargo.toml",
            ".gitlab-ci.yml",
            "bitbucket-pipelines.yml",
            "azure-pipelines.yml",
        }
    )


def unavailable_patch() -> dict[str, Any]:
    return {
        "complete": False,
        "reason": "unavailable",
        "untrusted_patch": None,
        "validation_paths": None,
        "paths": None,
        "request_evidence": {"operation": "interaction.open", "kind": "question"},
    }


def candidate_patch(
    git: GitSnapshotter, repository: Path, *, base: str, head: str, tree: str
) -> dict[str, Any]:
    """Compare exact cached objects under a single time budget."""
    report = unavailable_patch()
    try:
        deadline = time.monotonic() + git.timeout
        with tempfile.TemporaryDirectory(prefix="mgb-review-") as scratch:
            read = _reader(git, repository, scratch, deadline)
            # The private candidate cache has depth-one bases. Resolve both
            # exact commits directly, without walking history or reading a ref.
            width = {b"sha1\n": 40, b"sha256\n": 64}[
                read("rev-parse", "--show-object-format")
            ]
            prior = Revision(
                base,
                read("rev-parse", "--verify", f"{base}^{{tree}}")
                .decode("ascii")
                .strip(),
            )
            proposed = Revision(head, tree)
            _verify_revision(read, prior, width)
            _verify_revision(read, proposed, width)
            paths = _comparison(read, prior, proposed, paged=False)["paths"]
            report.update(
                base_tree=prior.tree,
                paths=paths,
                validation_paths=[
                    row["path"] for row in paths if validation_path(row["path"])
                ],
            )
            raw = read(
                "diff-tree",
                "-r",
                "--patch",
                "--no-commit-id",
                "--no-renames",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--full-index",
                prior.tree,
                proposed.tree,
                "--",
                limit=MAX_DIFF_BYTES,
            )
            if b"\nBinary files " in raw or b"\x00" in raw:
                return report | {"reason": "binary"}
            if any(
                side and side["mode"] == "160000"
                for row in paths
                for side in (row["before"], row["after"])
            ):
                return report | {"reason": "submodule"}
            patch = raw.decode("utf-8")
            # Raw paths and patch text come from separate Git reads. If a
            # change lacks a patch header, do not imply full review coverage.
            if len(paths) != sum(
                line.startswith("diff --git ") for line in patch.split("\n")
            ):
                return report
            return report | {
                "complete": True,
                "reason": None,
                "request_evidence": None,
                "untrusted_patch": patch,
            }
    except (GitOutputLimitError, _PathLimitError):
        return report | {"reason": "exceeds_budget"}
    except (KeyError, WorkspaceError, ValueError, OSError):
        # A missing cached object, unsupported Git format or non-UTF-8
        # change must leave a visible gap instead of an empty success.
        return report
