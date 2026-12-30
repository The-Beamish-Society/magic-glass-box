"""Recovery should block only the affected work and retain evidence of outcomes."""

import json
from contextlib import closing
from dataclasses import asdict, replace
from unittest import TestCase
from unittest.mock import Mock, patch

from magic_glass_box.db import ConcurrentUpdateError, ConflictError
from magic_glass_box.krab import (
    InboxAck,
    InboxPage,
    KrabClient,
    KrabError,
    KrabHTTPError,
    KrabIdentity,
    KrabSession,
)
from magic_glass_box.krab_reconciliation import (
    Assignment,
    PreparedWrite,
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
        row = next(reconcile_records([row], observed, [row]))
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
        for status, code in (
            (408, "timeout"),
            (429, "unknown"),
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

    def test_each_documented_capacity_refusal_is_definitive(self):
        for code in (
            "queue_limit",
            "session_limit",
            "claim_limit",
            "event_limit",
            "rate_limit",
            "reminder_rate_limit",
        ):
            with self.subTest(code=code):
                record = Mock()
                with (
                    self.assertRaises(KrabHTTPError),
                    PreparedWrite(self.client, lambda: "reserved").sending(record),
                ):
                    raise KrabHTTPError(429, code, "full")
                record.assert_called_once_with("reserved", 429)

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
        self.client.identity = KrabIdentity(HUMAN.user_id, HUMAN.handle, 1)
        expected = replace(result, created_by_id=HUMAN.user_id)
        self.client.create_session = Mock(return_value=expected)
        self.assertEqual(
            self.control.create_krab_session(
                **(self.args | {"krab_handle": HUMAN.handle}),
                label="private first",
                participant_handles=(AGENT.handle, HUMAN.handle),
                idempotency_key="mgb.session:other-creator",
            ),
            expected,
        )
        self.client.create_session.assert_called_once()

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
        from magic_glass_box.recovery_review import settlement_counts

        self.assertEqual(settlement_counts([delivery]), {"krab_reconciliation": 1})
        self.assertFalse(self.f.records("krab_operation"))
        self.assertFalse(self.db.get_run(run["id"])["interactions"])

    def test_old_run_cannot_even_read_the_successor_project_before_a_question(self):
        running = self.f.t.running_run()
        self.f.next_scope()
        self.client.projects = Mock(side_effect=AssertionError("read successor"))
        with self.assertRaisesRegex(
            ConflictError, "Krab run belongs to a different generation"
        ):
            self.f.t.open_interaction(running)
        self.client.projects.assert_not_called()
        self.assertEqual(self.client.create_calls, [])

    def test_only_a_received_transition_can_become_uncertain_when_a_claim_moves(self):
        before = asdict(Assignment.from_claim(fixture.claim()))
        for state, action in (("refused", "archive"), ("unlinked", "hold")):
            with self.subTest(state=state):
                row = dict(
                    kind="krab_operation",
                    operation="submit",
                    state=state,
                    claim=before,
                    session_id=transport.SESSION_ID,
                    item_id=transport.REQUEST_ITEM_ID,
                    event_seq=7,
                    actor_id=AGENT.user_id,
                    recipient_id=HUMAN.user_id,
                )
                row = next(
                    reconcile_records([row], {"claims": {}, "deliveries": {}}, [row])
                )
                self.assertEqual(row["state"], state)
                self.assertEqual(treatment(row), action)

    def test_refused_claim_review_is_still_archivable_after_reassignment(self):
        self.db.select_krab_schema_contract(
            "Local Krab", schema_contract=9, expected_version=1
        )
        self.f.route.claims = [fixture.claim(status="under_review", version=4)]
        original = self.client.identity
        self.client.identity = KrabIdentity(HUMAN.user_id, HUMAN.handle, 1)
        self.client.review_work_claim = Mock(
            side_effect=KrabHTTPError(409, "version_conflict", "stale")
        )
        with self.assertRaises(KrabHTTPError):
            self.control.review_krab_work_claim(
                **(self.args | {"krab_handle": HUMAN.handle}),
                claim_id=transport.CLAIM_ID,
                kind="issue",
                session_id=transport.SESSION_ID,
                expected_version=4,
                body="fixture",
                action="approved",
                idempotency_key="mgb.review:stale",
            )
        self.client.identity = original
        self.f.route.claims = [fixture.claim(assignee=HUMAN, version=5)]
        self.f.observe()
        (row,) = self.f.records("krab_operation")
        self.assertEqual((row["state"], treatment(row)), ("refused", "archive"))

    def test_old_claim_reminders_are_summarized_without_dropping_uncertain_work(self):
        route = self.db.krab_route(KEY)
        assignment = asdict(Assignment.from_claim(fixture.claim()))
        data = json.dumps({"claim": assignment, "recipient_id": HUMAN.user_id})
        total = 4097
        with closing(self.db.connect()) as db, db:
            now = self.db.now()
            db.executemany(
                "INSERT INTO krab_operations VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    (
                        str(i),
                        route.scope,
                        route.instance,
                        AGENT.user_id,
                        f"{i:064x}",
                        "reminder",
                        transport.SESSION_ID,
                        transport.REQUEST_ITEM_ID,
                        data,
                        now,
                    )
                    for i in range(1, total + 1)
                ),
            )
            db.executemany(
                "INSERT INTO krab_receipts VALUES (?,?,?,?)",
                (
                    (
                        str(i),
                        transport.REQUEST_ITEM_ID,
                        json.dumps({"event_seq": i}),
                        now,
                    )
                    for i in range(1, total + 1)
                ),
            )
        (summary,) = self.f.records("krab_history")
        self.assertEqual(summary["counts"], {"reminder.received": total - 64})
        self.assertEqual(len(self.f.records("krab_operation")), 64)
        # One missing old event is still a settlement item. Keep the whole
        # generation's positive evidence on the other side of the limit.
        from magic_glass_box.krab import ActivityPage, WorkClaimRef

        ref = WorkClaimRef(transport.CLAIM_ID, "issue", "private-ref")

        def activity(key, *, after, limit, wait):
            page = tuple(
                fixture.event(i, kind="item.reminded", work_claim=ref)
                for i in range(
                    max(2, after + 1), min(max(2, after + 1) + limit, total + 1)
                )
            )
            return ActivityPage(key, after, page[-1].event_seq if page else after, page)

        self.client.activity = activity
        self.f.observe()
        (history,) = self.f.records("krab_history")
        self.assertEqual(history["count"], total - 65)
        ops = self.f.records("krab_operation")
        self.assertEqual(len(ops), 65)
        self.assertEqual(
            [row["event_seq"] for row in ops if treatment(row) == "settle"], [1]
        )
        self.f.route.claims = [fixture.claim(version=99)]
        self.f.observe()
        with self.assertRaisesRegex(ConflictError, "work inventory exceeds"):
            self.f.records("krab_operation")

    def pending_ack(self):
        self.client.ack_inbox = Mock(side_effect=KrabError("lost"))
        with self.assertRaises(KrabError):
            self.control.ack_krab_inbox(
                **self.args, through=7, idempotency_key="mgb.ack:lost"
            )
        (op,) = self.f.records("krab_operation")
        return op["id"]

    def test_inbox_read_can_confirm_a_cursor_without_replaying_the_request(self):
        from magic_glass_box.cli import _dispatch, build_parser

        op = self.pending_ack()
        self.client.inbox = Mock(return_value=InboxPage(KEY, 0, 0, 9, False, ()))
        self.control.krab_inbox(**self.args)
        self.assertEqual(self.f.records("krab_operation")[0]["state"], "uncertain")
        args = build_parser().parse_args(
            [
                "krab",
                "inbox",
                "Local Krab",
                KEY,
                "--as-user",
                AGENT.handle,
                "--reconcile-ack",
                op,
            ]
        )
        self.assertEqual(_dispatch(args, self.control)["acked_through"], 9)
        self.db.initialize()
        (row,) = self.f.records("krab_operation")
        self.assertEqual(
            (row["state"], row["through"], row["observed_through"]), ("observed", 7, 9)
        )
        self.assertEqual(treatment(row), "archive")
        # A late genuine return agrees with the recorded postcondition.
        self.db.finish_krab_operation(op, through=7)
        with self.assertRaises(ConflictError):
            self.db.finish_krab_operation(op, through=8)
        with self.assertRaises(ConflictError):
            self.control.ack_krab_inbox(
                **self.args, through=7, idempotency_key="mgb.ack:lost"
            )
        self.client.ack_inbox.assert_called_once()
        self.client.ack_inbox = Mock(return_value=InboxAck(KEY, 10, "now"))
        self.control.ack_krab_inbox(
            **self.args, through=10, idempotency_key="mgb.ack:next"
        )
        self.client.ack_inbox.assert_called_once()

    def test_cursor_exactly_at_the_requested_position_settles_without_resending(self):
        op = self.pending_ack()
        self.client.inbox = Mock(return_value=InboxPage(KEY, 0, 0, 7, False, ()))
        self.control.krab_inbox(**self.args, reconcile_ack=op)
        self.db.initialize()
        (row,) = self.f.records("krab_operation")
        self.assertEqual(
            (row["id"], row["state"], row["through"], row["observed_through"]),
            (op, "observed", 7, 7),
        )
        with self.assertRaises(ConflictError):
            self.control.ack_krab_inbox(
                **self.args, through=7, idempotency_key="mgb.ack:lost"
            )
        self.client.ack_inbox.assert_called_once()

    def test_cursor_needs_own_inbox_exact_route_and_positive_evidence(self):
        op = self.pending_ack()
        self.client.identity = KrabIdentity(HUMAN.user_id, HUMAN.handle, 1)
        high = InboxPage(KEY, 0, 0, 7, False, ())
        self.client.inbox = Mock(return_value=high)
        other = self.args | {"krab_handle": HUMAN.handle}
        with self.assertRaises(ConflictError):
            self.control.krab_inbox(**other, reconcile_ack=op)
        self.client.identity = KrabIdentity(AGENT.user_id, AGENT.handle, 1)
        for page in (
            replace(high, acked_through=6),
            replace(high, project_key="other"),
            replace(high, acked_through=True),
        ):
            self.client.inbox.return_value = page
            with self.assertRaises((KrabError, ConflictError)):
                self.control.krab_inbox(**self.args, reconcile_ack=op)
        self.assertEqual(self.f.records("krab_operation")[0]["state"], "uncertain")
        self.client.inbox.reset_mock()
        self.client.inbox.return_value = high
        self.f.route.project = replace(
            self.f.route.project, project_id="prj_" + "8" * 32
        )
        with self.assertRaisesRegex(KrabError, "project identity changed"):
            self.control.krab_inbox(**self.args, reconcile_ack=op)
        self.client.inbox.assert_not_called()
        self.assertEqual(self.f.records("krab_operation")[0]["state"], "uncertain")
        self.client.ack_inbox.assert_called_once()

    def test_reconciliation_requires_a_registered_route_before_reading_krab(self):
        op = self.pending_ack()
        other = self.db.create_krab_instance("Other Krab", "http://127.0.0.1:8766")
        self.db.store_krab_identity(
            other["id"], self.client.identity, "file:" + str(self.f.t.agent_token_path)
        )
        self.client.projects = Mock(side_effect=AssertionError("read projects"))
        self.client.inbox = Mock(side_effect=AssertionError("read inbox"))
        for wrong in (
            {"instance_name": "Other Krab"},
            {"project_key": "unregistered"},
        ):
            with (
                self.subTest(wrong=wrong),
                self.assertRaisesRegex(ConflictError, "registered project instance"),
            ):
                self.control.krab_inbox(**(self.args | wrong), reconcile_ack=op)
        self.client.projects.assert_not_called()
        self.client.inbox.assert_not_called()
        self.assertEqual(self.f.records("krab_operation")[0]["state"], "uncertain")

    def test_project_replaced_during_inbox_read_cannot_supply_evidence(self):
        op = self.pending_ack()

        def replace_project(*args, **kwargs):
            self.f.route.project = replace(
                self.f.route.project, project_id="prj_" + "8" * 32
            )
            return InboxPage(KEY, 0, 0, 9, False, ())

        self.client.inbox = Mock(side_effect=replace_project)
        with self.assertRaisesRegex(KrabError, "project identity changed"):
            self.control.krab_inbox(**self.args, reconcile_ack=op)
        self.client.inbox.assert_called_once()
        self.assertEqual(self.f.records("krab_operation")[0]["state"], "uncertain")
        self.client.ack_inbox.assert_called_once()

    def test_an_inbox_cursor_can_only_settle_a_pending_ack(self):
        self.client.inbox = Mock(return_value=InboxPage(KEY, 0, 0, 7, False, ()))
        self.client.change_session_item_status = Mock(side_effect=KrabError("lost"))
        with self.assertRaises(KrabError):
            self.status("mgb.status:missing")
        (status,) = self.f.records("krab_operation")
        with self.assertRaisesRegex(ConflictError, "no pending acknowledgement"):
            self.control.krab_inbox(**self.args, reconcile_ack=status["id"])
        self.client.ack_inbox = Mock(return_value=InboxAck(KEY, 7, "now"))
        self.control.ack_krab_inbox(
            **self.args, through=7, idempotency_key="mgb.ack:ok"
        )
        (ack,) = [
            r for r in self.f.records("krab_operation") if r["operation"] == "ack"
        ]
        with self.assertRaisesRegex(ConflictError, "no pending acknowledgement"):
            self.control.krab_inbox(**self.args, reconcile_ack=ack["id"])
        self.assertEqual(
            {r["operation"]: r["state"] for r in self.f.records("krab_operation")},
            {"status": "uncertain", "ack": "received"},
        )

    def test_successor_cursor_cannot_settle_a_predecessor_ack(self):
        op = self.pending_ack()
        route = self.db.krab_route(KEY)
        self.f.next_scope()
        self.client.inbox = Mock(return_value=InboxPage(KEY, 0, 0, 9, False, ()))
        with self.assertRaisesRegex(ConflictError, "no pending acknowledgement"):
            self.control.krab_inbox(**self.args, reconcile_ack=op)
        self.assert_pending_ack(route.scope, op)

    def test_cursor_cannot_cross_cutover_during_read(self):
        op = self.pending_ack()
        route = self.db.krab_route(KEY)

        def cutover(*args, **kwargs):
            self.f.next_scope()
            return InboxPage(KEY, 0, 0, 7, False, ())

        self.client.inbox = cutover
        with self.assertRaisesRegex(
            ConcurrentUpdateError, "Krab project generation changed"
        ):
            self.control.krab_inbox(**self.args, reconcile_ack=op)
        self.assert_pending_ack(route.scope, op)

    def assert_pending_ack(self, scope, op):
        with closing(self.db.connect()) as db:
            (row,) = [
                r for r in work_records(db, scope) if r["kind"] == "krab_operation"
            ]
            self.assertEqual((row["id"], row["state"]), (op, "uncertain"))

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

    def test_observed_and_refused_acks_share_the_received_history_window(self):
        op = self.pending_ack()
        self.client.inbox = Mock(return_value=InboxPage(KEY, 0, 0, 9, False, ()))
        self.control.krab_inbox(**self.args, reconcile_ack=op)
        self.client.ack_inbox = Mock(
            side_effect=KrabHTTPError(409, "version_conflict", "not applied")
        )
        with self.assertRaises(KrabHTTPError):
            self.control.ack_krab_inbox(
                **self.args, through=10, idempotency_key="mgb.ack:again"
            )
        self.append_acks(1, 65)
        (history,) = self.f.records("krab_history")
        self.assertEqual(history["count"], 2)
        self.assertEqual(history["counts"], {"ack.observed": 1, "ack.refused": 1})
        recent = self.f.records("krab_operation")
        self.assertEqual(len(recent), 64)
        self.assertEqual({row["state"] for row in recent}, {"received"})
        with closing(self.db.connect()) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM krab_receipts").fetchone()[0], 66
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
    def escalation(self):
        t = supervision.SupervisionDatabaseTests()
        self.addCleanup(t.doCleanups)
        t.setUp()
        db = t.database
        claim, due = t.create_claimed_escalation()
        client = transport.FakeInteractionClient()
        fixture.Route(client, project="prj_" + "2" * 32)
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
        return db, client, claim, s, clock

    def test_an_unconfirmed_reminder_stays_visible_until_its_retry_budget_expires(self):
        db, client, claim, s, clock = self.escalation()
        client.remind_session_item = Mock(side_effect=KrabError("simulated timeout"))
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

    def test_only_a_proven_capacity_refusal_rotates_the_scheduled_reminder_key(self):
        from magic_glass_box.krab import SessionItemReminder

        db, client, claim, s, clock = self.escalation()

        def result(key, session, item, **kwargs):
            return SessionItemReminder(
                9,
                key,
                session,
                item,
                db.get_interaction(claim["subject_id"])["recipient"]["krab_user_id"],
            )

        client.remind_session_item = Mock(
            side_effect=KrabHTTPError(429, "reminder_rate_limit", "full")
        )
        with patch.object(db, "now", return_value=clock):
            s._run_escalation(claim)
        pending = db.get_supervisor_escalation(claim["id"])
        self.assertEqual(pending["state"], "pending")
        db.initialize()
        # A refusal permits a new key only on a new scheduled attempt.
        self.assertEqual(db.supervisor_reminder_key(claim), claim["idempotency_key"])
        client.remind_session_item.side_effect = result
        with patch.object(db, "now", return_value=pending["available_at"]):
            retry = db.claim_supervisor_escalation(owner_id="supervisor-one")
            s._run_escalation(retry)
        final = db.get_supervisor_escalation(claim["id"])
        self.assertEqual((final["state"], final["attempt_count"]), ("delivered", 2))
        self.assertEqual(claim["idempotency_key"], retry["idempotency_key"])
        self.assertEqual(
            [
                c.kwargs["idempotency_key"]
                for c in client.remind_session_item.call_args_list
            ],
            [claim["idempotency_key"], claim["idempotency_key"] + ":2"],
        )
        self.assertEqual(final["krab_event_seq"], 9)

    def test_after_a_refusal_then_a_timeout_the_derived_key_is_held(self):
        db, client, claim, s, clock = self.escalation()
        client.remind_session_item = Mock(
            side_effect=[KrabHTTPError(429, "queue_limit", "full"), KrabError("lost")]
        )
        original = claim["idempotency_key"]
        for i in range(3):
            with patch.object(db, "now", return_value=clock):
                if i:
                    claim = db.claim_supervisor_escalation(owner_id="supervisor-one")
                    self.assertEqual(db.supervisor_reminder_key(claim), original + ":2")
                s._run_escalation(claim)
                after = db.get_supervisor_escalation(claim["id"])
                clock = after["available_at"]
        self.assertEqual(
            (after["state"], after["last_error_code"]),
            ("exhausted", "KrabUnsettledError"),
        )
        self.assertEqual(client.remind_session_item.call_count, 2)

    def test_denial_without_capacity_evidence_cannot_rotate_a_reminder_key(self):
        db, client, claim, s, clock = self.escalation()
        client.remind_session_item = Mock(
            side_effect=KrabHTTPError(403, "forbidden", "no")
        )
        with patch.object(db, "now", return_value=clock):
            s._run_escalation(claim)
        pending = db.get_supervisor_escalation(claim["id"])
        with patch.object(db, "now", return_value=pending["available_at"]):
            retry = db.claim_supervisor_escalation(owner_id="supervisor-one")
            self.assertEqual(retry["idempotency_key"], claim["idempotency_key"])
            s._run_escalation(retry)
        client.remind_session_item.assert_called_once()
