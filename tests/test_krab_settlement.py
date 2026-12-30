"""Recovery should block only the affected work and retain evidence of outcomes."""

import json
from contextlib import closing
from dataclasses import asdict, replace
from unittest import TestCase
from unittest.mock import Mock, patch

from magic_glass_box.db import ConcurrentUpdateError, ConflictError
from magic_glass_box.krab import (
    InboxAck,
    KrabClient,
    KrabError,
    KrabHTTPError,
    KrabIdentity,
    KrabSession,
)
from magic_glass_box.krab_reconciliation import (
    Assignment,
    delivery_digest,
    read_claim,
    reconcile_records,
    verify_project,
)
from magic_glass_box.service import ControlPlane
from magic_glass_box.storage.krab import pin_claim
from magic_glass_box.storage.recovery_confirmation import treatment
from magic_glass_box.storage.recovery_records import work_records
from magic_glass_box.supervision import Supervisor
from tests import test_interaction_transport as transport
from tests import test_krab_reconciliation as fixture
from tests import test_supervision as supervision
from tests.test_krab_reconciliation import AGENT, HUMAN, KEY


class SettlementTests(TestCase):
    def setUp(self):
        self.f = f = fixture.RouteTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.db = f.db
        self.control = f.control
        self.client = f.t.client
        self.args = dict(
            instance_name="Local Krab", project_key=KEY, krab_handle=AGENT.handle
        )

    def status(self, key, version=1):
        return self.control.change_krab_item_status(
            **self.args,
            session_id=transport.SESSION_ID,
            item_id=transport.REQUEST_ITEM_ID,
            status="closed.handled",
            expected_version=version,
            note="private note",
            idempotency_key=key,
        )

    def test_only_assignable_status_and_matching_route_can_create_a_pin(self):
        for status in ("under_review", "done", "available"):
            with self.subTest(status=status):
                self.f.route.claims = [fixture.claim(status=status)]
                with self.assertRaisesRegex(
                    ConflictError, "does not match this assignment"
                ):
                    self.f.create()
        self.f.route.claims = [fixture.claim(assignee=None)]
        with self.assertRaisesRegex(ConflictError, "assignee"):
            self.f.create()
        self.f.route.claims = [fixture.claim()]
        route = self.db.krab_route(KEY)
        read = read_claim(self.client, route, transport.CLAIM_ID)
        with closing(self.db.connect()) as db:
            for wrong in (
                replace(read, route=replace(route, scope="other-scope")),
                replace(
                    read,
                    assignment=replace(read.assignment, claim_id="clm_" + "f" * 32),
                ),
            ):
                with self.assertRaisesRegex(
                    ConflictError, "does not match this assignment"
                ):
                    pin_claim(
                        db,
                        route.scope,
                        "run_test",
                        transport.CLAIM_ID,
                        self.f.t.agent_identity["id"],
                        wrong,
                    )
            self.assertEqual(
                db.execute("SELECT count(*) FROM krab_claim_uses").fetchone()[0], 0
            )

    def test_member_reads_but_only_privileged_roles_inventory(self):
        project = self.f.route.project
        self.f.route.project = replace(project, role="member")
        verify_project(self.client, self.db.krab_route(KEY))
        with self.assertRaisesRegex(KrabError, "coordinator or admin"):
            self.f.observe()
        self.assertEqual(self.f.route.reads, [])
        self.f.route.project = replace(project, role="admin")
        self.assertEqual(self.f.observe()["claims"], 1)

    def test_cutover_between_remote_check_and_reservation_rejects_the_old_route(self):
        initial = self.db.krab_route(KEY)

        def cutover():
            self.f.next_scope()
            return (self.f.route.project,)

        self.client.projects = cutover
        self.client.ack_inbox = Mock()
        with self.assertRaisesRegex(
            ConcurrentUpdateError, "Krab project generation changed"
        ):
            self.control.ack_krab_inbox(
                **self.args, through=1, idempotency_key="mgb.ack:race"
            )
        self.assertNotEqual(initial, self.db.krab_route(KEY))
        self.client.ack_inbox.assert_not_called()
        with closing(self.db.connect()) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM krab_operations").fetchone()[0], 0
            )

    def test_review_checks_claim_version_and_kind_before_dispatch(self):
        self.db.select_krab_schema_contract(
            "Local Krab", schema_contract=9, expected_version=1
        )
        self.f.route.claims = [fixture.claim(status="under_review", version=4)]
        self.client.identity = KrabIdentity(HUMAN.user_id, HUMAN.handle, 1)
        self.client.review_work_claim = Mock(
            side_effect=AssertionError("sent review with wrong kind or version")
        )
        for kind, version in (("issue", 5), ("pull_request", 4)):
            with self.assertRaisesRegex(ConflictError, "version or kind changed"):
                self.control.review_krab_work_claim(
                    instance_name="Local Krab",
                    project_key=KEY,
                    krab_handle=HUMAN.handle,
                    session_id=transport.SESSION_ID,
                    claim_id=transport.CLAIM_ID,
                    kind=kind,
                    expected_version=version,
                    body="fixture",
                    action="approved",
                    idempotency_key="mgb.review:wrong",
                )
        self.client.review_work_claim.assert_not_called()
        self.assertFalse(self.f.records("krab_operation"))

    def test_matching_final_delivery_does_not_bridge_a_missing_claim_version(self):
        before = Assignment.from_claim(fixture.claim())
        after = replace(
            before, version=before.version + 2, status="under_review", review_round=1
        )
        row = dict(
            kind="krab_operation",
            state="received",
            operation="submit",
            event_seq=7,
            session_id=transport.SESSION_ID,
            item_id=transport.REQUEST_ITEM_ID,
            actor_id=AGENT.user_id,
            recipient_id=HUMAN.user_id,
            claim=asdict(before),
            result_claim=asdict(after),
        )
        observed = {
            "claims": {before.claim_id: asdict(after)},
            "deliveries": {
                "7": delivery_digest(
                    "item.created",
                    transport.SESSION_ID,
                    transport.REQUEST_ITEM_ID,
                    AGENT.user_id,
                    HUMAN.user_id,
                    before.claim_id,
                )
            },
        }
        reconcile_records([row], observed)
        self.assertEqual(row["state"], "uncertain")
        self.assertEqual(treatment(row), "settle")

    def test_explicit_refusal_allows_correction_but_cannot_replace_a_success(self):
        refusal = KrabHTTPError(409, "version_conflict", "private reason")
        ok = replace(
            self.client.request_item, status="closed.handled", version=3, event_seq=9
        )
        self.client.change_session_item_status = Mock(
            side_effect=[refusal, ok, refusal]
        )
        with self.assertRaises(KrabHTTPError):
            self.status("mgb.status:old")
        self.db.initialize()
        with self.assertRaises(ConflictError):
            self.status("mgb.status:old")
        self.assertEqual(self.status("mgb.status:new", 2), ok)
        with self.assertRaises(KrabHTTPError):
            self.status("mgb.status:new", 2)
        self.f.route.events = [fixture.event(9, kind="status.changed")]
        self.f.observe()
        ops = {r["state"]: r for r in self.f.records("krab_operation")}
        self.assertEqual(set(ops), {"refused", "received"})
        self.assertEqual(ops["refused"]["http_status"], 409)
        self.assertEqual(ops["received"]["event_seq"], 9)
        self.assertTrue(all(treatment(row) == "archive" for row in ops.values()))
        with closing(self.db.connect()) as db:
            self.assertNotIn("private reason", "".join(db.iterdump()))

    def test_server_error_and_ambiguous_refusal_remain_unsettled(self):
        self.client.change_session_item_status = Mock(
            side_effect=KrabHTTPError(503, "busy", "unavailable")
        )
        with self.assertRaises(KrabHTTPError):
            self.status("mgb.status:bad")
        with self.assertRaisesRegex(ConflictError, "unsettled"):
            self.status("mgb.status:retry", 2)
        self.client.change_session_item_status.assert_called_once()
        self.assertEqual(self.f.records("krab_operation")[0]["state"], "uncertain")

    def test_ambiguous_http_errors_never_release_an_intent(self):
        from magic_glass_box.krab_reconciliation import PreparedWrite

        for status, code in (
            (408, "timeout"),
            (409, "idempotency_conflict"),
            (400, "http_error"),
            (409, ""),
            (403, "   "),
            (500, "version_conflict"),
        ):
            with self.subTest(status=status, code=code):
                record = Mock()
                with (
                    self.assertRaises(KrabHTTPError),
                    PreparedWrite(self.client, lambda: "reserved").sending(record),
                ):
                    raise KrabHTTPError(status, code, "no details")
                record.assert_not_called()

    def test_definitive_refusals_cover_policy_validation_and_queue_limits(self):
        for i, (status, code) in enumerate(
            (
                (403, "forbidden"),
                (422, "validation_error"),
                (429, "queue_limit"),
                (400, "invalid_version"),
            )
        ):
            with self.subTest(status=status):
                self.client.ack_inbox = Mock(
                    side_effect=KrabHTTPError(status, code, "not persisted")
                )
                with self.assertRaises(KrabHTTPError):
                    self.control.ack_krab_inbox(
                        **self.args, through=i, idempotency_key=f"mgb.ack:key{i}"
                    )
                row = self.f.records("krab_operation")[0]
                self.assertEqual(
                    (row["state"], row.get("http_status")), ("refused", status)
                )
                self.client.ack_inbox.assert_called_once()
        self.assertEqual(len(self.f.records("krab_operation")), 4)

    def test_unknown_session_creation_blocks_same_participants_and_label_only(self):
        result = KrabSession(
            transport.SESSION_ID,
            KEY,
            "open",
            AGENT.user_id,
            "now",
            None,
            "private",
            (),
            (AGENT, HUMAN),
            transport.PROJECT_ID,
        )
        self.client.create_session = Mock(side_effect=[KrabError("offline"), result])

        def create(label, participants, key):
            return self.control.create_krab_session(
                **self.args,
                label=label,
                participant_handles=participants,
                idempotency_key=key,
            )

        with self.assertRaises(KrabError):
            create("private first", (HUMAN.handle, AGENT.handle), "mgb.session:first")
        with self.assertRaisesRegex(ConflictError, "unsettled"):
            create("private first", (AGENT.handle, HUMAN.handle), "mgb.session:retry")
        # Krab always includes the creator, even if it is omitted by the caller.
        with self.assertRaisesRegex(ConflictError, "unsettled"):
            create("private first", (HUMAN.handle,), "mgb.session:implicit")
        self.assertEqual(
            create(
                "private second", (HUMAN.handle, AGENT.handle), "mgb.session:second"
            ),
            result,
        )
        with closing(self.db.connect()) as db:
            self.assertNotIn("private first", "".join(db.iterdump()))
        self.assertEqual(self.client.create_session.call_count, 2)

    def test_unknown_ack_is_scoped_to_the_authenticated_inbox(self):
        self.client.ack_inbox = Mock(
            side_effect=[KrabError("offline"), InboxAck(KEY, 7, "now")]
        )
        with self.assertRaises(KrabError):
            self.control.ack_krab_inbox(
                **self.args, through=7, idempotency_key="mgb.ack:first"
            )
        with self.assertRaisesRegex(ConflictError, "unsettled"):
            self.control.ack_krab_inbox(
                **self.args, through=7, idempotency_key="mgb.ack:again"
            )
        self.client.identity = KrabIdentity(HUMAN.user_id, HUMAN.handle, 1)
        other = self.args | {"krab_handle": HUMAN.handle}
        self.control.ack_krab_inbox(**other, through=7, idempotency_key="mgb.ack:first")
        self.assertEqual(self.client.ack_inbox.call_count, 2)
        self.assertEqual(
            {row["state"] for row in self.f.records("krab_operation")},
            {"uncertain", "received"},
        )

    def test_managed_transport_timeout_does_not_direct_resubmission_or_expose_key(self):
        from tests.test_krab import FakeConnection

        wire = FakeConnection(None)
        wire.getresponse = Mock(side_effect=TimeoutError("lost"))
        real = KrabClient(
            "http://127.0.0.1:8765", "fixture", connection_factory=lambda *_: wire
        )
        real.whoami = self.client.whoami
        real.projects = self.client.projects
        self.control.client_factory = lambda *_: real
        with self.assertRaises(KrabError) as error:
            self.status("mgb.status:secret")
        self.assertIn("reconciliation", str(error.exception))
        self.assertNotIn("secret", str(error.exception))
        self.assertNotIn("retry", str(error.exception))
        self.assertEqual(len(wire.requests), 1)
        self.assertEqual(self.f.records("krab_operation")[0]["state"], "uncertain")

    def test_unlinked_delivery_blocks_both_keys_after_reopening(self):
        # Keep the run active. A freeze or a new run version would also
        # stop a second send and could hide a broken receipt check.
        worker = self.f.t
        run = worker.running_run()
        key = "mgb.request:original"
        with (
            patch.object(
                self.db,
                "open_interaction",
                side_effect=ConflictError("lost local transition"),
            ),
            self.assertRaisesRegex(ConflictError, "lost local transition"),
        ):
            worker.open_interaction(run, key=key)
        self.assertEqual(len(self.client.create_calls), 1)
        self.db.initialize()
        for retry in (key, "mgb.request:distinct"):
            with self.assertRaises(ConflictError):
                worker.open_interaction(run, key=retry)
            self.assertEqual(len(self.client.create_calls), 1)
        (row,) = self.f.records("krab_operation")
        self.assertEqual((row["state"], row["event_seq"]), ("unlinked", 7))
        self.assertFalse(self.db.get_run(run["id"])["interactions"])

    def test_freeze_keeps_the_verified_return_on_the_original_scope(self):
        run = self.f.t.running_run()
        scope = self.db.krab_route(KEY)

        def send(*args, **kw):
            self.f.next_scope()
            return self.client.request_item

        self.client.create_session_item = send
        with self.assertRaises(ConflictError):
            self.f.t.open_interaction(run)
        with closing(self.db.connect()) as db:
            (delivery,) = [
                row
                for row in work_records(db, scope.scope)
                if row["kind"] == "krab_operation"
            ]
        self.assertEqual(delivery["state"], "unlinked")
        self.assertEqual(delivery["event_seq"], 7)
        self.assertEqual(treatment(delivery), "hold")
        self.assertFalse(self.f.records("krab_operation"))
        self.assertFalse(self.db.get_run(run["id"])["interactions"])

    def append_acks(self, begin, end):
        route = self.db.krab_route(KEY)

        with closing(self.db.connect()) as db, db:
            for i in range(begin, end):
                now = self.db.now()
                db.execute(
                    "INSERT INTO krab_operations VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        str(i),
                        route.scope,
                        route.instance,
                        HUMAN.user_id,
                        f"{i:064x}",
                        "ack",
                        None,
                        HUMAN.user_id,
                        json.dumps({"through": i}),
                        now,
                    ),
                )
                db.execute(
                    "INSERT INTO krab_receipts VALUES (?,?,?,?)",
                    (str(i), None, json.dumps({"through": i}), now),
                )

    def test_check_old_delivery_before_summarizing_it(self):
        self.f.t.open_interaction(self.f.t.running_run())
        self.append_acks(1, 64)
        self.assertFalse(self.f.records("krab_history"))
        self.append_acks(64, 65)
        self.f.observe()
        self.assertFalse(self.f.records("krab_history"))
        ops = self.f.records("krab_operation")
        self.assertEqual(len(ops), 65)
        self.assertEqual(ops[-1]["state"], "uncertain")
        self.f.route.events = [fixture.event(7)]
        self.f.observe()
        (total,) = self.f.records("krab_history")
        self.assertEqual(
            (total["count"], total["counts"]), (1, {"question.received": 1})
        )
        self.assertEqual(len(self.f.records("krab_operation")), 64)

    def test_successful_traffic_cannot_crowd_out_an_earlier_unknown_effect(self):
        self.client.ack_inbox = Mock(side_effect=KrabError("offline"))
        with self.assertRaises(KrabError):
            self.control.ack_krab_inbox(
                **self.args, through=1, idempotency_key="mgb.ack:unknown"
            )

        def summary():
            (total,) = self.f.records("krab_history")
            operations = self.f.records("krab_operation")
            self.assertEqual(sum(treatment(o) == "settle" for o in operations), 1)
            self.assertEqual(total["count"] + len(operations), expected)
            self.assertEqual(treatment(total), "archive")
            return total["sha256"]

        self.append_acks(1, 4097)
        expected = 4097
        first = summary()
        self.assertEqual(summary(), first)
        self.append_acks(4097, 4098)
        expected += 1
        self.assertNotEqual(first, summary())
        with closing(self.db.connect()) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM krab_operations").fetchone()[0],
                expected,
            )


class ReminderTests(TestCase):
    def test_an_unconfirmed_reminder_stays_visible_until_its_retry_budget_expires(self):
        t = supervision.SupervisionDatabaseTests()
        self.addCleanup(t.doCleanups)
        t.setUp()
        db = t.database
        claim, due = t.create_claimed_escalation()
        client = transport.FakeInteractionClient()
        fixture.Route(client, project="prj_" + "2" * 32)
        client.remind_session_item = Mock(side_effect=KrabError("simulated timeout"))
        ctrl = ControlPlane(
            db, credential_resolver=Mock(), client_factory=lambda *a, **kw: client
        )
        s = Supervisor(
            db,
            supervision.FakeCoordinator(),
            ctrl,
            supervisor_id="supervisor-one",
            max_workers=1,
        )
        self.addCleanup(s.close)
        clock = due.isoformat(timespec="microseconds")
        for i, state in enumerate(("pending", "pending", "exhausted")):
            with patch.object(db, "now", return_value=clock):
                if i:
                    claim = db.claim_supervisor_escalation(owner_id="supervisor-one")
                s._run_escalation(claim)
                after = db.get_supervisor_escalation(claim["id"])
                clock = after["available_at"]
                self.assertEqual(after["state"], state)
                self.assertEqual(
                    db.get_interaction(claim["subject_id"])["state"], "open"
                )
        self.assertEqual(client.remind_session_item.call_count, 1)
        self.assertEqual(after["last_error_code"], "KrabUnsettledError")
