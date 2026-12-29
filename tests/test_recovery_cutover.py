"""A successor must never inherit archived work simply by replacing the freeze."""

import sqlite3
from contextlib import closing

from magic_glass_box.control_room import ControlRoom
from magic_glass_box.db import ConflictError, Database, NotFoundError
from magic_glass_box.domain import ProjectContext, WorkItemEnvelope
from magic_glass_box.storage.schema import SCHEMA_V64
from tests import test_inference_dispatch_service as inference
from tests import test_recovery_freeze as freeze
from tests import test_supervision as supervision
from tests import test_work_intake as intake
from tests import test_workflow_policy as policy
from tests.test_project_recovery import RecoveryFixture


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
        binding = db.bind_project_capability(
            project_key=key,
            capability_name="work.get",
            capability_version=1,
            sidecar_name="example-work-sidecar",
            mapping_name="primary",
            bound_by=t.user["id"],
        )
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

    def test_v64_upgrade_preserves_identity_and_suspended_status(self):
        old = Database(self.root / "old.db")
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
