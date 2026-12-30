from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from typing import Any

from ..baseline import BaselineObserver, Revision
from ..domain import ValidationError, canonical_json
from ..git_refs import normalize_branch_ref
from .errors import ConcurrentUpdateError, ConflictError


def _record(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    result.update(json.loads(result.pop("facts_json")))
    result["baseline"] = {
        "head": result.pop("baseline_head"),
        "tree": result.pop("baseline_tree"),
    }
    return result


class BaselineStorage:
    def observe_project_baseline(
        self, project_key: str, *, observer: BaselineObserver, baseline: str
    ) -> dict[str, Any]:
        project = self.get_project(project_key)
        if not project["active"]:
            raise ConflictError("project is inactive")
        ref = normalize_branch_ref(
            project["context"]["default_branch"],
            field="default_branch",
            allow_short=True,
        )
        stream = (project["scope_id"], observer.source_id, ref)
        latest = (
            "SELECT sequence, facts_json FROM project_observations "
            "WHERE project_id = ? AND source_id = ? AND ref = ? "
            "ORDER BY sequence DESC LIMIT 1"
        )
        with self._connection() as connection:
            self._check_schema_version(connection)
            prior = connection.execute(latest, stream).fetchone()
        previous = None
        if prior is not None:
            facts = json.loads(prior["facts_json"])
            # A partial read must not consume a rewrite. A format transition
            # records both tips and starts comparisons in the new format.
            known = (
                facts["previous_remote"]
                if facts["classification"] == "unknown"
                and facts["unavailable"] != "object_format"
                else facts["remote"]
            )
            if known is not None:
                previous = Revision(**known)

        # No DB transaction or write lock across repository I/O.
        reading = observer.observe(ref=ref, baseline=baseline, previous=previous)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT c.id FROM project_context_versions c "
                "JOIN projects p ON p.id = c.project_id "
                "WHERE p.id = ? AND p.active = 1 ORDER BY c.version DESC LIMIT 1",
                (project["scope_id"],),
            ).fetchone()
            tip = connection.execute(latest, stream).fetchone()
            expected_sequence = None if prior is None else prior["sequence"]
            actual_sequence = None if tip is None else tip["sequence"]
            if (
                current is None
                or current["id"] != project["context_version_id"]
                or actual_sequence != expected_sequence
            ):
                raise ConcurrentUpdateError("project or observation changed, retry")
            row = connection.execute(
                "INSERT INTO project_observations "
                "(project_id, source_id, ref, context_version_id, "
                "facts_json, observed_at) "
                "VALUES (?, ?, ?, ?, ?, ?) RETURNING *",
                (*stream, current["id"], canonical_json(asdict(reading)), self.now()),
            ).fetchone()
            connection.commit()
        return _record(row)

    def list_project_observations(
        self, project_key: str, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValidationError("observation limit must be between 1 and 500")
        project = self.get_project(project_key)
        with self._connection() as connection:
            self._check_schema_version(connection)
            rows = connection.execute(
                "SELECT * FROM project_observations WHERE project_id = ? "
                "ORDER BY sequence DESC LIMIT ?",
                (project["scope_id"], limit),
            ).fetchall()
        return [_record(row) for row in rows]
