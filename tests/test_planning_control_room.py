from __future__ import annotations

import http.client
import json
import socket
import threading
from html.parser import HTMLParser
from unittest.mock import patch
from urllib.parse import urlencode

from magic_glass_box.control_room import ControlRoom
from magic_glass_box.control_room_web import (
    ControlRoomHTTPServer,
    _planning_sections,
    _render_control_room,
    build_control_room_server,
)
from magic_glass_box.db import Database
from magic_glass_box.service import ControlPlane
from tests.planning_execution_helpers import (
    PlanningExecutionFixture,
    UnusedCoordinator,
    plan_value,
)


class PlanningSnapshotTests(PlanningExecutionFixture):
    def snapshot(self, limit=0):
        return ControlRoom(Database(self.database_path)).snapshot(history_limit=limit)

    def test_action_and_redacted_next_step_survive_reopening(self):
        selected = self.select()
        self.database.enqueue_supervisor_actions()
        snapshot = self.snapshot()
        action = next(
            a for a in snapshot["supervisor_actions"] if a["kind"] == "planning.advance"
        )
        self.assertEqual(action["planning_selection_id"], selected["id"])
        self.assertEqual(action["subject_version"], selected["version"])
        page, _ = _render_control_room(
            snapshot, root="/", csrf_token="C" * 43, receipt=None
        )
        actions = (
            page.decode().split("<h2>Supervisor actions</h2>")[1].split("</section>")[0]
        )
        self.assertIn(f"<td>{selected['id']}</td><td>planning.advance</td>", actions)
        self.assertEqual(
            snapshot["summary"]["planning_selections"], {"total": 1, "selected": 1}
        )
        _, run, attempt = self.start_planner_attempt(selected)
        gateway = self.gateway(run)
        self.submit_readiness(gateway, key="ready-snapshot")
        self.submit_plan(gateway, key="plan-snapshot", revision=1)
        row = self.snapshot()["planning_selections"][0]
        self.assertEqual(
            row["responsibility"]["next_action"], "await_plan_authoring_run"
        )
        self.assertEqual(row["planner_run_id"], run)
        self.assertEqual(row["planner_run_state"], "running")
        self.assertFalse(self.snapshot()["attention"])
        self.finish_attempt(attempt, workspace_name="snapshot")
        snapshot = self.snapshot()
        record = self.current(selected)
        row = snapshot["planning_selections"][0]
        self.assertEqual(row["responsibility"], record["responsibility"])
        self.assertEqual(row["plan_sha256"], record["current_plan"]["content_sha256"])
        self.assertEqual(row["planner_run_state"], "succeeded")
        self.assertEqual(row["readiness_id"], record["readiness"]["id"])
        notice = next(
            x for x in snapshot["attention"] if x["subject_id"] == selected["id"]
        )
        self.assertEqual(notice["kind"], "planning.disposition_current_plan")
        self.assertEqual(notice["severity"], "action")
        self.assertEqual(notice["version"], record["version"])
        self.assertGreaterEqual(notice["age_seconds"], 0)
        for value in [
            plan_value()["scope"][0],
            record["readiness"]["assessment"]["rationale"],
            selected["idempotency_key"],
        ]:
            self.assertNotIn(value, json.dumps(snapshot))
        approved = self.approve(record)
        self.assertTrue(self.snapshot()["planning_selections"][0]["approval_effective"])
        self.change_project_context()
        stale = self.snapshot()
        self.assertFalse(stale["planning_selections"][0]["approval_effective"])
        self.assertEqual(
            stale["attention"][0]["kind"],
            "planning.create_materially_revised_selection",
        )
        replacement = self.select(
            expected_context_version_id=self.database.get_project("planning-execution")[
                "context_version_id"
            ],
            idempotency_key="replacement-selection",
        )
        self.assertEqual(
            [r["id"] for r in self.snapshot()["planning_selections"]],
            [replacement["id"]],
        )
        history = self.snapshot(1)
        self.assertEqual(
            [r["id"] for r in history["planning_selections"]],
            [replacement["id"], approved["id"]],
        )
        self.assertEqual(history["summary"]["planning_selections"]["total"], 2)
        self.assertFalse(history["attention"])

    def test_completed_thread_is_only_visible_as_read_only_history(self):
        selection = self.select()
        self.complete_work_thread(selection)
        hidden = self.snapshot()
        self.assertEqual(hidden["planning_selections"], [])
        self.assertFalse(hidden["attention"])
        visible = self.snapshot(limit=1)
        (row,) = visible["planning_selections"]
        self.assertEqual(row["id"], selection["id"])
        self.assertTrue(row["historical"])
        self.assertFalse(visible["attention"])
        self.assertNotIn("<form", "".join(_planning_sections(visible, "/", "test")))

    def test_newest_history_wins_and_superseded_failure_stops_calling_for_action(self):
        first = self.select()
        with patch.object(self.database, "now", return_value=self.clock(10)):
            self.database.fail_work_planning_selection(
                first["id"],
                expected_selection_version=first["version"],
                reason="Unavailable",
            )
        (notice,) = self.snapshot()["attention"]
        self.assertEqual(notice["subject_id"], first["id"])
        self.assertEqual(notice["kind"], "planning.inspect_failure")
        self.assertEqual(notice["severity"], "action")
        with patch.object(self.database, "now", return_value=self.clock(20)):
            second = self.select(
                source_revision="b" * 40, idempotency_key="second-selection"
            )
        with patch.object(self.database, "now", return_value=self.clock(30)):
            third = self.select(
                source_revision="c" * 40, idempotency_key="third-selection"
            )
        for limit in (0, 1, 2):
            with self.subTest(limit=limit):
                room = self.snapshot(limit)
                self.assertEqual(
                    [(s["id"], s["historical"]) for s in room["planning_selections"]],
                    [(third["id"], False), (second["id"], True), (first["id"], True)][
                        : limit + 1
                    ],
                )
                self.assertEqual(room["attention"], [])

    def test_selection_form_filters_eligibility_and_escapes_the_imported_title(
        self,
    ):
        snapshot = self.snapshot()
        (item,) = snapshot["work_items"]
        (project,) = snapshot["projects"]
        item["untrusted_title"] = 'One <em>"item"</em> & more'
        html = "".join(_planning_sections(snapshot, "/", "test"))
        self.assertIn('action="/actions/planning-select"', html)
        self.assertIn(
            "<bdi>One &lt;em&gt;&quot;item&quot;&lt;/em&gt; &amp; more</bdi>", html
        )
        self.assertNotIn(item["untrusted_title"], html)
        for key, value in (
            ("work_items", item | {"state": "completed"}),
            ("projects", project | {"active": False}),
            ("projects", project | {"context_version_id": None}),
            ("projects", project | {"project_key": "unrelated"}),
        ):
            with self.subTest(key=key, value=value):
                self.assertEqual(
                    _planning_sections(snapshot | {key: [value]}, "/", "test"), ()
                )

    def test_history_never_renders_owner_forms_even_with_an_actionable_next_step(self):
        # Test the renderer guard in isolation. Open rulings stay current in storage.
        self.select()
        (row,) = self.snapshot()["planning_selections"]
        for step, action in (
            ("disposition_current_plan", "planning-disposition"),
            ("resolve_ruling", "planning-ruling"),
        ):
            with self.subTest(step=step):
                row["responsibility"]["next_action"] = step
                data = {"planning_selections": [row]}
                live = "".join(_planning_sections(data, "/", "test"))
                self.assertIn(f'action="/actions/{action}"', live)
                history = {"planning_selections": [row | {"historical": True}]}
                html = "".join(_planning_sections(history, "/", "test"))
                self.assertIn("<td>history</td>", html)
                self.assertNotIn("<form", html)

    def test_default_list_bounds_never_truncate_current_threads_in_the_room(self):
        ids = [self.select()["id"]]
        ids.extend(self.select_other_work_item(f"extra-{i}")["id"] for i in range(100))
        control = ControlPlane(self.database)
        for state in (None, "selected"):
            with self.subTest(state=state):
                rows = control.list_work_planning_selections(
                    "planning-execution", state=state
                )
                self.assertEqual([row["id"] for row in rows], ids[:0:-1])
        room = self.snapshot(limit=0)
        self.assertCountEqual([s["id"] for s in room["planning_selections"]], ids)
        self.assertEqual(room["summary"]["planning_selections"]["total"], 101)

    def test_new_selection_cannot_hide_an_earlier_unresolved_ruling(self):
        _, _, earlier = self.drive_to_first_ruling()
        later = self.select(source_revision="b" * 40, idempotency_key="new-source")
        room = self.snapshot(limit=0)
        by_id = {row["id"]: row for row in room["planning_selections"]}
        self.assertEqual(set(by_id), {earlier["id"], later["id"]})
        old = by_id[earlier["id"]]
        self.assertFalse(old["historical"])
        self.assertEqual(old["open_ruling_id"], earlier["rulings"][0]["id"])
        self.assertIn("superseded_selection", old["stale_reasons"])
        self.assertFalse(old["can_extend"])
        self.assertEqual(
            [(row["kind"], row["subject_id"]) for row in room["attention"]],
            [("planning.resolve_ruling", earlier["id"])],
        )
        self.resolve_ruling(earlier, decision="replan")
        room = self.snapshot(limit=0)
        self.assertEqual([s["id"] for s in room["planning_selections"]], [later["id"]])
        self.assertFalse(room["attention"])

    def test_refinement_returns_to_selector_without_disclosing_private_text(self):
        selected = self.select()
        _, run, attempt = self.start_planner_attempt(selected)
        self.submit_needs_refinement(self.gateway(run), key="needs-refinement")
        self.finish_attempt(attempt, workspace_name="needs-input")
        room = self.snapshot()
        self.assertEqual(room["attention"][0]["kind"], "planning.refine_work_item")
        row = room["planning_selections"][0]
        self.assertEqual(row["responsibility"]["subject"], "operator")
        self.assertEqual(row["readiness_verdict"], "needs_refinement")
        self.assertNotIn("Define the observable failure behavior.", json.dumps(room))


class HiddenInputs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms = {}
        self.current = None

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "form":
            self.current = fields["action"].split("/")[-1]
            self.forms[self.current] = {}
        elif tag == "input" and self.current and fields.get("type") == "hidden":
            self.forms[self.current][fields["name"]] = fields["value"]

    def handle_endtag(self, tag):
        if tag == "form":
            self.current = None


class PlanningBrowserTests(PlanningExecutionFixture):
    def setUp(self):
        super().setUp()

        def server():
            return build_control_room_server(
                ControlPlane(self.database),
                UnusedCoordinator(),
                port=0,
                history_limit=0,
            )

        self.in_process = False
        try:
            self.server = server()
        except PermissionError:
            # Restricted review hosts deny loopback listeners. Exercise the same
            # HTTP parser, handler and database over connected local sockets.
            with (
                patch.object(ControlRoomHTTPServer, "server_bind"),
                patch.object(ControlRoomHTTPServer, "server_activate"),
            ):
                self.server = server()
            self.in_process = True
            self.addCleanup(self.server.server_close)
            return
        thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, action="", **fields):
        con = http.client.HTTPConnection(self.server.authority, timeout=10)
        self.addCleanup(con.close)
        if self.in_process:
            con.sock, peer = socket.socketpair()
            con.sock.settimeout(10)
            self.server.process_request(peer, ("127.0.0.1", 0))
        path = self.server.root_path
        if action:
            con.request(
                "POST",
                path + "actions/" + action,
                urlencode(fields),
                {
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": self.server.origin,
                },
            )
        else:
            con.request("GET", path)
        response = con.getresponse()
        body = response.read().decode()
        con.close()
        return response.status, body

    def forms(self):
        status, body = self.request()
        self.assertEqual(status, 200, body)
        parser = HiddenInputs()
        parser.feed(body)
        self.assertNotIn(plan_value()["scope"][0], body)
        self.assertNotIn("private owner text", body)
        return parser.forms

    def test_selection_form_pins_inputs_and_rejects_extra_fields_and_forged_actor(self):
        fields = self.forms()["planning-select"]
        self.assertEqual(
            fields["expected_context_version"], self.project["context_version_id"]
        )
        self.assertEqual(
            fields["expected_work_item_version"], self.work_item["work_item_version_id"]
        )
        fields.update(
            configuration="default",
            expected_configuration_version="1",
            planner="Planner",
            source_revision=self.SOURCE_REVISION,
            requested_by="operator",
        )
        for change, status in [
            ({"extra": "1"}, 400),
            ({"csrf_token": "bad"}, 403),
            ({"expected_thread_version": "0"}, 400),
            ({"expected_thread_generation": "2"}, 409),
            ({"requested_by": "other"}, 409),
        ]:
            self.assertEqual(
                self.request("planning-select", **(fields | change))[0], status
            )
        self.assertEqual(
            self.database.list_work_planning_selections("planning-execution"), []
        )
        for _ in range(2):
            self.assertEqual(self.request("planning-select", **fields)[0], 303)
        rows = self.database.list_work_planning_selections("planning-execution")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source_revision"], self.SOURCE_REVISION)
        self.assertEqual(rows[0]["runs"], [])

    def test_plan_decision_needs_reviewed_digest_version_and_separate_actor(self):
        _, selection = self.drive_to_planned()
        fields = self.forms()["planning-disposition"]
        self.assertNotIn("plan_sha256", fields)
        self.assertEqual(fields["plan_id"], selection["current_plan"]["id"])
        fields.update(
            requested_by="operator",
            plan_sha256=selection["current_plan"]["content_sha256"],
            decision="changes_requested",
            summary="private owner text",
            details="First fix\r\nSecond fix",
        )
        for change, status in [
            ({"plan_sha256": "a" * 64}, 409),
            ({"expected_version": "1"}, 409),
            ({"requested_by": "other"}, 409),
            ({"decision": "waive"}, 400),
            ({"details": ""}, 400),
        ]:
            self.assertEqual(
                self.request("planning-disposition", **(fields | change))[0], status
            )
        self.assertEqual(self.current(selection), selection)
        self.assertEqual(self.request("planning-disposition", **fields)[0], 303)
        self.assertEqual(self.request("planning-disposition", **fields)[0], 409)
        self.assertNotIn("planning-disposition", self.forms())
        feedback = self.current(selection)["current_disposition"]["disposition"]
        self.assertEqual(feedback["details"], ["First fix", "Second fix"])
        self.assertEqual(feedback["summary"], "private owner text")

    def test_stale_form_cannot_approve_after_project_context_changes(self):
        _, selection = self.drive_to_planned()
        fields = self.forms()["planning-disposition"]
        self.change_project_context()
        fields.update(
            requested_by="operator",
            plan_sha256=selection["current_plan"]["content_sha256"],
            decision="approved",
            summary="Reviewed.",
            details="",
        )
        self.assertEqual(self.request("planning-disposition", **fields)[0], 409)
        self.assertNotIn("planning-disposition", self.forms())
        self.assertIsNone(self.current(selection)["current_disposition"])

    def test_ruling_is_an_explicit_owner_decision_and_can_end_planning(self):
        _, _, selection = self.drive_to_first_ruling()
        forms = self.forms()
        self.assertNotIn("planning-disposition", forms)
        fields = forms["planning-ruling"]
        fields.update(
            requested_by="operator", decision="cancel", reason="private owner text"
        )
        self.assertEqual(
            self.request("planning-ruling", **(fields | {"requested_by": "other"}))[0],
            409,
        )
        self.assertEqual(self.request("planning-ruling", **fields)[0], 303)
        self.assertNotIn("planning-ruling", self.forms())
        self.assertEqual(self.current(selection)["state"], "cancelled")
        self.assertEqual(
            self.current(selection)["rulings"][-1]["reason"], "private owner text"
        )
        self.assertEqual(
            ControlRoom(self.database).snapshot(history_limit=0)["planning_selections"],
            [],
        )

    def test_approval_targets_the_displayed_selection_and_never_starts_work(self):
        _, selection = self.drive_to_planned()
        fields = self.forms()["planning-disposition"]
        self.assertEqual(fields["selection_id"], selection["id"])
        self.assertEqual(fields["expected_version"], str(selection["version"]))
        fields.update(
            requested_by="operator",
            plan_sha256=selection["current_plan"]["content_sha256"],
            decision="approved",
            summary="private owner text",
            details="",
        )
        for correction, expected in [
            ({"decision": ""}, 400),
            ({"plan_id": "wpl_" + "2" * 32}, 409),
            ({"plan_sha256": ""}, 400),
            ({"requested_by": ""}, 400),
            ({"summary": ""}, 400),
        ]:
            self.assertEqual(
                self.request("planning-disposition", **(fields | correction))[0],
                expected,
            )
        self.assertEqual(self.current(selection), selection)
        self.assertEqual(self.request("planning-disposition", **fields)[0], 303)
        self.assertEqual(self.request("planning-disposition", **fields)[0], 409)
        self.assertNotIn("planning-disposition", self.forms())
        approved = self.current(selection)
        self.assertTrue(approved["approval_effective"])
        self.assertEqual(approved["current_disposition"]["recorded_by"], "operator")
        self.assertEqual(approved["current_disposition"]["decision"], "approved")
        self.assertEqual(self.database.list_workflow_executions(), [])
        self.assertEqual(list(self.database.iter_active_runs()), [])

    def test_open_ruling_remains_visible_but_cannot_extend_stale_pins(self):
        _, _, selection = self.drive_to_first_ruling()
        self.assertIn('value="continue"', self.request()[1])
        self.change_project_context()
        self.assertNotIn('value="continue"', self.request()[1])
        fields = self.forms()["planning-ruling"]
        fields.update(requested_by="operator", reason="Context changed.")
        self.assertEqual(
            self.request("planning-ruling", **fields, decision="continue")[0], 409
        )
        self.assertEqual(
            self.request("planning-ruling", **fields, decision="replan")[0], 303
        )
        self.assertEqual(self.current(selection)["state"], "replan_required")

    def test_selection_form_labels_untrusted_titles_and_displays_the_pins(self):
        body = self.request()[1]
        section = body.split("Select for planning", 1)[1].split("</section>", 1)[0]
        self.assertIn("Untrusted title", section)
        self.assertIn("Item v1", section)
        self.assertIn("Context v1", section)
        self.assertIn("Thread 1, v1", section)
