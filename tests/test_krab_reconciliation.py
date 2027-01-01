"""Recovery with two generations on the same Krab project."""

import json
from contextlib import closing
from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock, call, patch

from magic_glass_box.db import ConcurrentUpdateError, ConflictError
from magic_glass_box.domain import InteractionKind, WorkItemEnvelope, content_sha256
from magic_glass_box.krab import (
    ActivityEvent,
    ActivityPage,
    KrabError,
    KrabProject,
    KrabUserRef,
    WorkClaim,
    WorkClaimPage,
)
from magic_glass_box.storage.recovery_confirmation import treatment
from magic_glass_box.storage.recovery_records import work_records
from tests import test_interaction_transport as transport
from tests import test_recovery_cutover as cuts
from tests.test_project_recovery import RecoveryFixture

KEY = "box-project"
AGENT = KrabUserRef(transport.AGENT_USER_ID, "agent_one")
HUMAN = KrabUserRef(transport.REVIEWER_USER_ID, "reviewer")


def claim(**kwargs):
    return replace(
        WorkClaim(
            transport.CLAIM_ID,
            KEY,
            "issue",
            "private-ref",
            "claimed",
            2,
            0,
            AGENT,
            HUMAN,
            "then",
            "now",
        ),
        **kwargs,
    )


class Route:
    def __init__(self, client, key=KEY, project=transport.PROJECT_ID):
        self.project = KrabProject(project, key, "coordinator", "sensitive label", ())
        self.claims = []
        self.events = []
        self.reads = []
        client.projects = lambda: (self.project,)
        client.work_claims = self.work_claims
        client.activity = self.activity

    def work_claims(self, key, *, kind):
        self.reads.append(kind)
        return WorkClaimPage(key, kind, tuple(c for c in self.claims if c.kind == kind))

    def activity(self, key, *, after, limit, wait):
        self.reads.append(after)
        page = tuple(e for e in self.events if e.event_seq > after)[: min(1, limit)]
        return ActivityPage(key, after, page[-1].event_seq if page else after, page)


def event(seq, **values):
    return replace(
        ActivityEvent(
            seq,
            "item.created",
            KEY,
            transport.SESSION_ID,
            transport.REQUEST_ITEM_ID,
            AGENT,
            AGENT,
            HUMAN,
            None,
            None,
            "open.pending",
            "open.pending",
            1,
            "today",
            "sensitive title",
        ),
        **values,
    )


class RouteTests(TestCase):
    def setUp(self):
        self.t = t = transport.InteractionTransportTests()
        self.addCleanup(t.doCleanups)
        t.setUp()
        self.route = Route(t.client)
        self.route.claims = [claim()]
        self.db = t.database
        self.control = t.control

    def next_scope(self):
        t = self.t
        before = t.work_item
        cuts.CutoverTests().successor_fixture(t.database, "box-project")
        t.work_item = t.database.import_work_item(
            project_key="box-project",
            imported_by=t.operator["id"],
            envelope=WorkItemEnvelope.from_mapping(
                {
                    "schema_version": 1,
                    "source": "manual",
                    "external_id": "transport-test-item",
                    "source_updated_at": "2026-10-09T12:00:00Z",
                    "title": "Exercise interaction transport",
                    "brief": "Provide a pinned assignment for the replacement.",
                }
            ),
        )
        self.assertEqual(t.work_item["external_id"], before["external_id"])
        self.assertNotEqual(t.work_item["id"], before["id"])

    def test_old_claim_cannot_be_taken_by_successor(self):
        t = self.t
        claim = "clm_" + "1" * 32
        t.database.create_run(
            project_key="box-project",
            profile_name="Disposable Worker",
            work_item_id=t.work_item["id"],
            requested_by=t.operator["id"],
            krab_session_id=transport.SESSION_ID,
            krab_claim_id=claim,
        )
        self.next_scope()
        with self.assertRaises(ConflictError):
            t.database.create_run(
                project_key="box-project",
                profile_name="Disposable Worker",
                work_item_id=t.work_item["id"],
                requested_by=t.operator["id"],
                krab_session_id=transport.SESSION_ID,
                krab_claim_id=claim,
            )

    def test_unseen_claim_needs_fresh_correlation(self):
        t = self.t
        self.next_scope()
        with self.assertRaises(ConflictError):
            t.running_run(claim_id="clm_" + "5" * 32)

    def questions(self, *, private, replace_project=None):
        t = self.t
        if private:
            t.database.select_krab_schema_contract(
                "Local Krab", schema_contract=9, expected_version=1
            )
        old = replace(t.client.request_item, reply_binding_present=private)
        t.client.request_item = old
        first = t.open_interaction(t.running_run())
        if replace_project is None:
            self.next_scope()
        else:
            replace_project()
        current = t.running_run()
        new = replace(
            old,
            item_id="itm_" + "e" * 32,
            event_seq=9,
            history=(replace(old.history[0], event_seq=9),),
        )
        t.client.request_item = new
        second = t.control.open_interaction(
            current["id"],
            kind=InteractionKind.APPROVAL,
            recipient_krab_handle="reviewer",
            title="Replacement question",
            body="Fixture",
            idempotency_key="mgb.request:9876",
            expected_run_version=current["version"],
        )
        late = replace(
            t.client.response_item,
            reply_binding_present=private,
            in_reply_to_item_id=old.item_id if private else None,
            history=(replace(t.client.response_item.history[0], event_seq=10),),
        )
        contents = {item.item_id: item for item in [old, new, late]}
        t.client.get_session_item = lambda project_key, session_id, item_id: contents[
            item_id
        ]
        return first, second, late

    def test_exact_reply_does_not_answer_successor(self):
        t = self.t
        first, second, late = self.questions(private=True)
        with self.assertRaisesRegex(KrabError, "reply binding"):
            t.control.accept_interaction_response(
                second["id"], response_item_id=late.item_id, expected_version=1
            )
        t.control.accept_interaction_response(
            first["id"], response_item_id=late.item_id, expected_version=1
        )
        self.assertEqual(t.database.get_interaction(second["id"])["state"], "open")
        answered = t.database.get_interaction(first["id"])
        self.assertEqual(answered["state"], "answered")
        self.assertEqual([e["sequence"] for e in answered["events"]], [1, 2])
        self.assertEqual(answered["events"][-1]["krab_item_id"], late.item_id)
        with closing(self.db.connect()) as db:
            original = self.db.get_project(KEY)["id"]
            (record,) = [
                r for r in work_records(db, original) if r["kind"] == "interaction"
            ]
        self.assertEqual(record["reply_seq"], 10)
        self.assertEqual(
            record["reply_to_sha256"], content_sha256(first["request_item_id"])
        )
        self.assertEqual(
            record["response_item_id_sha256"], content_sha256(late.item_id)
        )
        self.assertEqual(
            t.database.get_run(first["run_id"])["state"], "waiting_for_input"
        )

    def test_uncorrelated_legacy_reply_must_be_held(self):
        t = self.t
        first, second, late = self.questions(private=False)
        with self.assertRaises((ConflictError, KrabError)):
            t.control.accept_interaction_response(
                second["id"], response_item_id=late.item_id, expected_version=1
            )
        for item in (first, second):
            self.assertEqual(t.database.get_interaction(item["id"])["state"], "open")

    def test_cutover_during_remote_read_requires_correlation_on_write(self):
        t = self.t
        first = t.open_interaction(t.running_run())
        original = t.client.get_session_item

        def read(*args):
            item = original(*args)
            if item.item_id == transport.RESPONSE_ITEM_ID:
                self.next_scope()
            return item

        t.client.get_session_item = read
        with self.assertRaises((ConflictError, KrabError)):
            t.control.accept_interaction_response(
                first["id"],
                response_item_id=transport.RESPONSE_ITEM_ID,
                expected_version=1,
            )
        self.assertEqual(t.database.get_interaction(first["id"])["state"], "open")

    def records(self, kind):
        with closing(self.db.connect()) as db:
            return [
                r
                for r in work_records(db, self.db.get_project(KEY)["scope_id"])
                if r["kind"] == kind
            ]

    def observe(self):
        project = self.db.get_project(KEY)
        if not self.db.recovery_authority(KEY, "operator")["enabled"]:
            self.db.set_recovery_authority(
                KEY,
                user_handle="operator",
                generation=project["generation"],
                enabled=True,
                expected_version=0,
                changed_by="operator",
            )
        return self.control.observe_recovery_krab(
            KEY,
            recorded_by="operator",
            generation=project["generation"],
            krab_handle=AGENT.handle,
        )

    def create(self):
        return self.control.create_run(
            project_key=KEY,
            profile_name="Disposable Worker",
            work_item_id=self.t.work_item["id"],
            requested_by_handle="operator",
            krab_session_id=transport.SESSION_ID,
            krab_claim_id=transport.CLAIM_ID,
        )

    def test_observed_release_then_assignment_is_usable_after_restart(self):
        self.create()
        self.next_scope()
        with self.assertRaises(ConflictError):
            self.create()
        self.route.claims = [claim(status="available", assignee=None, version=3)]
        self.observe()
        self.db.initialize()
        self.route.claims = [claim(version=4)]
        run = self.create()
        # The v3 observation authorized the v4 pin, but recovery still has
        # to review the new assignment before it can archive this use.
        self.assertEqual(treatment(self.records("krab_pin")[0]), "settle")
        self.observe()
        (pin,) = self.records("krab_pin")
        self.assertEqual(
            (
                pin["id"],
                pin["claim_id"],
                pin["claim_kind"],
                pin["claim_version"],
                pin["assignee_id"],
                pin["review_round"],
            ),
            (run["id"], transport.CLAIM_ID, "issue", 4, AGENT.user_id, 0),
        )
        self.assertEqual(treatment(pin), "archive")
        self.assertNotIn("private-ref", json.dumps(pin))
        # Once the available observation has been superseded, the original
        # assignment is still usable on its exact pin, even after restart.
        self.db.initialize()
        continuation = self.create()
        self.assertNotEqual(continuation["id"], run["id"])
        self.assertEqual({p["claim_version"] for p in self.records("krab_pin")}, {4})
        self.route.claims = [claim(version=6)]
        with self.assertRaises(ConflictError):
            self.create()

    def test_reject_changed_assignment_between_read_and_pin(self):
        self.next_scope()
        self.route.claims = [claim(status="available", assignee=None, version=3)]
        self.observe()
        for changed in (
            {"version": 5},
            {"status": "active"},
            {"review_round": 1},
            {"kind": "pull_request"},
            {"external_id": "other"},
            {"assignee": HUMAN},
            {"assignee": None},
        ):
            with self.subTest(changed=changed), self.assertRaises(ConflictError):
                self.route.claims = [replace(claim(version=4), **changed)]
                self.create()
        self.assertEqual(self.records("krab_pin"), [])
        self.route.claims = [claim(version=4)]

        def advance(*args, **kwargs):
            page = self.route.work_claims(*args, **kwargs)
            if kwargs["kind"] == "pull_request":
                self.next_scope()
            return page

        self.t.client.work_claims = advance
        with self.assertRaises(ConflictError):
            self.create()

    def test_explicit_local_claim_without_evidence_needs_reconciliation(self):
        run = self.t.running_run(claim_id=transport.CLAIM_ID)
        (pin,) = self.records("krab_pin")
        self.assertEqual(pin["id"], run["id"])
        self.assertEqual(treatment(pin), "settle")
        self.observe()
        self.assertEqual(treatment(self.records("krab_pin")[0]), "settle")

    def test_verified_complete_bounded_read_and_no_text(self):
        actor = AGENT.user_id
        self.route.claims = []
        empty = self.observe()
        self.assertEqual(
            (empty["claims"], empty["events"], empty["cursor"], empty["actor_id"]),
            (0, 0, 0, actor),
        )
        self.route.claims = [
            claim(),
            claim(kind="pull_request", claim_id="clm_" + "9" * 32),
        ]
        self.route.events = [event(7), event(15, item_id=transport.RESPONSE_ITEM_ID)]
        self.route.reads.clear()
        full = self.observe()
        self.assertEqual((full["claims"], full["events"], full["cursor"]), (2, 2, 15))
        self.assertIn(15, self.route.reads)
        self.assertNotEqual(full["sha256"], empty["sha256"])
        self.route.events[0] = event(7, untrusted_title="other")
        self.route.claims.reverse()
        self.assertEqual(self.observe()["sha256"], full["sha256"])
        self.route.claims[0] = replace(self.route.claims[0], version=4)
        self.assertNotEqual(self.observe()["sha256"], full["sha256"])
        with closing(self.db.connect()) as db:
            dump = "".join(db.iterdump())
        for hidden in (
            "sensitive title",
            "sensitive label",
            "private-ref",
            transport.AGENT_TOKEN,
        ):
            self.assertNotIn(hidden, dump)

    def test_admin_can_still_supply_the_recovery_inventory(self):
        self.route.project = replace(self.route.project, role="admin")
        self.assertEqual(self.observe()["claims"], 1)

    def test_project_role_is_required_before_first_read_and_after_last_page(self):
        self.check_restricted_role("member")

    def test_partial_reviewer_activity_never_establishes_a_recovery_inventory(self):
        self.check_restricted_role("reviewer")

    def check_restricted_role(self, role):
        coordinator = self.route.project
        restricted = replace(coordinator, role=role)
        self.route.project = restricted
        with self.assertRaisesRegex(KrabError, "coordinator or admin"):
            self.observe()
        self.assertEqual(self.route.reads, [])
        self.t.client.projects = Mock(side_effect=[(coordinator,), (restricted,)])
        with self.assertRaisesRegex(KrabError, "coordinator or admin"):
            self.observe()
        self.assertIn(0, self.route.reads)
        with closing(self.db.connect()) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM krab_inventories").fetchone()[0], 0
            )

    def test_shared_capacity_counts_both_claim_lists_including_the_last_page(self):
        from magic_glass_box import krab_reconciliation as scope

        self.route.claims.append(claim(kind="pull_request", claim_id="clm_" + "a" * 32))
        with patch.object(scope, "MAX_CLAIMS", 2):
            self.assertEqual(self.observe()["claims"], 2)
            self.route.claims.append(
                claim(kind="pull_request", claim_id="clm_" + "8" * 32)
            )
            with self.assertRaisesRegex(KrabError, "exceeds"):
                self.observe()

    def test_a_slow_reader_cannot_overwrite_the_first_committed_observation(self):
        def during_read(*args, **kwargs):
            self.t.client.activity = self.route.activity
            self.observe()
            return self.route.activity(*args, **kwargs)

        self.t.client.activity = during_read
        with self.assertRaises(ConcurrentUpdateError):
            self.observe()
        with closing(self.db.connect()) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM krab_inventories").fetchone()[0], 1
            )

    def test_full_activity_page_requires_one_more_nonblocking_read(self):
        events = tuple(event(i) for i in range(1, 101))

        def pages(items):
            cursor = items[-1].event_seq
            return Mock(
                side_effect=(
                    ActivityPage(KEY, 0, cursor, items),
                    ActivityPage(KEY, cursor, cursor, ()),
                )
            )

        self.t.client.activity = pages(events)
        self.assertEqual(self.observe()["events"], 100)
        self.assertEqual(
            self.t.client.activity.call_args_list,
            [
                call(KEY, after=0, limit=100, wait=0),
                call(KEY, after=100, limit=100, wait=0),
            ],
        )
        for bad in (
            events + (event(101),),
            (event(7), event(7)),
            (event(7), event(5)),
            (event(7, project_key="other"),),
        ):
            self.t.client.activity = pages(bad)
            with self.assertRaises(KrabError):
                self.observe()
        with closing(self.db.connect()) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM krab_inventories").fetchone()[0], 1
            )

    def test_activity_evidence_binds_current_status_and_claim_without_title(self):
        from magic_glass_box.krab import WorkClaimRef

        def digest(**extra):
            self.route.events = [event(7, **extra)]
            self.observe()
            with closing(self.db.connect()) as db:
                raw = db.execute(
                    "SELECT inventory_json FROM krab_inventories "
                    "ORDER BY sequence DESC LIMIT 1"
                ).fetchone()[0]
            return json.loads(raw)["activity_sha256"]

        first = digest()
        self.assertEqual(first, digest(untrusted_title="someone changed this"))
        self.assertNotEqual(first, digest(current_status="closed.handled"))
        self.assertNotEqual(
            first, digest(work_claim=WorkClaimRef(transport.CLAIM_ID, "issue", "ref"))
        )

    def test_non_delivery_receipt_does_not_skip_later_delivery_checks(self):
        from magic_glass_box.krab_reconciliation import reconcile_records

        records = [
            {"kind": "krab_operation", "operation": "ack", "state": "received"},
            {
                "kind": "krab_operation",
                "operation": "send",
                "state": "received",
                "event_seq": 7,
                "item_id": transport.REQUEST_ITEM_ID,
                "session_id": transport.SESSION_ID,
                "actor_id": AGENT.user_id,
                "recipient_id": HUMAN.user_id,
            },
        ]
        records = list(reconcile_records(records, {"claims": {}, "deliveries": {}}, ()))
        self.assertEqual([r["state"] for r in records], ["received", "uncertain"])

    def test_identity_scope_cursor_and_changes_between_pages(self):
        old = self.route.project
        for bad in (
            replace(old, project_id="prj_" + "e" * 32),
            replace(old, role="member"),
        ):
            self.route.project = bad
            with self.assertRaises(KrabError):
                self.observe()
        self.route.project = old
        self.t.client.activity = lambda key, **kw: ActivityPage(KEY, 0, 1, ())
        with self.assertRaises(KrabError):
            self.observe()

        def changed(*args, **kwargs):
            self.route.claims.append(
                claim(kind="pull_request", claim_id="clm_" + "2" * 32)
            )
            return self.route.activity(*args, **kwargs)

        self.t.client.activity = changed
        with self.assertRaises(KrabError):
            self.observe()

    def test_timed_out_question_leaves_one_unsettled_intent_without_replay(self):
        r = self.t.running_run()

        def fail(*args, **kwargs):
            (intent,) = self.records("krab_operation")
            self.assertEqual(treatment(intent), "settle")
            raise KrabError("connection lost")

        with patch.object(
            self.t.client, "create_session_item", side_effect=fail
        ) as send:
            with self.assertRaisesRegex(KrabError, "connection lost"):
                self.t.open_interaction(r)
            with self.assertRaises(ConflictError):
                self.t.open_interaction(r)
            self.assertEqual(send.call_count, 1)
        self.assertEqual(len(self.records("krab_operation")), 1)
        self.assertEqual(self.db.get_run(r["id"])["state"], "running")

    def test_reassignment_blocks_both_question_and_reminder_on_a_pinned_run(self):
        from magic_glass_box.domain import RunState
        from magic_glass_box.krab import WorkClaimRef

        run = self.create()
        for state in (RunState.PREPARING, RunState.RUNNING):
            run = self.db.transition_run(
                run["id"], target=state, expected_version=run["version"]
            )
        self.t.client.request_item = replace(
            self.t.client.request_item,
            work_claim=WorkClaimRef(transport.CLAIM_ID, "issue", "private-ref"),
        )
        self.route.claims = [claim(version=4)]
        with self.assertRaisesRegex(ConflictError, "assignment changed"):
            self.t.open_interaction(run)
        self.assertFalse(self.t.client.create_calls)
        self.route.claims = [claim()]
        opened = self.t.open_interaction(run)
        self.route.claims = [claim(version=4)]
        with self.assertRaisesRegex(ConflictError, "assignment changed"):
            self.control.remind_interaction(
                opened["id"], idempotency_key="mgb.reminder:5678"
            )
        self.assertFalse(self.t.client.reminder_calls)
        self.route.claims = [claim()]
        self.control.remind_interaction(
            opened["id"], idempotency_key="mgb.reminder:5678"
        )
        self.assertEqual(len(self.t.client.reminder_calls), 1)

    def test_run_and_interaction_are_rechecked_after_the_remote_read(self):
        from magic_glass_box.domain import RunState

        run = self.t.running_run()

        def cancel():
            self.db.transition_run(
                run["id"], target=RunState.CANCELLED, expected_version=run["version"]
            )
            return (self.route.project,)

        with (
            patch.object(self.t.client, "projects", side_effect=cancel),
            self.assertRaisesRegex(ConcurrentUpdateError, "question run"),
        ):
            self.t.open_interaction(run)
        self.assertFalse(self.t.client.create_calls)
        opened = self.t.open_interaction(self.t.running_run())

        def answer():
            self.db.answer_interaction(
                opened["id"],
                response_item_id=transport.RESPONSE_ITEM_ID,
                expected_version=1,
            )
            return (self.route.project,)

        with (
            patch.object(self.t.client, "projects", side_effect=answer),
            self.assertRaisesRegex(ConflictError, "open interaction"),
        ):
            self.control.remind_interaction(
                opened["id"], idempotency_key="mgb.reminder:5678"
            )
        self.assertFalse(self.t.client.reminder_calls)
        self.assertEqual(len(self.records("krab_operation")), 1)

    def test_coordinator_must_not_attach_a_message_to_inherited_work(self):
        self.next_scope()
        for unowned in (claim(), claim(status="available", assignee=None)):
            self.route.claims = [unowned]
            with self.assertRaises(ConflictError):
                self.control.send_krab_item(
                    instance_name="Local Krab",
                    project_key=KEY,
                    krab_handle=AGENT.handle,
                    session_id=transport.SESSION_ID,
                    recipient_handle=HUMAN.handle,
                    title="test",
                    body="test",
                    idempotency_key="mgb.send:1234",
                    generation=2,
                    claim_id=unowned.claim_id,
                )
        self.assertFalse(self.t.client.create_calls)
        self.assertFalse(self.records("krab_operation"))

    def test_question_and_reminder_preserve_only_verified_delivery_metadata(self):
        opened = self.t.open_interaction(self.t.running_run())
        self.control.remind_interaction(
            opened["id"], idempotency_key="mgb.reminder:1234"
        )
        self.route.events = [event(7), event(9, kind="item.reminded")]
        self.observe()
        ops = self.records("krab_operation")
        self.assertEqual({o["operation"] for o in ops}, {"question", "reminder"})
        for op in ops:
            self.assertEqual(treatment(op), "archive")
            self.assertEqual(op["interaction_id"], opened["id"])
            self.assertEqual(op["run_id"], opened["run_id"])
            self.assertEqual(
                op["item_id_sha256"], content_sha256(opened["request_item_id"])
            )
            self.assertEqual(
                op["session_id_sha256"], content_sha256(transport.SESSION_ID)
            )
            self.assertNotIn(opened["request_item_id"], json.dumps(op))
            self.assertNotIn(transport.SESSION_ID, json.dumps(op))
            self.assertEqual(op["actor_id"], AGENT.user_id)
            self.assertEqual(op["recipient_id"], HUMAN.user_id)
        with closing(self.db.connect()) as db:
            dump = "".join(db.iterdump())
        for hidden in ("mgb.request:1234", "SECRET QUESTION BODY", "Approval needed"):
            self.assertNotIn(hidden, dump)
        self.next_scope()
        with self.assertRaises(ConflictError):
            self.control.remind_interaction(
                opened["id"], idempotency_key="mgb.reminder:9876"
            )
        self.assertEqual(len(self.t.client.reminder_calls), 1)

    def test_delivery_belongs_to_original_even_if_cutover_wins_during_send(self):
        r = self.t.running_run()

        def cut(*args, **kwargs):
            self.next_scope()
            return self.t.client.request_item

        self.t.client.create_session_item = cut
        with self.assertRaises(ConflictError):
            self.t.open_interaction(r)
        self.assertFalse(self.db.get_run(r["id"])["interactions"])
        self.assertFalse(self.records("krab_operation"))
        with closing(self.db.connect()) as db:
            original = self.db.get_project(KEY)["id"]
            (intent,) = [
                row
                for row in work_records(db, original)
                if row["kind"] == "krab_operation"
            ]
        self.assertEqual(intent["run_id"], r["id"])
        self.assertEqual(treatment(intent), "hold")
        self.assertEqual(intent["state"], "unlinked")

    def test_bindings_include_project_id_even_for_claimless_questions(self):
        self.route.project = replace(self.route.project, project_id="prj_" + "d" * 32)
        with self.assertRaises(KrabError):
            self.t.open_interaction(self.t.running_run())
        self.assertFalse(self.t.client.create_calls)

    def test_submission_is_reserved_before_send_and_exact_replay_is_verified(self):
        self.db.select_krab_schema_contract(
            "Local Krab", schema_contract=9, expected_version=1
        )
        original = claim(version=3, status="active")
        self.route.claims = [original]
        args = dict(
            instance_name="Local Krab",
            krab_handle=AGENT.handle,
            project_key=KEY,
            claim_id=transport.CLAIM_ID,
            kind="issue",
            session_id=transport.SESSION_ID,
            recipient_handle=HUMAN.handle,
            expected_version=3,
            body="PRIVATE",
            idempotency_key="mgb.submit:1234",
        )
        from magic_glass_box.krab import WorkClaimReviewResult

        item = replace(self.t.client.request_item, reply_binding_present=True)
        updated = replace(original, status="under_review", version=4, review_round=1)
        result = WorkClaimReviewResult("submitted", 1, item.item_id, 7, updated, item)

        def send(*a, **kw):
            (op,) = self.records("krab_operation")
            self.assertEqual(op["claim"]["version"], 3)
            self.route.claims = [updated]
            return result

        self.t.client.submit_work_claim = send
        self.assertEqual(self.control.submit_krab_work_claim(**args), result)
        self.assertEqual(self.control.submit_krab_work_claim(**args), result)
        (op,) = self.records("krab_operation")
        self.assertEqual(
            (
                op["action"],
                op["item_id_sha256"],
                op["result_claim"]["version"],
                op["result_claim"]["review_round"],
            ),
            ("submitted", content_sha256(item.item_id), 4, 1),
        )
        self.assertNotIn("PRIVATE", json.dumps(op))
        self.next_scope()
        with self.assertRaises(ConflictError):
            self.control.submit_krab_work_claim(**args)
        self.assertFalse(self.records("krab_operation"))

    def test_invalid_delivery_is_not_retried_with_another_key(self):
        args = dict(
            instance_name="Local Krab",
            krab_handle=AGENT.handle,
            project_key=KEY,
            session_id=transport.SESSION_ID,
            recipient_handle=HUMAN.handle,
            title="title",
            body="PRIVATE",
            idempotency_key="mgb.send:1234",
        )
        self.t.client.request_item = replace(self.t.client.request_item, creator=HUMAN)
        with self.assertRaises(KrabError):
            self.control.send_krab_item(**args)
        with self.assertRaises(ConflictError):
            self.control.send_krab_item(**(args | {"idempotency_key": "mgb.send:2345"}))
        self.assertEqual(len(self.t.client.create_calls), 1)
        (op,) = self.records("krab_operation")
        self.assertEqual(treatment(op), "settle")

    def test_successor_cannot_ack_a_shared_cursor_or_close_a_session(self):
        self.next_scope()
        args = dict(
            instance_name="Local Krab",
            krab_handle=AGENT.handle,
            project_key=KEY,
            idempotency_key="mgb.write:1234",
            generation=2,
        )
        self.t.client.ack_inbox = Mock()
        self.t.client.close_session = Mock()
        with self.assertRaisesRegex(ConflictError, "shared Krab"):
            self.control.ack_krab_inbox(**args, through=7)
        with self.assertRaisesRegex(ConflictError, "shared Krab"):
            self.control.close_krab_session(**args, session_id=transport.SESSION_ID)
        self.t.client.ack_inbox.assert_not_called()
        self.t.client.close_session.assert_not_called()
        self.assertFalse(self.records("krab_operation"))

    def test_coordinator_writes_cannot_cross_generations_by_default(self):
        self.next_scope()
        auth = dict(
            instance_name="Local Krab",
            krab_handle=AGENT.handle,
            project_key=KEY,
            idempotency_key="mgb.write:1234",
        )
        for name, inputs in [
            (
                "create_krab_session",
                dict(label="label", participant_handles=(HUMAN.handle,)),
            ),
            ("ack_krab_inbox", dict(through=7)),
            ("close_krab_session", dict(session_id=transport.SESSION_ID)),
            (
                "change_krab_item_status",
                dict(
                    session_id=transport.SESSION_ID,
                    item_id=transport.REQUEST_ITEM_ID,
                    status="closed.approved",
                    expected_version=1,
                    note=None,
                ),
            ),
            (
                "send_krab_item",
                dict(
                    session_id=transport.SESSION_ID,
                    recipient_handle=HUMAN.handle,
                    title="title",
                    body="text",
                ),
            ),
        ]:
            with self.subTest(name=name), self.assertRaises(ConflictError):
                getattr(self.control, name)(**auth, **inputs)

    def test_reminder_replay_cannot_replace_an_existing_receipt(self):
        interaction = self.t.open_interaction(self.t.running_run())

        def remind():
            return self.control.remind_interaction(
                interaction["id"], idempotency_key="mgb.reminder:1234"
            )

        self.assertEqual(remind(), remind())
        self.t.client.reminder = replace(self.t.client.reminder, event_seq=90)
        with self.assertRaises(ConflictError):
            remind()
        self.assertEqual(len(self.records("krab_operation")), 2)

    def test_control_room_must_not_guess_successor_from_claim_or_external_id(self):
        from magic_glass_box.control_room import ControlRoom

        self.create()
        self.next_scope()

        def link():
            snap = ControlRoom(
                self.db, client_factory=self.control.client_factory
            ).snapshot(refresh_krab=True)
            return snap["krab"]["work_claims"][0]["local_work_item"]

        self.route.claims = [claim(external_id=self.t.work_item["external_id"])]
        self.assertIsNone(link())
        self.route.claims = [claim(status="available", assignee=None, version=3)]
        self.observe()
        self.route.claims = [claim(version=4)]
        self.create()
        self.assertEqual(link()["id"], self.t.work_item["id"])
        self.route.claims = [claim(version=6)]
        self.assertIsNone(link())

    def test_successor_cannot_close_or_reply_to_archived_delivery(self):
        opened = self.t.open_interaction(self.t.running_run())
        self.next_scope()
        args = dict(
            instance_name="Local Krab",
            krab_handle=AGENT.handle,
            project_key=KEY,
            session_id=transport.SESSION_ID,
            generation=2,
            idempotency_key="mgb.write:next",
        )
        self.t.client.change_session_item_status = Mock(
            side_effect=AssertionError("dispatched")
        )
        with self.assertRaises(ConflictError):
            self.control.change_krab_item_status(
                **args,
                item_id=opened["request_item_id"],
                status="closed.approved",
                expected_version=1,
                note=None,
            )
        self.db.select_krab_schema_contract(
            "Local Krab", schema_contract=9, expected_version=1
        )
        with self.assertRaises(ConflictError):
            self.control.send_krab_item(
                **args,
                in_reply_to_item_id=opened["request_item_id"],
                recipient_handle=HUMAN.handle,
                title="title",
                body="text",
            )
        self.assertFalse(self.records("krab_operation"))

    def test_only_one_answer_and_exact_correlation_survive_restart(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        self.db.select_krab_schema_contract(
            "Local Krab", schema_contract=9, expected_version=1
        )
        self.t.client.request_item = replace(
            self.t.client.request_item, reply_binding_present=True
        )
        self.t.client.response_item = replace(
            self.t.client.response_item,
            reply_binding_present=True,
            in_reply_to_item_id=transport.REQUEST_ITEM_ID,
        )
        opened = self.t.open_interaction(self.t.running_run())
        barrier = Barrier(2)
        original = self.t.client.get_session_item

        def coordinate(*args):
            item = original(*args)
            if item.item_id == transport.RESPONSE_ITEM_ID:
                barrier.wait(timeout=10)
            return item

        self.t.client.get_session_item = coordinate

        def try_answer(_):
            try:
                self.control.accept_interaction_response(
                    opened["id"],
                    response_item_id=transport.RESPONSE_ITEM_ID,
                    expected_version=1,
                )
            except ConcurrentUpdateError:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(try_answer, range(2))), [False, True])
        self.db.initialize()
        (record,) = self.records("interaction")
        self.assertEqual(
            (
                record["reply_to_sha256"],
                record["reply_seq"],
                record["response_item_id_sha256"],
            ),
            (
                content_sha256(transport.REQUEST_ITEM_ID),
                8,
                content_sha256(transport.RESPONSE_ITEM_ID),
            ),
        )

    def test_incomplete_observations_leave_no_partial_inventory(self):
        from magic_glass_box import krab_reconciliation as scope

        self.route.events = [event(2)]
        with patch.object(scope, "MAX_PAGES", 1), self.assertRaises(KrabError):
            self.observe()
        with patch.object(scope, "MAX_CLAIMS", 0), self.assertRaises(KrabError):
            self.observe()
        self.route.claims *= 2
        with self.assertRaises(KrabError):
            self.observe()
        self.route.claims = []
        for bad in [
            ActivityPage(KEY, 0, 0, (event(0),)),
            ActivityPage("wrong", 0, 0, ()),
            ActivityPage(KEY, 2, 0, ()),
        ]:
            self.t.client.activity = Mock(return_value=bad)
            with self.assertRaises(KrabError):
                self.observe()
        with closing(self.db.connect()) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM krab_inventories").fetchone()[0], 0
            )

    def test_durable_claim_use_must_reconcile_with_the_reviewed_inventory(self):
        self.create()
        self.observe()
        (pin,) = self.records("krab_pin")
        self.assertEqual(pin["observed_version"], 2)
        self.assertEqual(treatment(pin), "archive")
        self.route.claims = [claim(version=4)]
        self.observe()
        (pin,) = self.records("krab_pin")
        self.assertEqual(pin["observed_version"], 4)
        self.assertEqual(treatment(pin), "settle")
        self.route.claims = []
        self.observe()
        (pin,) = self.records("krab_pin")
        self.assertIsNone(pin["observed_version"])
        self.assertEqual(treatment(pin), "settle")

    def test_reviewed_delivery_must_appear_on_the_exact_route(self):
        self.t.open_interaction(self.t.running_run())
        self.observe()
        (op,) = self.records("krab_operation")
        self.assertEqual(treatment(op), "settle")
        for changed in (
            {"recipient": AGENT},
            {"actor": HUMAN},
            {"item_id": transport.RESPONSE_ITEM_ID},
            {"session_id": "ses_" + "e" * 32},
            {"kind": "item.reminded"},
        ):
            self.route.events = [event(7, **changed)]
            self.observe()
            self.assertEqual(treatment(self.records("krab_operation")[0]), "settle")
        self.route.events = [event(7)]
        self.observe()
        self.assertEqual(treatment(self.records("krab_operation")[0]), "archive")

    def test_discovery_pin_and_coordinator_preserve_the_same_authenticated_assignment(
        self,
    ):
        from magic_glass_box.krab import KrabIdentity
        from magic_glass_box.service import ControlPlane
        from tests.test_discovery_execution import (
            SOURCE_REVISION,
            DiscoveryExecutionStorageTests,
        )

        f = DiscoveryExecutionStorageTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        key = "discovery-project"
        self.route.project = replace(self.route.project, project_key=key)
        actor = KrabUserRef(f.coordinator_identity["krab_user_id"], "coordinator")
        self.t.client.identity = KrabIdentity(actor.user_id, actor.handle, 1)
        self.route.claims = [claim(project_key=key, assignee=actor)]
        c = ControlPlane(
            f.database,
            credential_resolver=Mock(),
            client_factory=lambda *_: self.t.client,
        )
        args = dict(
            project_key=key,
            configuration_name="default",
            work_item_id=f.work_item["id"],
            source_revision=SOURCE_REVISION,
            expected_configuration_version=1,
            expected_context_version_id=f.project["context_version_id"],
            expected_work_item_version_id=f.work_item["work_item_version_id"],
            expected_thread_generation=1,
            expected_thread_version=1,
            krab_session_id=transport.SESSION_ID,
            krab_claim_id=transport.CLAIM_ID,
            idempotency_key="mgb.discovery:case1",
            requested_by_handle="operator",
        )
        execution = c.start_discovery_execution(**args)
        self.assertEqual(c.start_discovery_execution(**args)["id"], execution["id"])
        with closing(f.database.connect()) as db:
            (pin,) = [
                row
                for row in work_records(db, f.project["id"])
                if row["kind"] == "krab_pin"
            ]
        self.assertEqual(
            (pin["id"], pin["owner"], pin["assignee_id"]),
            (execution["id"], "discovery", actor.user_id),
        )
        self.assertEqual(treatment(pin), "archive")
        with patch.object(f, "start", return_value=execution):
            advanced, _ = f.prepare_coordinate()
        coordinator = f.create_role_run(advanced, "coordinator")
        with closing(f.database.connect()) as db:
            pins = {
                p["id"]: p
                for p in work_records(db, f.project["id"])
                if p["kind"] == "krab_pin"
            }
        self.assertEqual(set(pins), {execution["id"], coordinator["id"]})
        inherited = pins[coordinator["id"]]
        self.assertEqual(inherited["owner"], "run")
        for name in ("claim_id", "claim_version", "assignee_id", "state"):
            self.assertEqual(inherited[name], pin[name])

    def test_migrate_real_unverified_pin_without_inventing_a_receipt(self):
        from magic_glass_box.db import Database
        from tests.schema_helpers import drop_krab_recovery

        self.t.running_run(claim_id=transport.CLAIM_ID)
        with closing(self.db.connect()) as db:
            drop_krab_recovery(db)
            db.execute("PRAGMA user_version=65")
        self.assertEqual(Database(self.db.path).initialize()["schema_version"], 69)
        (pin,) = self.records("krab_pin")
        self.assertEqual(treatment(pin), "settle")
        self.assertIsNone(pin["assignee_id"])
        self.assertEqual(self.records("krab_operation"), [])

    def test_explicit_wrong_instance_and_wrong_actor_are_rejected_before_sending(self):
        self.db.select_krab_schema_contract(
            "Local Krab", schema_contract=9, expected_version=1
        )
        args = dict(
            instance_name="Local Krab",
            krab_handle=AGENT.handle,
            project_key=KEY,
            claim_id=transport.CLAIM_ID,
            kind="issue",
            session_id=transport.SESSION_ID,
            recipient_handle=HUMAN.handle,
            expected_version=2,
            body="PRIVATE",
            idempotency_key="mgb.submit:1234",
        )
        self.t.client.submit_work_claim = Mock(side_effect=AssertionError("sent"))
        for wrong in ({"version": 3}, {"kind": "pull_request"}, {"assignee": HUMAN}):
            self.route.claims = [claim(**wrong)]
            with self.assertRaises(ConflictError):
                self.control.submit_krab_work_claim(**args)
        self.route.claims = [claim()]
        other = self.db.create_krab_instance("Other Krab", "http://127.0.0.1:8766")
        self.db.select_krab_schema_contract(
            "Other Krab", schema_contract=9, expected_version=1
        )
        self.db.store_krab_identity(
            other["id"], self.t.client.identity, "file:" + str(self.t.agent_token_path)
        )
        with self.assertRaisesRegex(
            ConflictError, "instance or project generation changed"
        ):
            self.control.submit_krab_work_claim(
                **(args | {"instance_name": "Other Krab"})
            )
        self.t.client.submit_work_claim.assert_not_called()
        self.assertFalse(self.records("krab_operation"))

    def test_submit_then_review_must_form_a_complete_chain(self):
        self.check_chain(generation=1)

    def test_successor_review_requires_the_exact_submission_result(self):
        self.next_scope()
        self.route.claims = [claim(status="available", assignee=None, version=2)]
        self.observe()
        self.check_chain(generation=2)

    def approved_chain(self, generation):
        from magic_glass_box.krab import (
            KrabIdentity,
            WorkClaimRef,
            WorkClaimReviewResult,
        )

        self.db.select_krab_schema_contract(
            "Local Krab", schema_contract=9, expected_version=1
        )
        active = claim(version=3, status="active" if generation == 1 else "claimed")
        self.route.claims = [active]
        self.create()
        ref = WorkClaimRef(active.claim_id, active.kind, active.external_id)
        submitted = replace(active, status="under_review", version=4, review_round=1)
        done = replace(submitted, status="done", version=5)
        notice = replace(
            self.t.client.request_item, reply_binding_present=True, work_claim=ref
        )
        decision = replace(
            self.t.client.response_item,
            reply_binding_present=True,
            work_claim=ref,
            event_seq=8,
        )
        self.t.client.submit_work_claim = Mock(
            return_value=WorkClaimReviewResult(
                "submitted", 1, notice.item_id, 7, submitted, notice
            )
        )
        self.t.client.review_work_claim = Mock(
            return_value=WorkClaimReviewResult(
                "approved", 1, decision.item_id, 8, done, decision
            )
        )
        args = dict(
            instance_name="Local Krab",
            project_key=KEY,
            generation=generation,
            claim_id=active.claim_id,
            kind=active.kind,
            session_id=transport.SESSION_ID,
            body="PRIVATE",
        )
        self.control.submit_krab_work_claim(
            **args,
            krab_handle=AGENT.handle,
            recipient_handle=HUMAN.handle,
            expected_version=3,
            idempotency_key="mgb.submit:1234",
        )
        self.route.claims = [submitted]
        old = self.t.client.identity
        self.t.client.identity = KrabIdentity(HUMAN.user_id, HUMAN.handle, 1)
        if generation == 2:
            self.db.initialize()
            self.route.claims = [replace(submitted, version=6)]
            with self.assertRaisesRegex(ConflictError, "fresh ownership evidence"):
                self.control.review_krab_work_claim(
                    **args,
                    krab_handle=HUMAN.handle,
                    action="approved",
                    expected_version=6,
                    idempotency_key="mgb.verdict:wrong",
                )
            self.t.client.review_work_claim.assert_not_called()
            self.route.claims = [submitted]
        verdict = dict(
            **args,
            krab_handle=HUMAN.handle,
            action="approved",
            expected_version=4,
            idempotency_key="mgb.verdict:1234",
        )
        self.control.review_krab_work_claim(**verdict)
        self.t.client.identity = old
        self.route.claims = [done]
        self.route.events = [
            event(7, work_claim=ref),
            event(
                8,
                work_claim=ref,
                item_id=decision.item_id,
                actor=HUMAN,
                creator=HUMAN,
                recipient=AGENT,
            ),
        ]
        return done, verdict

    def check_chain(self, generation):
        done, _ = self.approved_chain(generation)
        self.observe()
        self.assertEqual(treatment(self.records("krab_pin")[0]), "archive")
        ops = self.records("krab_operation")
        self.assertEqual({o["action"] for o in ops}, {"submitted", "approved"})
        self.assertEqual([treatment(o) for o in ops], ["archive", "archive"])
        # The exact claim chain must still explain the pin even when both
        # transitions are older than the review's individual receipt window.
        with patch("magic_glass_box.storage.recovery_records._RECENT_KRAB_OUTCOMES", 0):
            (history,) = self.records("krab_history")
            self.assertEqual(
                history["counts"], {"submit.received": 1, "review.received": 1}
            )
            self.assertEqual(treatment(self.records("krab_pin")[0]), "archive")
        self.route.claims = [replace(done, version=7)]
        self.observe()
        changed = self.records("krab_operation")
        self.assertEqual([o["state"] for o in changed], ["uncertain", "uncertain"])
        self.assertTrue(all(treatment(o) == "settle" for o in changed))
        self.route.claims = [done]
        self.route.events = self.route.events[1:]
        self.observe()
        self.assertEqual(treatment(self.records("krab_pin")[0]), "settle")

    def test_route_writes_track_the_exact_disposable_session(self):
        from magic_glass_box.krab import InboxAck, KrabSession, SessionCloseReceipt

        session = KrabSession(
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
        self.t.client.create_session = Mock(return_value=session)
        self.t.client.close_session = Mock(
            return_value=SessionCloseReceipt(session.session_id, KEY, "closed", "now")
        )
        self.t.client.ack_inbox = Mock(return_value=InboxAck(KEY, 9, "now"))
        self.t.client.change_session_item_status = Mock(
            return_value=replace(
                self.t.client.request_item,
                status="closed.approved",
                version=2,
                event_seq=9,
            )
        )
        args = dict(
            instance_name="Local Krab", project_key=KEY, krab_handle=AGENT.handle
        )
        self.control.create_krab_session(
            **args,
            label="private",
            participant_handles=(HUMAN.handle,),
            idempotency_key="mgb.session:1234",
        )
        self.control.send_krab_item(
            **args,
            session_id=session.session_id,
            recipient_handle=HUMAN.handle,
            title="private",
            body="private",
            idempotency_key="mgb.send:1234",
        )
        self.control.change_krab_item_status(
            **args,
            session_id=session.session_id,
            item_id=transport.REQUEST_ITEM_ID,
            status="closed.approved",
            expected_version=1,
            note="private",
            idempotency_key="mgb.status:1234",
        )
        self.control.ack_krab_inbox(**args, through=9, idempotency_key="mgb.ack:1234")
        self.control.close_krab_session(
            **args, session_id=session.session_id, idempotency_key="mgb.close:1234"
        )
        self.route.events = [event(7), event(9, kind="status.changed")]
        self.observe()
        operations = self.records("krab_operation")
        self.assertEqual(
            {o["operation"] for o in operations},
            {"session_create", "send", "status", "ack", "session_close"},
        )
        self.assertEqual({treatment(op) for op in operations}, {"archive"})
        self.assertNotIn("private", json.dumps(operations))
        self.assertNotIn(transport.SESSION_ID, json.dumps(operations))

    def test_status_delivery_keeps_link_to_original_claim(self):
        from magic_glass_box.krab import WorkClaimRef

        ref = WorkClaimRef(transport.CLAIM_ID, "issue", "private-ref")
        self.t.client.change_session_item_status = Mock(
            return_value=replace(
                self.t.client.request_item,
                status="closed.approved",
                version=2,
                event_seq=9,
                work_claim=ref,
            )
        )
        self.control.change_krab_item_status(
            instance_name="Local Krab",
            project_key=KEY,
            krab_handle=AGENT.handle,
            session_id=transport.SESSION_ID,
            item_id=transport.REQUEST_ITEM_ID,
            status="closed.approved",
            expected_version=1,
            note="private",
            idempotency_key="mgb.status:1234",
        )
        self.route.events = [event(9, kind="status.changed", work_claim=ref)]
        self.observe()
        self.assertEqual(treatment(self.records("krab_operation")[0]), "archive")
        self.route.events = [event(9, kind="status.changed")]
        self.observe()
        self.assertEqual(treatment(self.records("krab_operation")[0]), "settle")

    def test_reject_invalid_route_metadata_before_reservation(self):
        self.db.select_krab_schema_contract(
            "Local Krab", schema_contract=9, expected_version=1
        )
        args = dict(
            instance_name="Local Krab",
            project_key=KEY,
            krab_handle=AGENT.handle,
            session_id=transport.SESSION_ID,
            recipient_handle=HUMAN.handle,
            title="a",
            body="b",
            idempotency_key="mgb.send:1234",
        )
        for field in (
            "session_id",
            "recipient_handle",
            "in_reply_to_item_id",
            "completion_policy",
        ):
            with (
                self.subTest(field=field),
                self.assertRaises((KrabError, ValueError, ConflictError)),
            ):
                self.control.send_krab_item(**(args | {field: "private body!"}))
        self.assertFalse(self.t.client.create_calls)
        self.assertFalse(self.records("krab_operation"))

    def test_unconfirmed_message_only_blocks_its_route(self):
        args = dict(
            instance_name="Local Krab",
            project_key=KEY,
            krab_handle=AGENT.handle,
            session_id=transport.SESSION_ID,
            recipient_handle=HUMAN.handle,
            title="a",
            body="b",
        )
        other = "ses_" + "7" * 32
        self.t.client.create_session_item = Mock(
            side_effect=[
                KrabError("timeout"),
                replace(self.t.client.request_item, session_id=other),
            ]
        )
        with self.assertRaisesRegex(KrabError, "timeout"):
            self.control.send_krab_item(**args, idempotency_key="mgb.send:1234")
        with self.assertRaisesRegex(ConflictError, "unsettled"):
            self.control.send_krab_item(**args, idempotency_key="mgb.send:1235")
        self.control.send_krab_item(
            **(args | {"session_id": other}), idempotency_key="mgb.send:1236"
        )
        self.assertEqual(self.t.client.create_session_item.call_count, 2)
        self.assertEqual(
            {treatment(op) for op in self.records("krab_operation")},
            {"settle", "archive"},
        )

    def test_invalid_status_version_action_and_cursor_never_enter_the_ledger(self):
        args = dict(
            instance_name="Local Krab",
            project_key=KEY,
            krab_handle=AGENT.handle,
            idempotency_key="mgb.write:1234",
        )
        self.db.select_krab_schema_contract(
            "Local Krab", schema_contract=9, expected_version=1
        )
        with self.assertRaisesRegex(ValueError, "Krab itm identifier"):
            self.control.change_krab_item_status(
                **args,
                session_id=transport.SESSION_ID,
                item_id=transport.SESSION_ID,
                status="closed.handled",
                expected_version=1,
                note=None,
            )
        with self.assertRaisesRegex(KrabError, "recipient"):
            self.control.submit_krab_work_claim(
                **args,
                session_id=transport.SESSION_ID,
                claim_id=transport.CLAIM_ID,
                kind="issue",
                recipient_handle="invalid handle",
                expected_version=2,
                body="private",
            )
        for through in (-1, False):
            with self.assertRaises(KrabError):
                self.control.ack_krab_inbox(**args, through=through)
        for version, status in [
            (0, "closed.handled"),
            (True, "closed.handled"),
            (1, "quarantine"),
        ]:
            with self.assertRaises(KrabError):
                self.control.change_krab_item_status(
                    **args,
                    session_id=transport.SESSION_ID,
                    item_id=transport.REQUEST_ITEM_ID,
                    expected_version=version,
                    status=status,
                    note=None,
                )
        with self.assertRaises(KrabError):
            self.control.review_krab_work_claim(
                **args,
                session_id=transport.SESSION_ID,
                kind="issue",
                claim_id=transport.CLAIM_ID,
                expected_version=2,
                action="other",
                body="private",
            )
        self.assertFalse(self.records("krab_operation"))
        from magic_glass_box.krab import InboxAck

        self.t.client.ack_inbox = Mock(return_value=InboxAck(KEY, 0, "now"))
        ack = self.control.ack_krab_inbox(**args, through=0)
        self.assertEqual(ack.acked_through, 0)
        self.assertEqual(self.records("krab_operation")[0]["through"], 0)

    def test_real_client_rejects_invalid_payloads_before_recording_uncertainty(self):
        from magic_glass_box.krab import KrabClient

        connect = Mock(side_effect=AssertionError("unexpected write"))
        client = KrabClient(
            "http://127.0.0.1:8765", "fixture", connection_factory=connect
        )
        client.whoami = self.t.client.whoami
        client.projects = self.t.client.projects
        self.control.client_factory = lambda *_: client
        args = dict(
            instance_name="Local Krab",
            project_key=KEY,
            krab_handle=AGENT.handle,
            idempotency_key="mgb.write:1234",
        )
        with self.assertRaisesRegex(KrabError, "requires a note"):
            self.control.change_krab_item_status(
                **args,
                session_id=transport.SESSION_ID,
                item_id=transport.REQUEST_ITEM_ID,
                status="open.needs_changes",
                expected_version=1,
                note=None,
            )
        with self.assertRaisesRegex(KrabError, "session participants"):
            self.control.create_krab_session(
                **args, label="label", participant_handles=()
            )
        for body, reason in [("", "session-item body"), ("\x01" * 16384, "size limit")]:
            with self.assertRaisesRegex(KrabError, reason):
                self.control.send_krab_item(
                    **args,
                    session_id=transport.SESSION_ID,
                    recipient_handle=HUMAN.handle,
                    title="test",
                    body=body,
                )
        connect.assert_not_called()
        self.assertFalse(self.records("krab_operation"))

        def interruption(*args):
            (intent,) = self.records("krab_operation")
            self.assertEqual(treatment(intent), "settle")
            raise KrabError("no response")

        connect.side_effect = interruption
        run = self.t.running_run()
        with self.assertRaisesRegex(KrabError, "no response"):
            self.t.open_interaction(run, args["idempotency_key"])
        with self.assertRaisesRegex(ConflictError, "unsettled"):
            self.t.open_interaction(run)
        connect.assert_called_once()

    def test_prepared_write_is_single_use_and_does_not_change_shared_client(self):
        from magic_glass_box.krab import KrabClient
        from magic_glass_box.krab_reconciliation import PreparedWrite

        connect = Mock(side_effect=KrabError("offline"))
        client = KrabClient(
            "http://127.0.0.1:8765", "fixture", connection_factory=connect
        )
        reserve = Mock(return_value="reserved")
        write = PreparedWrite(client, reserve)
        with self.assertRaisesRegex(ConflictError, "no reservation"):
            _ = write.operation_id
        reserve.assert_not_called()

        def ack(transport):
            transport.ack_inbox(KEY, through=1, idempotency_key="mgb.ack:1234")

        with self.assertRaisesRegex(KrabError, "offline"):
            ack(write.client)
        self.assertEqual(write.operation_id, "reserved")
        with self.assertRaisesRegex(ConflictError, "already reserved"):
            ack(write.client)
        connect.assert_called_once()
        with self.assertRaisesRegex(KrabError, "offline"):
            ack(client)
        self.assertEqual(connect.call_count, 2)
        reserve.assert_called_once()

    def test_bad_metadata_does_not_create_an_unsettled_write(self):
        for key in ("short", "k" * 129):
            with self.assertRaises((KrabError, ValueError)):
                self.t.open_interaction(self.t.running_run(), key)
        self.assertEqual(self.t.client.create_calls, [])
        self.assertFalse(self.records("krab_operation"))

    def test_krab_failure_before_send_does_not_leave_a_false_intent(self):
        self.t.client.projects = Mock(side_effect=KrabError("offline"))
        with self.assertRaisesRegex(KrabError, "offline"):
            self.t.open_interaction(self.t.running_run())
        self.assertFalse(self.records("krab_operation"))

    def test_legacy_hold_is_visible_and_cannot_become_a_decision(self):
        _, second, late = self.questions(private=False)
        for _ in range(2):
            with self.assertRaisesRegex(ConflictError, "reconciliation"):
                self.control.accept_interaction_response(
                    second["id"], response_item_id=late.item_id, expected_version=1
                )
        (hold,) = self.records("krab_reply_hold")
        self.assertEqual(treatment(hold), "hold")
        self.assertEqual(hold["interaction_id"], second["id"])
        self.assertNotIn(late.item_id, json.dumps(hold))


class InventoryRecoveryFixture(RecoveryFixture):
    def setUp(self):
        super().setUp()
        self.admit()
        self.advance()
        self.lose_commit()
        self.grant()
        self.args = dict(
            source=self.source,
            observation=self.current["sequence"],
            generation=1,
            recorded_by="operator",
            work_page="first",
        )
        self.client = transport.FakeInteractionClient()
        self.route = Route(self.client, "sample", self.project["krab_project_id"])
        self.db.store_krab_identity(
            self.instance["id"], self.client.identity, "file:/private/fixture"
        )
        self.service.client_factory = lambda url, token: self.client
        self.service.credential_resolver = Mock()

    def capture(self):
        return self.service.observe_recovery_krab(
            "sample", recorded_by="operator", generation=1, krab_handle=AGENT.handle
        )

    def freeze(self, preview):
        return self.service.freeze_project_recovery(
            "sample",
            **self.args,
            reason="Mirror rebuilt",
            restoration_attempts="Archive did not contain the old commit",
            reconciliation_sha256=preview["review"]["reconciliation_sha256"],
        )


class InventoryRecoveryTests(InventoryRecoveryFixture):
    def test_empty_is_a_positive_reviewed_result_and_a_new_claim_invalidates_it(self):
        offline = self.preview(work_page="first")
        self.assertIsNone(offline["krab_inventory"])
        snapshot = self.capture()
        preview = self.preview(work_page="first")
        self.assertEqual(preview["krab_inventory"], snapshot)
        self.assertNotEqual(
            preview["review"]["reconciliation_sha256"],
            offline["review"]["reconciliation_sha256"],
        )
        self.route.claims = [claim(kind="pull_request", project_key="sample")]
        with self.assertRaises(ConcurrentUpdateError):
            self.freeze(preview)
        self.assertFalse(
            self.db.recovery_status("sample", generation=1, recorded_by="operator")[
                "frozen"
            ]
        )
        fresh = self.capture()
        frozen = self.freeze(self.preview(work_page="first"))
        self.assertEqual(frozen["preview"]["krab_inventory"], fresh)
        plan = self.service.plan_project_recovery(
            "sample", expected_version=1, **self.args
        )
        self.assertEqual(plan["krab_inventory"], fresh)
        self.route.claims = [replace(self.route.claims[0], version=4)]
        with self.assertRaises(ConcurrentUpdateError):
            self.service.confirm_project_recovery(
                "sample",
                expected_version=1,
                plan_sha256=plan["plan_sha256"],
                justification="changed",
                **self.args,
            )

    def test_freeze_permits_inflight_receipt_and_blocks_new_writes(self):
        from magic_glass_box.krab import InboxAck

        def operation():
            with closing(self.db.connect()) as db:
                (record,) = [
                    r
                    for r in work_records(db, self.project["id"])
                    if r["kind"] == "krab_operation"
                ]
            return record

        def freeze_during_write(*args, **kwargs):
            self.assertEqual(treatment(operation()), "settle")
            self.freeze(self.preview(work_page="first"))
            return InboxAck("sample", 7, "now")

        self.client.ack_inbox = Mock(side_effect=freeze_during_write)
        args = dict(
            instance_name=self.instance["name"],
            project_key="sample",
            krab_handle=AGENT.handle,
        )
        self.service.ack_krab_inbox(**args, through=7, idempotency_key="mgb.ack:first")
        received = operation()
        self.assertTrue(received["id"].startswith("kro_"))
        self.assertEqual(treatment(received), "archive")
        with self.assertRaisesRegex(ConcurrentUpdateError, "frozen"):
            self.service.ack_krab_inbox(
                **args, through=8, idempotency_key="mgb.ack:second"
            )
        self.client.ack_inbox.assert_called_once()
        self.assertEqual(operation(), received)

    def test_older_freeze_can_receive_inventory_only_through_new_review(self):
        self.freeze(self.preview(work_page="first"))
        previous = self.service.plan_project_recovery(
            "sample", expected_version=1, **self.args
        )
        self.assertIsNone(previous["krab_inventory"])
        observed = self.capture()
        self.assertEqual(observed["freeze_version"], 1)
        with self.assertRaises(ConcurrentUpdateError):
            self.service.confirm_project_recovery(
                "sample",
                expected_version=1,
                plan_sha256=previous["plan_sha256"],
                justification="stale",
                **self.args,
            )
        plan = self.service.plan_project_recovery(
            "sample", expected_version=1, **self.args
        )
        self.assertEqual(plan["krab_inventory"], observed)
        self.service.confirm_project_recovery(
            "sample",
            expected_version=1,
            plan_sha256=plan["plan_sha256"],
            justification="verified",
            **self.args,
        )

    def test_cli_records_an_observation_and_passes_the_explicit_write_generation(self):
        from magic_glass_box.cli import _dispatch, build_parser

        parser = build_parser()
        result = _dispatch(
            parser.parse_args(
                [
                    "project",
                    "recovery-krab",
                    "sample",
                    "--generation",
                    "1",
                    "--krab-handle",
                    AGENT.handle,
                    "--recorded-by",
                    "operator",
                ]
            ),
            self.service,
        )
        self.assertEqual(self.preview(work_page="first")["krab_inventory"], result)
        args = parser.parse_args(
            [
                "krab",
                "inbox-ack",
                self.instance["name"],
                "sample",
                "--through",
                "4",
                "--as-user",
                AGENT.handle,
                "--generation",
                "2",
                "--idempotency-key",
                "mgb.ack:4234",
            ]
        )
        with self.assertRaisesRegex(ConflictError, "generation"):
            _dispatch(args, self.service)

    def test_inventory_revocation_during_read_cannot_commit(self):
        def revoke(*args, **kwargs):
            self.grant(enabled=False, version=1)
            return ActivityPage("sample", 0, 0, ())

        self.client.activity = revoke
        with self.assertRaises(ConflictError):
            self.capture()
        with closing(self.db.connect()) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM krab_inventories").fetchone()[0], 0
            )
        with self.assertRaises(ConflictError):
            self.capture()
