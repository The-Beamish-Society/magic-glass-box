"""A disposable Git source and real observation and admission for dispatch tests."""

from contextlib import closing

from magic_glass_box.db import Database
from magic_glass_box.service import ControlPlane
from tests.schema_helpers import drop_baseline_dispatch
from tests.test_baseline import BaselineFixture


def upgrade_from_67(database: Database) -> Database:
    """Keep the actual runs and admissions, drop v68 projections, then migrate."""
    with closing(database.connect()) as db:
        drop_baseline_dispatch(db)
        db.execute("PRAGMA user_version=67")
    reopened = Database(database.path)
    reopened.initialize()
    return reopened


class ProjectSource:
    git = BaselineFixture.git
    commit = BaselineFixture.commit
    point = BaselineFixture.point

    def __init__(self, root, database, project, *, repository=None):
        self.root = root
        self.project = project
        self.source = root / "upstream.git"
        if repository is None:
            self.git("init", "--bare", "--initial-branch=main", str(self.source))
            self.tree = self.git("mktree")
            self.a = self.commit("A")
        else:
            self.git("clone", "--bare", str(repository), str(self.source))
            self.a = self.git("rev-parse", "HEAD")
            self.tree = self.git("rev-parse", "HEAD^{tree}")
        self.b = self.commit("B", self.a)
        self.c = self.commit("C", self.b)
        self.point(self.a)
        self.control = ControlPlane(database)
        database.set_baseline_authority(
            self.project,
            user_handle="operator",
            enabled=True,
            changed_by="operator",
            expected_version=0,
        )

    def observe(self, head):
        self.point(head)
        return self.control.observe_project(
            self.project, source=self.source, baseline=self.a
        )

    def decide(self, head, choice="admit"):
        observation = self.observe(head)
        args = dict(
            source=self.source,
            observation=observation["sequence"],
            recorded_by="operator",
        )
        preview = self.control.preview_baseline(self.project, **args)
        return self.control.decide_baseline(
            self.project,
            **args,
            decision=choice,
            preview_sha256=preview["preview_sha256"],
        )
