"""A successor must never inherit archived work simply by replacing the freeze."""

import io
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from magic_glass_box import cli
from magic_glass_box.baseline import GitBaselineObserver
from magic_glass_box.control_room import ControlRoom
from magic_glass_box.db import (
    ConcurrentUpdateError,
    ConflictError,
    Database,
    NotFoundError,
)
from magic_glass_box.domain import ProjectContext, ValidationError, WorkItemEnvelope
from magic_glass_box.storage.project_recovery import _current_context
from magic_glass_box.storage.schema import SCHEMA_V64
from tests import test_inference_dispatch_service as inference
from tests import test_recovery_freeze as freeze
from tests import test_recovery_review as review
from tests import test_supervision as supervision
from tests import test_work_intake as intake
from tests import test_workflow_policy as policy
from tests.test_project_recovery import RecoveryFixture


def interrupt_upgrade():
    """Exit a disposable writer without giving SQLite a graceful close."""

    class Interrupted(Database):
        @staticmethod
        def _execute_statements(connection, script):
            def at_statement(sql):
                if sql.startswith("ALTER TABLE projects_v65") and sys.argv[2] == "drop":
                    os._exit(81)
                if sql.startswith("PRAGMA user_version =") and sys.argv[2] == "version":
                    os._exit(83)

            connection.set_trace_callback(at_statement)
            Database._execute_statements(connection, script)

        def status(self):
            # initialize() reports status after committing and closing the writer.
            if sys.argv[2] == "commit":
                os._exit(82)
            return super().status()

    Interrupted(Path(sys.argv[1])).initialize()


class CutoverTests(RecoveryFixture):
    fixture = freeze.FreezeWorkTests.fixture
    freeze_request = freeze.FreezeWorkTests.freeze_request

    def prepare_frozen(self, *, enqueue=False):
        t = self.fixture(supervision.SupervisionDatabaseTests)
        queued = t.create_run(t.automatic_policy())
        if enqueue:
            (pending,) = t.database.enqueue_supervisor_actions()
            self.assertEqual(pending["run_id"], queued["id"])
        self.key = "box-project"
        request = self.freeze_request(t, self.key)
        self.service.freeze_project_recovery(self.key, **request)
        options = {
            k: request[k]
            for k in ("source", "observation", "recorded_by", "generation", "work_page")
        }
        plan = self.service.plan_project_recovery(
            self.key, **options, expected_version=1
        )
        self.receipt = self.service.confirm_project_recovery(
            self.key,
            **options,
            expected_version=1,
            plan_sha256=plan["plan_sha256"],
            justification="A fresh start after losing the admitted commit",
        )
        self.db = Database(self.db.path)
        self.assertEqual(self.db.enqueue_supervisor_actions(), [])
        return t, queued

    def test_successor_does_not_reanimate_a_queued_run(self):
        _, queued = self.prepare_frozen()
        with closing(self.db.connect()) as db:
            db.execute(
                "INSERT INTO project_generations VALUES (?, 2, ?)",
                (self.db.get_project(self.key)["id"], self.db.now()),
            )
            db.commit()
        self.assertEqual(self.db.enqueue_supervisor_actions(), [])
        with self.assertRaises(ConflictError):
            self.db.begin_run_attempt(
                queued["id"],
                owner_id="runner",
                runtime_adapter="command",
                expected_run_version=queued["version"],
            )

    def successor_fixture(self, db, key):
        """Model only the storage boundary. Never perform an operator cutover."""
        public = db.get_project(key)["id"]
        scope = db.new_id("boxp")
        with closing(db.connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            prior = conn.execute(
                "SELECT id, scope_generation FROM current_projects WHERE public_id=?",
                (public,),
            ).fetchone()
            number = prior["scope_generation"] + 1
            at = db.now()
            conn.execute(
                "INSERT INTO project_generations VALUES (?, ?, ?)",
                (public, number, at),
            )
            conn.execute(
                "UPDATE projects SET active=0, archived_at=? WHERE id=?",
                (at, prior["id"]),
            )
            conn.execute(
                "INSERT INTO projects (id,root_id,scope_generation,krab_instance_id,"
                "krab_project_id,krab_project_key,display_name,created_at,updated_at) "
                "SELECT ?,?,?,krab_instance_id,krab_project_id,krab_project_key,"
                "display_name,?,? FROM projects WHERE id=?",
                (scope, public, number, at, at, prior["id"]),
            )
            conn.execute(
                "INSERT INTO project_context_versions "
                "(id,project_id,version,context_json,"
                "content_sha256,created_by,created_at) "
                "SELECT ?,?,1,context_json,content_sha256,created_by,? "
                "FROM project_context_versions "
                "WHERE project_id=? ORDER BY version DESC LIMIT 1",
                (db.new_id("ctx"), scope, at, prior["id"]),
            )
        return scope

    def fresh_item(self, t):
        return t.database.import_work_item(
            project_key="box-project",
            imported_by=t.user["id"],
            envelope=WorkItemEnvelope.from_mapping(
                {
                    "schema_version": 1,
                    "source": "manual",
                    "external_id": "supervision-1",
                    "source_updated_at": "2026-10-12T12:00:00Z",
                    "title": "Successor",
                    "brief": "New scope, same external ID.",
                }
            ),
        )

    def test_shared_key_selects_fresh_work_without_inheriting_authority(self):
        t, queued = self.prepare_frozen()
        original = self.db.get_project(self.key)
        scope = self.successor_fixture(self.db, self.key)
        current = self.db.get_project(self.key)
        for field in (
            "id",
            "krab_project_key",
            "krab_instance_id",
            "krab_project_id",
            "context",
        ):
            self.assertEqual(current[field], original[field])
        self.assertEqual((current["scope_id"], current["generation"]), (scope, 2))
        self.assertEqual(self.db.list_project_observations(self.key), [])
        self.assertIsNone(
            self.service.estimate_baseline_capacity(self.key, paths=1, raw_bytes=1)[
                "admitted"
            ]
        )
        self.assertNotEqual(
            current["context_version_id"], original["context_version_id"]
        )
        self.assertEqual(
            self.db.project_baseline(self.key), {"admitted": None, "decisions": []}
        )
        self.assertFalse(self.db.baseline_authority(self.key, "operator")["enabled"])
        self.assertFalse(self.db.recovery_authority(self.key, "operator")["enabled"])
        self.grant(project=self.key, generation=2)
        status = self.db.recovery_status(self.key, generation=2, recorded_by="operator")
        self.assertFalse(status["frozen"])
        with self.assertRaisesRegex(NotFoundError, "work item"):
            t.create_run()
        old = t.item
        t.item = self.fresh_item(t)
        self.assertNotEqual(t.item["id"], old["id"])
        self.assertEqual(self.db.get_run(queued["id"])["work_item_id"], old["id"])
        fresh = t.create_run(t.automatic_policy())
        actions = self.db.enqueue_supervisor_actions()
        self.assertEqual([a["run_id"] for a in actions], [fresh["id"]])
        with closing(self.db.connect()) as db:
            self.assertEqual(
                db.execute(
                    "SELECT project_id FROM runs WHERE id=?", (fresh["id"],)
                ).fetchone()[0],
                scope,
            )

    def test_project_spending_across_successive_generations(self):
        for initial_charge in (1, 2):
            with self.subTest(first_charged_generation=initial_charge):
                self.check_spending(initial_charge)

    def check_spending(self, initial_charge):
        t = self.fixture(inference.InferenceDispatchServiceTests)
        if initial_charge == 2:
            # A lookup accidentally keyed to the original scope must not
            # appear to total the project when only successors spent money.
            self.successor_fixture(t.database, "box-project")
            t.work_item = self.fresh_item(t)
        first = t.create_budgeted_run(run_microusd=100_000, project_microusd=10_050)
        accepted = t.control.invoke_provider(
            first["id"], grant_name="budget-main", request={"input": "first"}
        )
        self.assertEqual(accepted.estimated_microusd, 28)

        def new_run(version, marker, revision):
            self.successor_fixture(t.database, "box-project")
            t.work_item = self.fresh_item(t)
            name = f"Budget Worker v{version}"
            t._create_budgeted_profile(
                grant_name=f"budget-main-v{version}",
                profile_name=name,
                run_microusd=100_000,
                project_microusd=10_050,
                grant_microusd=100_000,
                revision=revision,
            )
            return t._start_run_for_profile(name, marker=marker)

        second = new_run(2, "e", "2026-10-18")
        accepted = t.control.invoke_provider(
            second["id"], grant_name="budget-main-v2", request={"input": "second"}
        )
        self.assertEqual(accepted.estimated_microusd, 28)
        # Either generation alone leaves enough for a 10,000 reservation.
        # Both together must block it, even under a fresh grant.
        third = new_run(3, "f", "2026-10-19")
        with self.assertRaises(inference.ProviderBudgetError):
            t.control.invoke_provider(
                third["id"], grant_name="budget-main-v3", request={"input": "third"}
            )
        self.assertEqual(len(t.client.calls), 2)
        budgets = ControlRoom(t.database).snapshot()["provider_budgets"]
        budget = next(row for row in budgets if row["run_id"] == third["id"])
        self.assertEqual(
            budget["scope_consumed_microusd"], {"run": 0, "grant": 0, "project": 56}
        )
        self.assertEqual(budget["remaining_microusd"]["project"], 9994)

    def test_previously_enqueued_work_stays_on_hold_even_by_id(self):
        _, queued = self.prepare_frozen(enqueue=True)
        self.successor_fixture(self.db, self.key)
        self.assertIsNone(self.db.claim_supervisor_action(owner_id="runner"))
        with self.assertRaisesRegex(ConflictError, "frozen"):
            self.db.begin_run_attempt(
                queued["id"],
                owner_id="runner",
                runtime_adapter="command",
                expected_run_version=queued["version"],
            )
        snapshot = ControlRoom(self.db).snapshot()
        self.assertEqual(snapshot["summary"]["projects"], 1)
        (project,) = snapshot["projects"]
        self.assertEqual(project["id"], self.receipt["project_id"])
        self.assertEqual(
            project["context_version_id"],
            self.db.get_project(self.key)["context_version_id"],
        )

    def test_prior_receipt_cannot_import_into_same_project_key(self):
        t = self.fixture(intake.WorkItemServiceImportTests)
        operation = t.complete_get()
        db = t.database
        key = "demo-project"
        other = db.get_project("other-project")
        scope = self.successor_fixture(db, key)
        self.assertEqual(db.get_project("other-project"), other)
        self.assertEqual(db.list_project_capability_bindings(project_key=key), [])
        self.assertEqual(db.list_project_capability_bindings(), [])
        with self.assertRaisesRegex(ConflictError, "unavailable"):
            db.resolve_project_capability(key, "work.get", 1)
        args = [
            "--db",
            str(db.path),
            "capability",
            "bind",
            key,
            "work.get",
            "--version",
            "1",
            "--sidecar",
            "example-work-sidecar",
            "--mapping",
            "primary",
            "--bound-by",
            t.user["handle"],
        ]
        for flags in ([], ["--generation", "3"]):
            with self.subTest(flags=flags):
                err = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(err):
                    self.assertNotEqual(cli.main([*args, *flags]), 0)
                self.assertIn("generation", err.getvalue())
                self.assertEqual(db.list_project_capability_bindings(), [])
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main([*args, "--generation", "2"]), 0)
        binding = json.loads(out.getvalue())
        self.assertNotEqual(binding["id"], t.binding["id"])
        current = db.resolve_project_capability(key, "work.get", 1)
        self.assertEqual(current["project"]["id"], scope)
        with self.assertRaisesRegex(ConflictError, "another project"):
            db.import_work_item_from_service_operation(
                project_key=key,
                operation_id=operation["id"],
                imported_by=t.user["id"],
            )

    def test_previous_workflow_and_activation_are_never_current(self):
        t = self.fixture(policy.WorkflowPolicyStorageTests)
        db = t.database
        key = "policy-project"
        t.activate()
        old = t.start_activated(
            t.create_work_item("history"),
            expected_activation_version=1,
            idempotency_key="historical",
        )
        self.successor_fixture(db, key)
        self.assertEqual(db.list_workflow_activations(), [])
        self.assertEqual(db.list_workflow_configurations(), [])
        self.assertEqual(db.list_workflow_configurations(project_key=key), [])
        with self.assertRaises(NotFoundError):
            db.get_workflow_configuration(key, "default")
        with self.assertRaises(NotFoundError):
            db.get_workflow_activation(key)
        history = db.get_workflow_execution(old["id"])
        self.assertEqual(history["portable_policy"], old["portable_policy"])

    def legacy_store(self, name):
        old = Database(self.root / name)
        old.path.touch(mode=0o600)
        charter = ProjectContext(purpose="Legacy project")
        with closing(sqlite3.connect(old.path)) as db:
            db.executescript(SCHEMA_V64)
            db.executescript("""
                INSERT INTO users VALUES ('u','operator','Legacy',1,'start','then');
                INSERT INTO krab_instances (id,name,base_url,created_at,updated_at)
                VALUES
                    ('k','local','http://localhost:8765','start','then');
                INSERT INTO projects VALUES
                    ('p','k','krab','legacy','Legacy',0,'start','then');
                PRAGMA user_version=64;
            """)
            db.execute(
                "INSERT INTO project_context_versions VALUES "
                "('c','p',1,?,?,'u','start')",
                (charter.canonical, charter.digest),
            )
            db.commit()
        return old, charter

    def test_v64_upgrade_preserves_identity_and_suspended_status(self):
        old, charter = self.legacy_store("old.db")
        self.assertEqual(old.initialize()["schema_version"], 65)
        project = old.get_project("legacy")
        self.assertEqual(project["id"], "p")
        self.assertEqual(project["scope_id"], "p")
        self.assertEqual(project["generation"], 1)
        self.assertEqual(project["active"], 0)
        self.assertEqual(project["context_version_id"], "c")
        self.assertEqual(project["content_sha256"], charter.digest)
        self.assertEqual(old.initialize()["schema_version"], 65)
        with closing(old.connect()) as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(
                [tuple(r) for r in db.execute("SELECT * FROM project_generations")],
                [("p", 1, "start")],
            )

    def test_repeat_recovery_selects_only_the_current_inventory(self):
        t = self.fixture(supervision.SupervisionDatabaseTests)
        original = t.create_run(t.automatic_policy())
        key = "box-project"
        self.successor_fixture(t.database, key)
        t.item = self.fresh_item(t)
        fresh = t.create_run(t.automatic_policy())
        request = self.freeze_request(t, key, generation=2)
        view = self.service.preview_project_recovery(
            key, **{k: v for k, v in request.items() if k != "reconciliation_sha256"}
        )
        runs = [row["id"] for row in view["review"]["records"] if row["kind"] == "run"]
        self.assertEqual(runs, [fresh["id"]])
        self.service.freeze_project_recovery(key, **request)
        self.assertEqual(t.database.enqueue_supervisor_actions(), [])
        status = self.db.recovery_status(key, generation=2, recorded_by="operator")
        self.assertTrue(status["frozen"])
        self.db.abandon_project_recovery(
            key,
            generation=2,
            recorded_by="operator",
            expected_version=status["version"],
            reason="Recovered the missing evidence",
        )
        (action,) = t.database.enqueue_supervisor_actions()
        self.assertEqual(action["run_id"], fresh["id"])
        self.assertNotEqual(action["run_id"], original["id"])

    def test_suspension_retains_the_key_route_and_public_identity(self):
        t = self.fixture(supervision.SupervisionDatabaseTests)
        db = t.database
        project = db.get_project("box-project")
        with closing(db.connect()) as conn, conn:
            conn.execute("UPDATE projects SET active=0 WHERE id=?", (project["id"],))

        def create(key, route):
            return db.create_project(
                instance_id=project["krab_instance_id"],
                krab_project_id=route,
                krab_project_key=key,
                display_name="Second project",
                context=ProjectContext.from_mapping(project["context"]),
                created_by=t.user["id"],
            )

        other_route = "prj_" + "3" * 32
        with self.assertRaises(ConflictError):
            create("box-project", other_route)
        with self.assertRaises(ConflictError):
            create("other", project["krab_project_id"])
        self.assertTrue(create("other", other_route)["active"])

        # Leave the key and Krab route distinct so only public identity clashes.
        with closing(db.connect()) as conn:
            conn.execute(
                "INSERT INTO project_generations VALUES (?,2,?)",
                (project["id"], db.now()),
            )
            with self.assertRaisesRegex(sqlite3.IntegrityError, "projects.public_id"):
                conn.execute(
                    "INSERT INTO projects (id,root_id,scope_generation,"
                    "krab_instance_id,"
                    "krab_project_id,krab_project_key,display_name,created_at,updated_at)"
                    " VALUES ('third',?,2,?,?,'third','Third',?,?)",
                    (
                        project["id"],
                        project["krab_instance_id"],
                        "prj_" + "4" * 32,
                        db.now(),
                        db.now(),
                    ),
                )
            conn.rollback()

    def test_archived_results_by_id_and_current_lists_by_key(self):
        t = self.fixture(review.LandingReviewTests)
        service, db = t.case.control, t.db
        queries = (
            service.list_candidates,
            service.list_gate_policies,
            service.list_landing_dependencies,
            service.list_integration_queue,
        )
        original = {}
        for query in queries:
            rows = query(project_key="project")
            self.assertTrue(rows, query.__name__)
            original[query] = [row["id"] for row in rows]
        self.successor_fixture(db, "project")
        for query in queries:
            with self.subTest(query=query.__name__):
                self.assertEqual(query(project_key="project"), [])
                self.assertCountEqual([row["id"] for row in query()], original[query])
        for identifier in original[service.list_gate_policies]:
            self.assertEqual(service.get_gate_policy(identifier)["id"], identifier)

    def test_missing_scope_cannot_resolve_an_unrelated_context(self):
        self.register("unrelated", "2")
        public = self.project["id"]
        with closing(self.db.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE projects SET active=0, archived_at=? WHERE id=?",
                (self.db.now(), public),
            )
            with self.assertRaisesRegex(ConflictError, "no current scope"):
                _current_context(conn, public)
            conn.rollback()
            self.assertEqual(_current_context(conn, public)["project_id"], public)

    def test_only_current_workflow_activation_is_projected(self):
        t = self.fixture(policy.WorkflowPolicyStorageTests)
        db = t.database
        key = "policy-project"
        definition = t.create_policy()

        def activate(spec):
            return db.create_workflow_activation(
                project_key=key,
                policy_name="standard-delivery",
                expected_policy_version=1,
                spec=spec,
                acknowledged_by=t.user["id"],
            )

        def visible():
            return [
                row["id"] for row in ControlRoom(db).snapshot()["workflow_activations"]
            ]

        old_spec = t.activation_spec(definition)
        old = activate(old_spec)
        self.assertEqual(visible(), [old["id"]])
        self.successor_fixture(db, key)
        self.assertEqual(visible(), [])
        # An activation already pins a configuration from its original scope.
        with self.assertRaisesRegex(ConflictError, "configuration project differs"):
            activate(old_spec)
        t.configuration = db.create_workflow_configuration(
            project_key=key,
            name="default",
            spec=policy.WorkflowConfigurationSpec.from_mapping(t.configuration["spec"]),
            producer_profile_name="Producer",
            reviewer_profile_name="Reviewer",
            created_by=t.user["id"],
        )
        t.bindings = {
            name: db.bind_project_capability(
                project_key=key,
                generation=2,
                capability_name=name,
                capability_version=1,
                sidecar_name="forge",
                mapping_name="primary",
                bound_by=t.user["id"],
            )
            for name in t.bindings
        }
        fresh = activate(t.activation_spec(definition))
        self.assertNotEqual(old["id"], fresh["id"])
        self.assertEqual(visible(), [fresh["id"]])

    def test_lost_baseline_grant_cannot_be_replayed_on_a_successor(self):
        args = dict(
            user_handle="operator",
            changed_by="operator",
            enabled=True,
            expected_version=0,
        )
        self.db.set_baseline_authority("sample", **args)
        self.successor_fixture(self.db, "sample")
        with self.assertRaisesRegex(ConcurrentUpdateError, "generation"):
            self.db.set_baseline_authority("sample", **args)
        with self.assertRaisesRegex(ConcurrentUpdateError, "generation"):
            self.db.set_baseline_authority("sample", **args, generation=3)
        self.assertFalse(self.db.baseline_authority("sample", "operator")["enabled"])
        command = [
            "baseline-authority",
            "--user",
            "operator",
            "--grant",
            "--changed-by",
            "operator",
            "--expected-version",
            "0",
        ]
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = cli.main(
                [
                    "--db",
                    str(self.db.path),
                    "project",
                    command[0],
                    "sample",
                    *command[1:],
                ]
            )
        self.assertNotEqual(code, 0)
        self.assertIn("generation", err.getvalue())
        result = self.command(*command, "--generation", "2")
        self.assertTrue(result["enabled"])
        with self.assertRaisesRegex(ConcurrentUpdateError, "generation"):
            self.db.set_baseline_authority(
                "sample",
                user_handle="operator",
                changed_by="operator",
                enabled=False,
                expected_version=1,
                generation=1,
            )
        self.assertTrue(self.db.baseline_authority("sample", "operator")["enabled"])

    def test_lost_planning_grant_cannot_be_replayed_on_a_successor(self):
        args = dict(
            project_key="sample",
            user_handle="operator",
            can_select=True,
            can_disposition=True,
            expected_version=0,
            changed_by=self.user,
        )
        self.db.set_work_planning_authority(**args)
        self.successor_fixture(self.db, "sample")
        with self.assertRaisesRegex(ConcurrentUpdateError, "generation"):
            self.db.set_work_planning_authority(**args)
        with self.assertRaisesRegex(ConcurrentUpdateError, "generation"):
            self.db.set_work_planning_authority(**args, generation=3)
        for value in (True, 0, 2.0, 2**63):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                self.db.set_work_planning_authority(**args, generation=value)
        self.db.set_work_planning_authority(**args, generation=2)
        self.assertTrue(
            self.db.get_work_planning_authority("sample", "operator")["can_select"]
        )
        self.successor_fixture(self.db, "sample")
        with self.assertRaisesRegex(ConcurrentUpdateError, "generation"):
            self.db.set_work_planning_authority(**args, generation=2)

    def test_archiving_cannot_leave_a_project_active(self):
        with (
            closing(self.db.connect()) as conn,
            self.assertRaises(sqlite3.IntegrityError),
        ):
            conn.execute(
                "UPDATE projects SET archived_at=? WHERE id=?",
                (self.db.now(), self.project["id"]),
            )

    def test_restart_after_interrupted_project_migration(self):
        for stage, code, version in (
            ("drop", 81, 64),
            ("version", 83, 64),
            ("commit", 82, 65),
        ):
            with self.subTest(stage=stage):
                old, charter = self.legacy_store(stage + ".db")
                child = subprocess.run(  # noqa: S603 - fixed local fixture
                    [
                        sys.executable,
                        "-B",
                        "-c",
                        "from tests.test_recovery_cutover import interrupt_upgrade\n"
                        "interrupt_upgrade()",
                        str(old.path),
                        stage,
                    ],
                    timeout=30,
                    check=False,
                )
                self.assertEqual(child.returncode, code)
                with closing(sqlite3.connect(old.path)) as conn:
                    self.assertEqual(
                        conn.execute("PRAGMA user_version").fetchone()[0], version
                    )
                    self.assertEqual(
                        conn.execute("SELECT id FROM projects").fetchall(), [("p",)]
                    )
                    columns = {
                        row[1] for row in conn.execute("PRAGMA table_info(projects)")
                    }
                    self.assertEqual("scope_generation" in columns, version == 65)
                    self.assertEqual(
                        conn.execute("PRAGMA foreign_key_check").fetchall(), []
                    )
                old.initialize()
                project = old.get_project("legacy")
                self.assertEqual(
                    (project["id"], project["scope_id"], project["generation"]),
                    ("p", "p", 1),
                )
                self.assertEqual(project["active"], 0)
                self.assertEqual(project["content_sha256"], charter.digest)

    def test_old_observation_cannot_arrive_during_replacement(self):
        class Observer(GitBaselineObserver):
            def observe(reader, **kwargs):
                facts = super().observe(**kwargs)
                self.successor_fixture(Database(self.db.path), "sample")
                return facts

        with self.assertRaises(ConcurrentUpdateError):
            self.db.observe_project_baseline(
                "sample", observer=Observer(self.source), baseline=self.base
            )
        with closing(self.db.connect()) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM project_observations").fetchone()[0],
                0,
            )
        self.assertEqual(
            self.observe()["project_id"], self.db.get_project("sample")["scope_id"]
        )

    def test_pending_and_lost_provider_replies_stay_charged(self):
        # Exercise accounting even though activation must refuse an open reservation.
        t = self.fixture(inference.InferenceDispatchServiceTests)
        first = t.create_budgeted_run(run_microusd=100_000, project_microusd=19_999)

        def invoke(run, grant):
            return t.control.invoke_provider(
                run["id"], grant_name=grant, request={"input": "fixture"}
            )

        second = None

        def lose_reply(request):
            nonlocal second
            self.assertIsNone(second, "the second call reached the provider")
            self.successor_fixture(t.database, "box-project")
            t.work_item = self.fresh_item(t)
            t._create_budgeted_profile(
                grant_name="budget-alt",
                profile_name="Secondary",
                run_microusd=100_000,
                grant_microusd=100_000,
                project_microusd=19_999,
                revision="2026-10-18",
            )
            second = t._start_run_for_profile("Secondary", marker="b")
            with self.assertRaises(inference.ProviderBudgetError):
                invoke(second, "budget-alt")
            raise inference.InferenceConnectorAmbiguousError("lost reply")

        with patch.object(t.client, "invoke", side_effect=lose_reply) as send:
            with self.assertRaises(inference.ProviderError):
                invoke(first, "budget-main")
            self.assertEqual(
                t.database.list_provider_invocations(first["id"])[0]["outcome"],
                "ambiguous",
            )
            with self.assertRaises(inference.ProviderBudgetError):
                invoke(second, "budget-alt")
            send.assert_called_once()
        views = ControlRoom(Database(t.database.path)).snapshot()["provider_budgets"]
        budget = next(row for row in views if row["run_id"] == second["id"])
        self.assertEqual(
            budget["scope_consumed_microusd"], {"run": 0, "grant": 0, "project": 10_000}
        )
        self.assertEqual(budget["remaining_microusd"]["project"], 9999)
