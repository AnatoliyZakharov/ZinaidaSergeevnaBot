"""Stage 2c: integration-layer guarantees on top of the PR #77 core.

All providers are synthetic: fixtures, mocks or a loopback aiohttp server.
No test performs real network I/O or touches the Telegram bot database.
"""
import ast
import asyncio
import logging
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from aiohttp import ClientTimeout, web
from aiohttp.test_utils import TestServer

import demo_core
from demo_core import Rejected, Workspace, ensure_id_floor
import demo_workflows as flow
import neuroday_google_tasks
from my_tasks import ST_CANCELLED, ST_DONE, ST_IN_WORK
import neuroday_mymeet_projection
import neuroday_speechkit
import neuroday_task_ingest as ingest
import neuroday_telemost
from neuroday_google_calendar import OwnedCalendar, _video_url, normalize
from neuroday_imports import explicit_google_event_id
from test_neuroday_google_calendar import CalendarFixture, event

ROOT = Path(__file__).resolve().parent
WEB_MODULES = (
    "neuroday_imports", "neuroday_google_calendar", "neuroday_calendar_read_transport",
    "neuroday_calendar_projection", "neuroday_google_tasks", "neuroday_tasks_sync",
    "neuroday_mymeet_projection", "neuroday_mymeet_read", "neuroday_telemost",
    "neuroday_speechkit", "neuroday_task_ingest", "neuroday_integrations",
)
SECRET = "SYNTHETIC" + "-LEAK-CANARY-" + "x" * 16


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record.getMessage())


def _capture_logs(test):
    handler = _Capture()
    root = logging.getLogger()
    previous = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)

    def restore():
        root.removeHandler(handler)
        root.setLevel(previous)
    test.addCleanup(restore)
    return handler


def _exception_text(exc):
    """Everything an exception would expose to a log or an HTTP layer."""
    parts, seen = [], set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        parts += [str(exc), repr(exc), repr(getattr(exc, "args", ()))]
        # Mirror traceback printing: "raise ... from None" suppresses the implicit context.
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return "\n".join(parts)


class _WorkspaceCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Workspace(Path(directory.name) / "workspace.sqlite")
        self.workspace.initialize(allow_fixtures=True)
        flow.prepare(self.workspace)

    def max_task_id(self):
        with self.workspace.connect() as db:
            return db.execute("SELECT MAX(id) FROM tasks").fetchone()[0]

    def delete_top_task(self):
        with self.workspace.connect(write=True) as db:
            top = db.execute("SELECT MAX(id) FROM tasks").fetchone()[0]
            db.execute("DELETE FROM demo_task_details WHERE task=?", (top,))
            db.execute("DELETE FROM tasks WHERE id=?", (top,))
        return top


class ImportedTasksNeverReuseDeletedIdsTest(_WorkspaceCase):
    """Every integration that creates tasks goes through demo_core.next_id."""

    def setUp(self):
        super().setUp()
        neuroday_google_tasks.prepare(self.workspace)
        neuroday_mymeet_projection.prepare(self.workspace)
        ingest.prepare(self.workspace)

    def google_task(self, provider_id):
        return {"_listId": "test-list", "id": provider_id, "title": "Из источника",
                "status": "needsAction", "updated": "2026-12-01T10:00:00Z"}

    def import_google(self, provider_id, account=1):
        return neuroday_google_tasks.project(self.workspace, account, f"subject-{account}",
                                             [self.google_task(provider_id)])

    def import_mymeet(self, meeting_id, account=1):
        meeting = {"id": meeting_id, "calendarEventId": f"event-{meeting_id}", "name": "Совещание",
                   "startTime": "2026-12-04T10:00:00Z"}
        own = {"id": f"event-{meeting_id}", "organizer": {"self": True}}
        fetch = Mock(return_value={"followup_v2": {"templates": [{"entities": [{"name": "tasks", "html_text": [
            {"id": f"task-{meeting_id}", "task": "Подготовить отчёт", "due_date": "2026-12-08",
             "assigner": {"speaker": "А"}, "assignee": {"speaker": "Б"}}]}]}]}})
        return neuroday_mymeet_projection.project(self.workspace, account, f"mymeet-{account}",
                                                   meeting, own, fetch)

    def ingest(self, update_id, account=1):
        return ingest.ingest_telegram_task(self.workspace, account, bot_id=73, bound_actor=4300 + account,
                                           private_chat=4300 + account, sender=4300 + account,
                                           update_id=update_id, title="Из Telegram")

    def assert_new_id_above(self, deleted):
        top = self.max_task_id()
        self.assertGreater(top, deleted)
        return top

    def test_google_tasks_import_after_deleting_top_task(self):
        self.import_google("first")
        deleted = self.delete_top_task()
        self.assertEqual(self.import_google("second")["created"], 1)
        self.assert_new_id_above(deleted)

    def test_mymeet_import_after_deleting_top_task(self):
        self.import_google("seed")
        deleted = self.delete_top_task()
        self.assertEqual(self.import_mymeet("m1")["tasks_created"], 1)
        self.assert_new_id_above(deleted)

    def test_telegram_ingest_after_deleting_top_task(self):
        self.ingest(1)
        deleted = self.delete_top_task()
        self.assertTrue(self.ingest(2)["created"])
        self.assert_new_id_above(deleted)

    def test_raw_autoincrement_would_reuse_and_is_blocked_by_the_floor(self):
        # Documents why next_id is mandatory: SQLite would hand out the deleted id again.
        self.import_google("first")
        deleted = self.delete_top_task()
        with self.workspace.connect(write=True) as db, self.assertRaises(sqlite3.IntegrityError):
            db.execute("INSERT INTO tasks(space,title,status,external_id) VALUES (1,'x','x','raw')")
        self.assertLess(self.max_task_id(), deleted)

    def test_import_on_pre_generation_database_moves_ids_far_up_and_drops_sessions(self):
        with self.workspace.connect(write=True) as db:
            session = self.workspace.issue_session(db, 1)
            db.execute("DELETE FROM web_id_floor WHERE tbl='__generation'")
        before = self.max_task_id()
        self.import_google("after-upgrade")
        self.assertGreater(self.max_task_id(), before + demo_core._ID_FLOOR_UPGRADE_GAP - 1)
        with self.assertRaises(Rejected):
            self.workspace.session(session)

    def test_replayed_imports_do_not_duplicate_rows(self):
        self.import_google("same")
        self.import_mymeet("same")
        self.ingest(7)
        before = self.max_task_id(), len(flow.snapshot(self.workspace, 1)["tasks"])
        self.assertEqual(self.import_google("same")["created"], 0)
        self.assertEqual(self.import_mymeet("same")["tasks_created"], 0)
        self.assertFalse(self.ingest(7)["created"])
        self.assertEqual((self.max_task_id(), len(flow.snapshot(self.workspace, 1)["tasks"])), before)

    def test_imports_are_tenant_scoped_and_cannot_touch_foreign_tasks(self):
        self.import_google("shared-provider-id", account=1)
        self.import_google("shared-provider-id", account=2)
        mine = {row["id"] for row in flow.snapshot(self.workspace, 1)["tasks"]}
        theirs = {row["id"] for row in flow.snapshot(self.workspace, 2)["tasks"]}
        self.assertFalse(mine & theirs)
        foreign = next(row for row in flow.snapshot(self.workspace, 2)["tasks"] if row["source"] == "Google Tasks")
        for action, data in (("status", {"status": foreign["status"]}), ("update", {"title": "чужая"}),
                             ("delete", {})):
            with self.subTest(action=action), self.assertRaises(Rejected):
                flow.task(self.workspace, 1, action, {"id": foreign["id"], "version": foreign["version"], **data})
        self.assertIn(foreign, flow.snapshot(self.workspace, 2)["tasks"])
        telegram = self.ingest(11, account=2)["id"]
        self.assertIsNone(ingest.get_telegram_source(self.workspace, 1, telegram))
        self.assertIsNotNone(ingest.get_telegram_source(self.workspace, 2, telegram))


class GenerationMigrationTest(_WorkspaceCase):
    """MINOR from PR #77: tests only, demo_core behaviour unchanged."""

    def make_pre_generation(self):
        with self.workspace.connect(write=True) as db:
            self.workspace.issue_session(db, 1)
            db.execute("INSERT INTO links VALUES ('code', 'browser', 1, 9999999999, 0)")
            db.execute("DELETE FROM web_id_floor WHERE tbl='__generation'")
            return {row["tbl"]: row["last"] for row in db.execute("SELECT tbl,last FROM web_id_floor")}

    def state(self):
        with self.workspace.connect() as db:
            return ({row["tbl"]: row["last"] for row in db.execute("SELECT tbl,last FROM web_id_floor")},
                    db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0],
                    db.execute("SELECT COUNT(*) FROM links").fetchone()[0])

    def test_generation_change_clears_links_as_well_as_sessions(self):
        self.make_pre_generation()
        with self.workspace.connect(write=True) as db:
            ensure_id_floor(db)
        floors, sessions, links = self.state()
        self.assertEqual((sessions, links), (0, 0))
        self.assertEqual(floors["__generation"], demo_core._ID_FLOOR_GENERATION)

    def test_failure_on_second_table_rolls_back_the_whole_migration(self):
        before_floors = self.make_pre_generation()
        with self.workspace.connect(write=True) as db:
            db.execute("DROP TRIGGER web_id_floor_schedule_insert")
            db.execute("INSERT INTO schedule VALUES (?, 1, 'edge', '2026-12-01T10:00', 'edge', 1)",
                       (demo_core._SQLITE_MAX_ID - demo_core._ID_FLOOR_UPGRADE_GAP,))
        self.assertEqual(demo_core._ID_FLOOR_TABLES, ("tasks", "schedule"))
        with self.assertRaises(RuntimeError):
            with self.workspace.connect(write=True) as db:
                ensure_id_floor(db)
        floors, sessions, links = self.state()
        self.assertEqual(floors, before_floors)            # tasks floor was not raised either
        self.assertNotIn("__generation", floors)
        self.assertEqual((sessions, links), (1, 1))


class GoogleTasksManualStatusTest(_WorkspaceCase):
    """Codex MAJOR on 2a95362: a status set in Neuroday is a manual change like title/due."""

    def setUp(self):
        super().setUp()
        neuroday_google_tasks.prepare(self.workspace)
        self.item = {"_listId": "test-list", "id": "task", "title": "Из Google", "status": "needsAction",
                     "updated": "2026-12-01T10:00:00Z"}

    def page(self, *, complete=False, **changes):
        return neuroday_google_tasks.project(self.workspace, 1, "subject", [dict(self.item, **changes)],
                                             complete=complete)

    def row(self):
        return next(row for row in flow.snapshot(self.workspace, 1)["tasks"] if row["source"] == "Google Tasks")

    def mark_done(self):
        task = self.row()
        flow.task(self.workspace, 1, "status", {"id": task["id"], "version": task["version"], "status": ST_DONE})

    def test_manual_done_survives_fresh_deletion_in_google(self):
        self.page()
        self.mark_done()
        result = self.page(complete=True, deleted=True, updated="2026-12-02T10:00:00Z")
        self.assertEqual(result["cancelled"], 0)
        self.assertEqual(self.row()["status"], ST_DONE)

    def test_untouched_task_is_still_cancelled_by_fresh_deletion(self):
        self.page()
        self.assertEqual(self.page(complete=True, deleted=True, updated="2026-12-02T10:00:00Z")["cancelled"], 1)
        self.assertEqual(self.row()["status"], ST_CANCELLED)

    def test_two_manual_changes_before_sync_keep_the_last_choice(self):
        # Codex MAJOR on 46dd5e9: done -> back to work before any sync is still a manual choice.
        self.page()
        self.mark_done()
        task = self.row()
        flow.task(self.workspace, 1, "status", {"id": task["id"], "version": task["version"], "status": ST_IN_WORK})
        self.page(status="completed", updated="2026-12-02T10:00:00Z")
        self.assertEqual(self.row()["status"], ST_IN_WORK)
        result = self.page(complete=True, deleted=True, updated="2026-12-03T10:00:00Z")
        self.assertEqual((result["cancelled"], self.row()["status"]), (0, ST_IN_WORK))

    def test_task_restored_in_google_after_deletion_follows_google_again(self):
        # QA MINOR on c01f7c4: cancel_task must reset the marker set by its own UPDATE.
        self.page()
        self.page(complete=True, deleted=True, updated="2026-12-02T10:00:00Z")
        self.assertEqual(self.row()["status"], ST_CANCELLED)
        self.page(updated="2026-12-03T10:00:00Z")
        self.assertEqual(self.row()["status"], ST_IN_WORK)

    def test_manual_status_survives_remote_temporarily_matching_value(self):
        self.page()
        self.mark_done()
        self.page(status="completed", updated="2026-12-02T10:00:00Z")   # Google briefly agrees
        self.page(status="needsAction", updated="2026-12-03T10:00:00Z")  # then reopens
        self.assertEqual(self.row()["status"], ST_DONE)

    def test_remote_status_still_flows_when_user_did_not_touch_it(self):
        self.page()
        self.page(status="completed", updated="2026-12-02T10:00:00Z")
        self.assertEqual(self.row()["status"], ST_DONE)
        self.page(status="needsAction", updated="2026-12-03T10:00:00Z")
        self.assertEqual(self.row()["status"], ST_IN_WORK)


class GoogleTasksConfirmedWriteTest(unittest.IsolatedAsyncioTestCase):
    """Codex MINOR on c01f7c4: the marker is cleared by the real receipt path, not a direct call."""

    def setUp(self):
        from test_neuroday_tasks_sync import FixtureWriter
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Workspace(Path(directory.name) / "workspace.sqlite")
        self.workspace.initialize(allow_fixtures=True)
        flow.prepare(self.workspace)
        neuroday_google_tasks.prepare(self.workspace)
        self.writer = FixtureWriter()
        neuroday_google_tasks.project(self.workspace, 1, "verified", [{**self.writer.current, "_listId": "my-list"}],
                                      complete=True, lists=[{"id": "my-list", "title": "Список"}])
        self.local_id = next(iter(neuroday_google_tasks.view(self.workspace, 1, verified_subject="verified")["tasks"]))

    def marker(self):
        with self.workspace.connect() as db:
            return db.execute("SELECT manual_status FROM web_google_task_source WHERE task=?",
                              (self.local_id,)).fetchone()[0]

    async def test_confirmed_status_write_through_mutate_clears_the_manual_marker(self):
        from uuid import uuid4
        from neuroday_tasks_sync import mutate
        flow.task(self.workspace, 1, "status", {"id": self.local_id, "version": 1, "status": ST_DONE})
        self.assertEqual(self.marker(), 1)
        version = next(row for row in flow.snapshot(self.workspace, 1)["tasks"] if row["id"] == self.local_id)["version"]
        await mutate(self.workspace, 1, "verified",
                     {"action": "patch", "requestId": str(uuid4()), "id": self.local_id,
                      "version": version, "status": ST_DONE},
                     transport=self.writer, token="synthetic-token", allowed=True,
                     guard=lambda db: None, conditional_supported=True)
        self.assertEqual(self.writer.writes[0][2].get("status"), "completed")
        self.assertEqual(self.marker(), 0)


class MymeetMalformedProtocolTest(_WorkspaceCase):
    """Codex MAJOR on 2a95362: the shared parser swallows errors; Web must not commit a partial protocol."""

    def setUp(self):
        super().setUp()
        neuroday_mymeet_projection.prepare(self.workspace)
        self.meeting = {"id": "meeting", "calendarEventId": "event", "name": "Совещание",
                        "startTime": "2026-12-04T10:00:00Z"}
        self.own = {"id": "event", "organizer": {"self": True}}
        self.good = {"id": "t1", "task": "Первое", "due_date": "2026-12-08"}

    def protocol(self, items=None, **entity):
        return {"followup_v2": {"templates": [{"entities": [
            {"name": "tasks", "html_text": items if items is not None else [], **entity}]}]}}

    def run_import(self, protocol):
        return neuroday_mymeet_projection.project(self.workspace, 1, "subject", self.meeting, self.own,
                                                  Mock(return_value=protocol))

    def test_corrupted_item_in_the_middle_rejects_whole_protocol_without_writes(self):
        before = (self.max_task_id(), len(flow.snapshot(self.workspace, 1)["tasks"]))
        broken = (
            self.protocol([self.good, "not-an-object", {"id": "t3", "task": "Третье"}]),
            self.protocol([self.good, {"id": "t2", "task": 42}]),
            self.protocol([self.good, {"id": "t2", "task": "x", "assignee": {"speaker": 7}}]),
            self.protocol([self.good, {"id": "t2", "task": "x", "deadline": ["2026-12-09"]}]),
            self.protocol(html_text='[{"id": "t1", "task": "a"}, '),
            self.protocol(html_text='{"id": "t1"}'),
            self.protocol(html_text={"id": "t1"}),
            {"followup_v2": None},
            {"followup_v2": {"templates": {"entities": []}}},
            {"followup_v2": {"templates": [{"entities": ["tasks"]}]}},
        )
        for protocol in broken:
            with self.subTest(protocol=protocol), self.assertRaises(Rejected) as caught:
                self.run_import(protocol)
            self.assertEqual(caught.exception.status, 502)
        self.assertEqual((self.max_task_id(), len(flow.snapshot(self.workspace, 1)["tasks"])), before)
        with self.workspace.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM web_mymeet_protocol_source").fetchone()[0], 0)

    def test_valid_protocol_with_json_text_and_items_without_id_still_imports(self):
        import json
        items = [self.good, {"id": "t2", "task": "Второе", "assignee": "Строкой"}, {"task": "Без ID"}]
        self.assertEqual(self.run_import(self.protocol(html_text=json.dumps(items)))["tasks_created"], 2)


class CalendarHiddenMarkupTest(unittest.TestCase):
    """Codex MINOR on 2a95362: only visible text and <a href> can provide the conference link."""

    def join_url(self, description):
        return normalize(event("e", description=description), include_received=True).details.join_url

    def test_hidden_markup_cannot_substitute_the_conference(self):
        hidden = (
            "<!-- https://telemost.yandex.ru/j/111 -->",
            "<script>var u='https://telemost.yandex.ru/j/222'</script>",
            "<style>a{background:url(https://telemost.yandex.ru/j/333)}</style>",
            '<img alt="https://telemost.yandex.ru/j/444" src="x">',
            '<span data-u="https://telemost.yandex.ru/j/555"></span>',
            "<span hidden>https://telemost.yandex.ru/j/666</span>",
            '<div style="display: none">https://telemost.yandex.ru/j/777</div>',
            '<p style="visibility:hidden"><b>https://telemost.yandex.ru/j/888</b></p>',
            '<span aria-hidden="true"><a href="https://telemost.yandex.ru/j/101">x</a></span>',
            '<span aria-hidden>https://telemost.yandex.ru/j/103</span>',
            '<span style="display:/**/none">https://telemost.yandex.ru/j/104</span>',
            '<span style="DISPLAY : NONE !important">https://telemost.yandex.ru/j/105</span>',
            '<span style="font-size: 0px">https://telemost.yandex.ru/j/106</span>',
            """<span style="font-family:'/*';display:none">https://telemost.yandex.ru/j/107</span>""",
            """<span style="font-family:'/*';display:/**/none">https://telemost.yandex.ru/j/108</span>""",
            """<span style='font-family:"a\\"/*";display:none'>https://telemost.yandex.ru/j/109</span>""",
            '<span style="display:none!important;display:block">https://telemost.yandex.ru/j/110</span>',
            """<span style="--x:a\\';display:none">https://telemost.yandex.ru/j/111</span>""",
            '<span style="display:none;display:bogus">https://telemost.yandex.ru/j/112</span>',
            '<span style="display:none;display:">https://telemost.yandex.ru/j/113</span>',
            '<span style="visibility:collapse">https://telemost.yandex.ru/j/114</span>',
            "<span style=\"font-family:'x\n;display:none\">https://telemost.yandex.ru/j/115</span>",
            '<span style="display:n\\one">https://telemost.yandex.ru/j/116</span>',
            '<span style="display:\\6e one">https://telemost.yandex.ru/j/117</span>',
            '<span style="font-size:.0">https://telemost.yandex.ru/j/118</span>',
            '<span style="opacity:0">https://telemost.yandex.ru/j/119</span>',
            # fail closed: overrides, unknown, signed or computed values all count as hidden
            '<span style="display:none;display:block">https://telemost.yandex.ru/j/120</span>',
            '<span style="font-size:0;font-size:bogus">https://telemost.yandex.ru/j/121</span>',
            '<span style="display:none;display:b lock">https://telemost.yandex.ru/j/122</span>',
            '<span style="opacity:+0">https://telemost.yandex.ru/j/123</span>',
            '<span style="opacity:-1">https://telemost.yandex.ru/j/124</span>',
            '<span style="opacity:0.001">https://telemost.yandex.ru/j/125</span>',
            '<span style="font-size:calc(0px)">https://telemost.yandex.ru/j/126</span>',
            '<span style="visibility:hidden;visibility:bogus">https://telemost.yandex.ru/j/127</span>',
            '<span style="opacity:0;opacity:1">https://telemost.yandex.ru/j/128</span>',
            '<span style="background:url(a[b);display:none">https://telemost.yandex.ru/j/129</span>',
            '<span style="displ\\61 y:none">https://telemost.yandex.ru/j/130</span>',
            '<span style="disp\\lay:none">https://telemost.yandex.ru/j/131</span>',
            '<span style="dis/**/play:none">https://telemost.yandex.ru/j/132</span>',
            '<span style="/*;x:y*/display:none">https://telemost.yandex.ru/j/134</span>',
            '<span style="/*;x:y*/visibility:hidden">https://telemost.yandex.ru/j/135</span>',
            '<span style="display:none" style="color:red">https://telemost.yandex.ru/j/136</span>',
            '<span aria-hidden="true" aria-hidden="false">https://telemost.yandex.ru/j/137</span>',
            '<span style="font:0/0 a">https://telemost.yandex.ru/j/138</span>',
            '<span style="display:none"/>https://telemost.yandex.ru/j/139</span>',
            '<span style="opacity:0.5"><span style="opacity:0.5">https://telemost.yandex.ru/j/141</span></span>',
            '<span style="font-size:0.5em">https://telemost.yandex.ru/j/142</span>',
            '<span style="font-size:smaller">https://telemost.yandex.ru/j/143</span>',
            '<p><div hidden></p>https://telemost.yandex.ru/j/144</div>',
            '<dialog>https://telemost.yandex.ru/j/145</dialog>',
            '<details><summary>x</summary>https://telemost.yandex.ru/j/146</details>',
            '<span hidden></span>https://telemost.yandex.ru/j/147',
            '<script><!--<script></script><a href="https://telemost.yandex.ru/j/148">x</a></script>',
            '<script></ script>https://telemost.yandex.ru/j/149</script>',
            '<style></ style>https://telemost.yandex.ru/j/150</style>',
            '<script/><style></style>https://telemost.yandex.ru/j/151</script>',
            '<style/><script></script>https://telemost.yandex.ru/j/152</style>',
            '<style>.x{display:none}</style><a class="x" href="https://telemost.yandex.ru/j/153">Войти</a>',
            '<div style="content-visibility:hidden">https://telemost.yandex.ru/j/154</div>',
            '<progress>https://telemost.yandex.ru/j/155</progress>',
            '<div popover><a href="https://telemost.yandex.ru/j/156">Войти</a></div>',
            '<a href="https://telemost.yandex.ru/j/157">\u3164\u2800</a>',
            '<span class="x">https://telemost.yandex.ru/j/158</span>',
            '<img alt=" https://telemost.yandex.ru/j/159 ',
            '<b>x</b><!-- https://telemost.yandex.ru/j/160',
            '<a href="https://telemost.yandex.ru/j/161">' + "<sup>" * 20 + "join" + "</sup>" * 20 + "</a>",
            "<sub>" * 20 + "https://telemost.yandex.ru/j/162" + "</sub>" * 20,
            "<ul>" * 50 + "<li>https://telemost.yandex.ru/j/163",
            "<ul></ol>" * 50 + "<li>https://telemost.yandex.ru/j/169",
            "<ul><ol></ul>" * 3 + "<li>https://telemost.yandex.ru/j/170",
            "&nbsp;" * 1000 + '<a href="https://telemost.yandex.ru/j/171">Join</a>',
            '<img src="x" width="1" height="1000000"><br><a href="https://telemost.yandex.ru/j/172">Join</a>',
            "x" * 400 + " https://telemost.yandex.ru/j/173",
            "W" * 290 + '<a href="https://telemost.yandex.ru/j/174">Join</a>',
            "W" * 290 + "https://telemost.yandex.ru/j/175",
            "\ufdfd" * 20 + "<b>https://telemost.yandex.ru/j/176</b>",
            "&nbsp;" * 290 + '<a href="https://telemost.yandex.ru/j/177">Join</a>',
            "W" * 290 + '</div><a href="https://telemost.yandex.ru/j/178">Join</a>',
            "W" * 290 + "</div>https://telemost.yandex.ru/j/179",
            '<a href="https://telemost.yandex.ru/j/180">' + "&nbsp;" * 290 + "Join</a>",
            "W" * 290 + "<html-blob>https://telemost.yandex.ru/j/182</html-blob>",
            "W" * 290 + '</li><a href="https://telemost.yandex.ru/j/183">Join</a>',
            "W" * 290 + '</ul><a href="https://telemost.yandex.ru/j/184">Join</a>',
            "W" * 290 + '</html-blob><a href="https://telemost.yandex.ru/j/185">Join</a>',
            '<a href="https://telemost.yandex.ru/j/186">\u202e Join' + "W" * 290 + "\u202c</a>",
            "&#x202E; https://telemost.yandex.ru/j/187 " + "W" * 200,
            "\u05d0 " + "W" * 200 + " https://telemost.yandex.ru/j/188",
            "W" * 290 + '( <a href="https://telemost.yandex.ru/j/189">Join</a>',
            "W" * 290 + "( https://telemost.yandex.ru/j/190",
            "W" * 290 + "\u00ab https://telemost.yandex.ru/j/191",
            "( https://telemost.yandex.ru/j/192",
            'Встреча ( <a href="https://telemost.yandex.ru/j/193">Join</a>',
            '<span>x</span x="> https://telemost.yandex.ru/j/194 ">',
            "<b>x</b >https://telemost.yandex.ru/j/195",
            '<a href="&nbsp;https://telemost.yandex.ru/j/196">Join</a>',
            '<a href=" https://telemost.yandex.ru/j/197">Join</a>',
            '<a href="https://example.org/">https://telemost.yandex.ru/j/198</a>',
            '<a href="https://example.org/">Join https://telemost.yandex.ru/j/199 now</a>',
            '<a href="https://telemost.yandex.ru/j/111">https://telemost.yandex.ru/j/222</a>',
            '<a href="https://telemost.yandex.ru/j/112">Войти https://telemost.yandex.ru/j/223</a>',
            '<a href="https://telemost.yandex.ru/j/113">https://<b>telemost.yandex.ru/j/224</b></a>',
            '<a href="https://telemost.yandex.ru/j/114">HTTPS://telemost.yandex.ru/j/225</a>',
            '<a href="https://telemost.yandex.ru/j/115">htt&#8203;ps://telemost.yandex.ru/j/226</a>',
            '<a href="https://telemost.yandex.ru/j/116">telemost.yandex.ru/j/227</a>',
            '<a href="https://telemost.yandex.ru/j/117">telemost\u2024yandex\u2024ru\u2215j\u2215228</a>',
            '<a href="https://telemost.yandex.ru/j/118">Войти<a href="https://telemost.yandex.ru/j/119">x.ru/229</a>',
            '<a href="https://telemost.yandex.ru/j/120">https://telemost.yandex.ru/j/120<b>23</b></a>',
            '<a href="https://telemost.yandex.ru/j/121">https://telemost.yandex.ru/j/121<span>/x</span></a>',
            '<a href="https://telemost.yandex.ru/j/122">https://telemost.yandex.ru/j/122</a>23',
            '<a href="https://telemost.yandex.ru/j/123">https://telemost.yandex.ru/j/123</a><b>4</b>',
            '<a href="https://telemost.yandex.ru/j/124">https</a>://telemost.yandex.ru/j/230',
            '<a href="https://telemost.yandex.ru/j/1&#1;25">Войти</a>',
            '<a href="https://telemost.yandex.ru/j/126">Войти</a>.ru/j/231',
            '<a href="https://telemost.yandex.ru/j/127">Телемост</a><b>.yandex.ru/j/232</b>',
            '<a href="https://telemost.yandex.ru/j/128">https\u02d0\u141f\u141ftelemost\ua4f8yandex'
            '\ua4f8ru\u141fj\u141f233</a>',
            '<a href="https://telemost.yandex.ru/j/129">j\ua4fd\u30ce\u1427234</a>',
            '<a href="https://telemost.yandex.ru/j/130">Телемост \uff12\uff12\uff12</a>',
            '<a href="https://telemost.yandex.ru/j/131">j \u00b2\u00b2\u00b2</a>',
            '<a href="https://telemost.yandex.ru/j/132">https</a><a></a>://telemost.yandex.ru/j/235',
            "https://telemost.yandex.ru/j/1&#1;33",
            "https://telemost.yandex.ru/j/1&#x7f;34",
            "https://telemost.yandex.ru/j/1&#xFDD0;35",
            "https://telemost.yandex.ru/j/&#1abc236",
            "https://telemost.yandex.ru/j/2&#" + "0" * 5000 + "1;40",
            "https://meet.google.com/abc-d&#x00000000001;efg-hij",
            "https://telemost.yandex.ru/j/1&#00000000001;37",
            '<a href="https://example.org/"><ul></a>https://telemost.yandex.ru/j/238</ul>',
            '<a href="https://telemost.yandex.ru/j/139"><div>Войти</div></a>',
            '<a href==https://telemost.yandex.ru/j/141>Войти</a>',
            "<a href=https://telemost.yandex.ru/j/142>Войти</a>",
            "<a href='https://telemost.yandex.ru/j/143'>Войти</a>",
            '<a href = "https://telemost.yandex.ru/j/144">Войти</a>',
            '<a href=="x target=\'"></a> https://telemost.yandex.ru/j/145',
            "<a href='x'></a> https://telemost.yandex.ru/j/146",
            '<a href="https://telemost.yandex.ru/j/147456">https://telemost.yandex.ru/j/147<br>456</a>',
            '<a href="https://telemost.yandex.ru/j/148456">https://telemost.yandex.ru/j/148</br>456</a>',
            '<a href="https://telemost.yandex.ru/j/149456">https://telemost.yandex.ru/j/149</p>456</a>',
            '<div><a href="https://telemost.yandex.ru/j/150456">https://telemost.yandex.ru/j/150</div>456</a>',
            '<ul><li><a href="https://telemost.yandex.ru/j/151456">https://telemost.yandex.ru/j/151</li>456</a>',
            '<ul><li><a href="https://telemost.yandex.ru/j/152">Войти</ul>https://telemost.yandex.ru/j/252</a>',
            "https://telemost.yandex.ru/j/200<span>456</span>",
            "https://telemost.yandex.ru/j/201<b>4</b> x",
            'https://telemost.yandex.ru/j/202"x',
            "https://telemost.yandex.ru/j/203&nbsp;x",
            '<html-blob>Повестка<!-- https://telemost.yandex.ru/j/164</html-blob>',
            '<a href="https://telemost.yandex.ru/j/165"><!--x</a>',
            '</ https://telemost.yandex.ru/j/166',
            '</- https://telemost.yandex.ru/j/167',
            '</3 https://telemost.yandex.ru/j/168',
            '<span style="font-family:\'a;display:none\'">https://telemost.yandex.ru/j/133</span>',
            "<div hidden><p>unclosed https://telemost.yandex.ru/j/102",
        )
        for markup in hidden:
            with self.subTest(markup=markup):
                self.assertIsNone(self.join_url("Описание " + markup))
        for markup in hidden:
            with self.subTest(before_visible=markup):
                # Fail closed: after a hidden element nothing is taken; never the hidden link.
                self.assertIn(self.join_url(markup + " Ссылка: https://telemost.yandex.ru/j/999"),
                              (None, "https://telemost.yandex.ru/j/999"))
        self.assertEqual(self.join_url("<p>a<br>b https://telemost.yandex.ru/j/5</p>"),
                         "https://telemost.yandex.ru/j/5")
        for style in ("font-size:1.2em", "display:block", "color:red", "content-visibility:hidden"):
            with self.subTest(any_style_hides=style):
                self.assertIsNone(self.join_url(f'<span style="{style}">https://telemost.yandex.ru/j/6</span>'))
        self.assertIsNone(self.join_url('<span style="">https://telemost.yandex.ru/j/7</span>'))
        for markup in ('<a href="https://telemost.yandex.ru/j/14"><font color="#fff">join</font></a>',
                       '<a class="hide" href="https://telemost.yandex.ru/j/15">join</a>',
                       '<a href="https://telemost.yandex.ru/j/16">\u115f\uffa0\u1160</a>'):
            with self.subTest(allowlist=markup):
                self.assertIsNone(self.join_url(markup))
        self.assertEqual(self.join_url('<html-blob><p><b>Встреча</b></p><ul><li><a href="https://telemost.yandex.ru/j/17" '
                                       'target="_blank">Подключиться</a></li></ul><br></html-blob>'),
                         "https://telemost.yandex.ru/j/17")
        # An <a href> counts only with visible text inside it.
        self.assertIsNone(self.join_url('<a href="https://telemost.yandex.ru/j/8"></a>'))
        self.assertIsNone(self.join_url('<a href="https://telemost.yandex.ru/j/8"> </a>'))
        self.assertIsNone(self.join_url('<a href="https://telemost.yandex.ru/j/8">\u200b\u00a0\u2060</a>'))
        # A style or class arriving after the link still disables the whole description.
        self.assertIsNone(self.join_url('<a class="x" href="https://telemost.yandex.ru/j/12">Войти</a>'
                                        '<style>.x{display:none}</style>'))
        self.assertIsNone(self.join_url('https://telemost.yandex.ru/j/13 <span style="x">y</span>'))
        # Markup past the length limit is never cut off: the description is skipped whole.
        self.assertIsNone(self.join_url('https://telemost.yandex.ru/j/18 ' + "x " * 16384
                                        + "<style>a{display:none}</style>"))
        # A link starting a line or after an ordinary space counts.
        for markup in ("Ссылка: https://telemost.yandex.ru/j/21", "Ссылка:<br>https://telemost.yandex.ru/j/21",
                       'Ссылка: <a href="https://telemost.yandex.ru/j/21">Войти</a>',
                       '<p>Ссылка</p><a href="https://telemost.yandex.ru/j/21">Войти</a>',
                       "W" * 290 + '</p><a href="https://telemost.yandex.ru/j/21">Войти</a>',
                       "W" * 290 + '<div><a href="https://telemost.yandex.ru/j/21">Войти</a></div>'):
            with self.subTest(line_start=markup):
                self.assertEqual(self.join_url(markup), "https://telemost.yandex.ru/j/21")
        self.assertEqual(self.join_url("<ul><li>a<ul><li>b<ul><li>https://telemost.yandex.ru/j/20"
                                       "</li></ul></li></ul></li></ul><ul><li>c</li></ul>"),
                         "https://telemost.yandex.ru/j/20")
        self.assertEqual(self.join_url('https://telemost.yandex.ru/j/19 ' + "x " * 15000),
                         "https://telemost.yandex.ru/j/19")
        self.assertEqual(self.join_url('<a href="https://telemost.yandex.ru/j/9"></a>'
                                       '<a href="https://telemost.yandex.ru/j/10">Войти</a>'),
                         "https://telemost.yandex.ru/j/10")
        self.assertEqual(self.join_url('<a href="https://telemost.yandex.ru/j/11"><b>Войти</b></a>'),
                         "https://telemost.yandex.ru/j/11")

    def test_parser_crashing_markup_fails_closed_without_leaking_text(self):
        # Security MAJOR on c01f7c4: stdlib HTMLParser raises on "<![x" quoting the input.
        from neuroday_integrations import CalendarDescription
        for markup in ("<![" + SECRET + "[x", "<![x", "<!x", "<![CDATA[" + SECRET, "<!" + SECRET):
            with self.subTest(markup=markup):
                description = "https://telemost.yandex.ru/j/7 " + markup
                # Never raises; a description the parser rejects yields no link (fail closed).
                self.assertIn(self.join_url(description), (None, "https://telemost.yandex.ru/j/7"))
                text = CalendarDescription.text(description)
                self.assertIn("https://telemost.yandex.ru/j/7", text)

    def test_attribute_scan_is_linear(self):
        import time
        started = time.monotonic()
        for markup in ('<span style="' + "/*;" * 10000 + '">x</span>',
                       '<span ' + 'style="a" ' * 900 + '>x</span>',
                       '<a href="https://telemost.yandex.ru/j/1">' + "<b>" * 990 + "x",
                       '<span/>a' * 990):
            self.join_url(markup)
        self.assertLess(time.monotonic() - started, 1.0)

    def test_injected_parser_failure_is_contained_in_both_parsers(self):
        # Independent of the CPython patch level: force the parser to fail with input in the message.
        from html.parser import HTMLParser
        from neuroday_integrations import CalendarDescription

        def explode(parser, data):
            raise AssertionError("unknown status keyword " + data)
        with patch.object(HTMLParser, "feed", explode):
            self.assertIsNone(self.join_url("https://telemost.yandex.ru/j/7 " + SECRET))
            text = CalendarDescription.text("<b>https://telemost.yandex.ru/j/7</b> " + SECRET)
        self.assertIn("https://telemost.yandex.ru/j/7", text)

    def test_pathological_markup_is_bounded_in_time(self):
        # Security MINOR on 46dd5e9: stdlib HTMLParser is quadratic on "<a <a <a ...".
        import time
        from neuroday_integrations import CalendarDescription
        attack = "<a " * 10000
        started = time.monotonic()
        self.assertIsNone(self.join_url(attack + " https://telemost.yandex.ru/j/1"))
        CalendarDescription.text(attack)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertIn("текст", CalendarDescription.text("<b>" * 1500 + "текст"))

    def test_visible_text_and_anchor_href_are_used(self):
        self.assertEqual(self.join_url("Подключайтесь https://telemost.yandex.ru/j/1"),
                         "https://telemost.yandex.ru/j/1")
        self.assertEqual(self.join_url('<a href="https://telemost.yandex.ru/j/2">войти</a>'),
                         "https://telemost.yandex.ru/j/2")
        self.assertEqual(self.join_url("ссылка https://telemost.yandex.ru/j/3"),
                         "https://telemost.yandex.ru/j/3")
        # No wrap opportunity before the link (&nbsp;): its position is not guaranteed.
        self.assertIsNone(self.join_url("ссылка&nbsp;https://telemost.yandex.ru/j/3"))


    def test_bare_url_ends_at_a_visible_boundary(self):
        url = "https://telemost.yandex.ru/j/7"
        for description in (url, url + " далее", url + "<br>x", "<p>" + url + "</p>x",
                            url + "<b> x</b>", "<div>" + url + "</div>", url + "<p>x</p>",
                            '<a href="%s">Войти</a>' % url):
            with self.subTest(description=description):
                self.assertEqual(self.join_url(description), url)

    def test_anchor_captions_that_are_words_or_the_href(self):
        url = "https://telemost.yandex.ru/j/8"
        for caption in ("Войти", "Join meeting", "Подключиться (Телемост)", "Zoom — вход!",
                        url, " " + url + " ", "<b>Войти</b>"):
            with self.subTest(caption=caption):
                self.assertEqual(self.join_url('<a href="%s">%s</a>' % (url, caption)), url)
        for after in (" далее", "<br>x", "</p>", ""):
            with self.subTest(after=after):
                self.assertEqual(self.join_url('<a href="%s">%s</a>%s' % (url, url, after)), url)

    def test_location_link_is_used_as_plain_text(self):
        def join(**fields):
            return normalize(event("e", **fields), include_received=True).details.join_url
        url = "https://telemost.yandex.ru/j/41"
        self.assertEqual(join(location=url), url)
        self.assertEqual(join(location="Переговорная 3, " + url), url)
        # Location wins over the description; markup in location is just text.
        self.assertEqual(join(location=url, description="https://telemost.yandex.ru/j/42"), url)
        self.assertEqual(join(location='<a href="https://telemost.yandex.ru/j/43">x</a>'), None)
        self.assertEqual(join(location="Офис & онлайн: https://telemost.yandex.ru/j/44"),
                         "https://telemost.yandex.ru/j/44")
        # The same visibility rules apply: no wrap point, Bidi, an over-long run.
        for location in ("Комната" + url, "\u202e " + url, "W" * 290 + "( " + url, "W" * 400 + " " + url):
            with self.subTest(location=location[:40]):
                self.assertIsNone(join(location=location))
        # A broken location does not hide the description's link.
        self.assertEqual(join(location="\u202e", description="https://telemost.yandex.ru/j/45"),
                         "https://telemost.yandex.ru/j/45")
        self.assertIsNone(join(location=None))
        self.assertIsNone(join(location=["https://telemost.yandex.ru/j/46"]))


class IntegrationsHardeningTest(unittest.IsolatedAsyncioTestCase):
    """Security MINOR on 2a95362: bounded Google responses, mirror cleared regardless of the read flag."""

    async def test_google_transport_rejects_oversized_and_malformed_bodies(self):
        from neuroday_integrations import MAX_RESPONSE_BYTES, GoogleTransport

        async def huge(request):
            return web.Response(body=b'{"a":"' + b"x" * (MAX_RESPONSE_BYTES + 10) + b'"}',
                                content_type="application/json")

        async def broken(request):
            return web.Response(text="RESPONSE-BODY-CANARY", content_type="application/json")

        async def small(request):
            return web.json_response({"sub": "ok"})

        app = web.Application()
        for path, handler in (("/huge", huge), ("/broken", broken), ("/small", small)):
            app.router.add_get(path, handler)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        transport = GoogleTransport()
        self.assertEqual(await transport.request(str(server.make_url("/small")), token="t"), {"sub": "ok"})
        for path in ("/huge", "/broken"):
            with self.subTest(path=path), self.assertRaises(Rejected) as caught:
                await transport.request(str(server.make_url(path)), token=SECRET)
            self.assertEqual(caught.exception.status, 502)
            self.assertNotIn(SECRET, _exception_text(caught.exception))
            self.assertNotIn("RESPONSE-BODY-CANARY", _exception_text(caught.exception))

    def test_calendar_disconnect_clears_mirror_even_when_reading_is_off(self):
        import os
        from cryptography.fernet import Fernet
        import neuroday_calendar_projection
        from neuroday_integrations import Integrations

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        workspace = Workspace(Path(directory.name) / "workspace.sqlite")
        workspace.initialize(allow_fixtures=True)
        neuroday_calendar_projection.prepare(workspace)
        with workspace.connect(write=True) as db:
            for space in (1, 2):
                db.execute("INSERT INTO web_google_calendar_real_sync VALUES (?, 'b', 'c', 1)", (space,))
                db.execute("INSERT INTO web_google_calendar_real_events VALUES (?, 'e', ?)",
                           (space, '{"attendees": ["person@example.test"]}'))
        env = {"NEURODAY_GOOGLE_OIDC_APPROVED": "1", "NEURODAY_GOOGLE_CLIENT_ID": "synthetic-client",
               "NEURODAY_GOOGLE_CLIENT_SECRET": "synthetic-secret",
               "NEURODAY_INTEGRATIONS_KEY": Fernet.generate_key().decode()}
        with patch.dict(os.environ, env, clear=True):
            integrations = Integrations(workspace, "https://neuroday.example.test", transport=Mock())
        self.assertFalse(integrations.calendar_read_enabled)
        integrations.disconnect(1, "google-calendar")
        with workspace.connect() as db:
            spaces = [row[0] for row in db.execute("SELECT space FROM web_google_calendar_real_events")]
        self.assertEqual(spaces, [2])                    # only the disconnecting space is cleared


class TelemostLinkSafetyTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Workspace(Path(directory.name) / "fixture.sqlite")
        self.workspace.initialize(allow_fixtures=True)
        neuroday_telemost.prepare(self.workspace)
        self.transport = CalendarFixture()
        self.calendar = OwnedCalendar(self.transport, subject="fixture-sub", calendar_id="fixture-primary")

    UNSAFE = (
        "javascript:alert(1)",
        "http://telemost.yandex.ru/j/123",
        "https://telemost.yandex.ru.evil.test/j/123",
        "https://evil.test/telemost.yandex.ru/j/123",
        "https://user@telemost.yandex.ru/j/123",
        "https://telemost.yandex.ru:8443/j/123",
        "https://telemost.yandex.ru/j/123?next=https://evil.test",
        "https://telemost.yandex.ru/j/123#x",
        "https://telemost.yandex.ru/j/../admin",
        "https://telemost.yandex.ru/j/12a",
        "https://telemost.yandex.ru/j/123\"><script>",
        "https://TELEMOST.YANDEX.RU/j/123",
        "",
        None,
    )

    def test_video_url_accepts_only_exact_known_conference_links(self):
        self.assertEqual(_video_url("https://telemost.yandex.ru/j/1234"), "https://telemost.yandex.ru/j/1234")
        self.assertEqual(_video_url("https://meet.google.com/abc-defg-hij"), "https://meet.google.com/abc-defg-hij")
        for value in self.UNSAFE:
            with self.subTest(value=value):
                self.assertIsNone(_video_url(value))

    def test_description_html_cannot_inject_a_join_link(self):
        cases = {
            # The browser opens the href, not the caption: a URL in the caption is never taken.
            '<a href="javascript:alert(1)">https://telemost.yandex.ru/j/1</a>': None,
            "&lt;script&gt;https://telemost.yandex.ru.evil.test/j/9&lt;/script&gt;": None,
            # The visible address runs on past the quote: not the same link, nothing is taken.
            '<b>x</b> https://telemost.yandex.ru/j/5"onmouseover=x': None,
            '<b>x</b> https://telemost.yandex.ru/j/5 "onmouseover=x': "https://telemost.yandex.ru/j/5",
            # Any attribute outside the allowlist disables links from the description.
            '<img src=x onerror=alert(1)> https://telemost.yandex.ru/j/5': None,
            "https://evil.test/?u=https://telemost.yandex.ru/j/7": None,
        }
        for description, expected in cases.items():
            with self.subTest(description=description):
                item = event("ev", description=description, organizer={"self": True})
                self.assertEqual(normalize(item, include_received=True).details.join_url, expected)

    def test_unsafe_created_link_is_never_attached_nor_resent(self):
        self.transport.events["meeting"] = event("meeting")
        for index, value in enumerate(self.UNSAFE):
            event_id = f"meeting{index}"
            self.transport.events[event_id] = event(event_id)
            create = Mock(return_value=value)
            with self.subTest(value=value):
                with self.assertRaises(Rejected):
                    neuroday_telemost.reconcile(self.workspace, 1, self.calendar, event_id,
                                                create_conference=create, guard=lambda db: None)
                again = neuroday_telemost.reconcile(self.workspace, 1, self.calendar, event_id,
                                                    create_conference=create, guard=lambda db: None)
                self.assertEqual(again, "uncertain_create")
                create.assert_called_once()
        self.assertEqual(self.transport.writes, [])

    def test_private_preview_database_refuses_conference_writes(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        preview = Workspace(Path(directory.name) / "preview.sqlite")
        preview.initialize()
        neuroday_telemost.prepare(preview)
        create = Mock()
        with self.assertRaises(Rejected):
            neuroday_telemost.reconcile(preview, 1, self.calendar, "meeting",
                                        create_conference=create, guard=lambda db: None)
        create.assert_not_called()


class CalendarDatesAndIdentifiersTest(unittest.TestCase):
    def test_timed_events_are_stored_in_utc_with_zone_and_all_day_end_is_exclusive(self):
        timed = normalize(event("t", start={"dateTime": "2026-03-29T01:30:00+03:00", "timeZone": "Europe/Moscow"},
                                end={"dateTime": "2026-03-29T02:30:00+03:00", "timeZone": "Europe/Moscow"}))
        self.assertEqual((timed.start, timed.end, timed.time_zone, timed.all_day),
                         ("2026-03-28T22:30:00+00:00", "2026-03-28T23:30:00+00:00", "Europe/Moscow", False))
        same_instant = normalize(event("u", start={"dateTime": "2026-03-28T22:30:00Z"},
                                       end={"dateTime": "2026-03-28T23:30:00Z"}))
        self.assertEqual((same_instant.start, same_instant.time_zone), (timed.start, None))
        day = normalize(event("d", start={"date": "2026-12-31"}, end={"date": "2027-01-01"}))
        self.assertEqual((day.start, day.end, day.all_day), ("2026-12-31", "2027-01-01", True))

    def test_invalid_bounds_are_rejected_without_echoing_provider_data(self):
        broken = (
            {"start": {"date": "2026-12-31"}, "end": {"date": "2026-12-31"}},
            {"start": {"date": "2026-12-31"}, "end": {"dateTime": "2027-01-01T10:00:00+03:00"}},
            {"start": {"dateTime": "2026-12-31T10:00:00+03:00"}, "end": {"dateTime": "2026-12-31T09:00:00+03:00"}},
            {"start": {"dateTime": SECRET}, "end": {"dateTime": "2026-12-31T09:00:00+03:00"}},
            {"start": {"dateTime": "2026-12-31T10:00:00", "timeZone": "Mars/" + SECRET},
             "end": {"dateTime": "2026-12-31T11:00:00", "timeZone": "Mars/" + SECRET}},
            {"start": "2026-12-31", "end": None},
        )
        for bounds in broken:
            with self.subTest(bounds=bounds):
                with self.assertRaises(Rejected) as caught:
                    normalize(event("e", **bounds))
                self.assertNotIn(SECRET, _exception_text(caught.exception))

    def test_explicit_google_event_id_requires_one_unambiguous_value(self):
        self.assertEqual(explicit_google_event_id({"calendarEventId": "a"}), "a")
        self.assertEqual(explicit_google_event_id({"calendarEventId": "a", "googleEventId": "a"}), "a")
        for meeting in ({}, {"calendarEventId": ""}, {"calendarEventId": 5},
                        {"calendarEventId": "a", "gcalEventId": "b"}, {"eventId": "a"}):
            with self.subTest(meeting=meeting):
                self.assertIsNone(explicit_google_event_id(meeting))


class SpeechKitProviderTest(unittest.IsolatedAsyncioTestCase):
    """Loopback server stands in for Yandex SpeechKit; the client never leaves 127.0.0.1."""

    async def serve(self, handler):
        app = web.Application()
        app.router.add_post("/stt", handler)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        patcher = patch.object(neuroday_speechkit, "ENDPOINT", str(server.make_url("/stt")))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.logs = _capture_logs(self)
        self.seen = []

    def client(self):
        return neuroday_speechkit.SpeechKit(SECRET)

    def assert_generic_failure(self, caught):
        self.assertEqual((caught.exception.status, str(caught.exception)),
                         (502, "Не удалось распознать запись."))
        text = _exception_text(caught.exception) + "\n".join(self.logs.records)
        for leaked in (SECRET, "RESPONSE-BODY-CANARY", "AUDIO-CANARY"):
            self.assertNotIn(leaked, text)

    async def test_success_sends_key_only_in_header_and_returns_text(self):
        async def ok(request):
            self.seen.append((request.headers.get("Authorization"), dict(request.query), await request.read()))
            return web.json_response({"result": "Привет"})
        await self.serve(ok)
        self.assertEqual(await self.client()(b"\x00\x01" * 10), "Привет")
        authorization, query, body = self.seen[0]
        self.assertEqual(authorization, "Api-Key " + SECRET)
        self.assertNotIn(SECRET, repr(query))
        self.assertEqual(body, b"\x00\x01" * 10)
        self.assertFalse(any(SECRET in record for record in self.logs.records))

    async def test_provider_errors_timeouts_and_bad_payloads_fail_closed_without_leaks(self):
        async def error(request):
            return web.Response(status=500, text="RESPONSE-BODY-CANARY " + SECRET)

        async def not_json(request):
            return web.Response(status=200, text="RESPONSE-BODY-CANARY")

        async def wrong_shape(request):
            return web.json_response({"result": ["RESPONSE-BODY-CANARY"]})

        async def huge(request):
            return web.json_response({"result": "RESPONSE-BODY-CANARY" * 1000})

        async def redirect(request):
            raise web.HTTPFound("http://evil.test/")

        async def slow(request):
            await asyncio.sleep(2)
            return web.json_response({"result": "late"})

        for handler in (error, not_json, wrong_shape, huge, redirect, slow):
            with self.subTest(handler=handler.__name__):
                await self.serve(handler)
                with patch.object(neuroday_speechkit, "ClientTimeout", lambda total: ClientTimeout(total=0.3)):
                    with self.assertRaises(Rejected) as caught:
                        await self.client()(b"AUDIO-CANARY")
                self.assert_generic_failure(caught)

    async def test_invalid_recordings_and_credentials_are_rejected_before_any_request(self):
        async def never(request):
            self.seen.append(True)
            return web.json_response({"result": "x"})
        await self.serve(never)
        for recording in (b"", b"\x00", b"\x00" * 3, b"\x00" * (neuroday_speechkit.PCM_LIMIT + 2)):
            with self.subTest(size=len(recording)), self.assertRaises(Rejected):
                await self.client()(recording)
        for key in ("", "short", "bad key with spaces " * 2, "x" * 513):
            with self.subTest(key=key[:10]), self.assertRaises(ValueError) as caught:
                neuroday_speechkit.SpeechKit(key)
            self.assertNotIn(key or "\0", str(caught.exception))
        self.assertEqual(self.seen, [])


class ProductionBotIsolationTest(unittest.TestCase):
    BOT_FILES = ("main.py", "db.py", "auth.py", "gtasks.py", "crypto.py", "mymeet_sync.py",
                 "mymeet_payload.py", "my_tasks.py", "my_tasks_grouping.py")

    def imports(self, path):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                names.add(node.module.split(".")[0])
        return names

    def test_bot_modules_never_import_web_modules(self):
        web_modules = set(WEB_MODULES) | {"demo_core", "demo_workflows", "neuroday_contacts", "production_calendar"}
        for name in self.BOT_FILES:
            with self.subTest(file=name):
                self.assertFalse(self.imports(ROOT / name) & web_modules)

    def test_dockerfile_copies_only_an_explicit_list_of_bot_files(self):
        # Codex MINOR on 2a95362: catches "COPY . ." or globs, not just module names.
        allowed = {"requirements.txt", *self.BOT_FILES}
        # split() on any whitespace: a tab after COPY must not bypass the check.
        copies = [parts[1:-1] for parts in (line.split() for line in
                  (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines())
                  if parts and parts[0].upper() in ("COPY", "ADD")]
        self.assertTrue(copies)
        for sources in copies:
            for source in sources:
                with self.subTest(source=source):
                    self.assertNotIn(source.lstrip("-").split("=")[0], ("", ".", "./"))
                    self.assertFalse(set(source) & set("*?[") or source.endswith("/"))
                    self.assertIn(source, allowed)

    def test_docker_image_and_entrypoints_do_not_ship_web_modules(self):
        for name in ("Dockerfile", "Procfile", "fly.toml"):
            path = ROOT / name
            if path.exists():
                text = path.read_text(encoding="utf-8")
                for module in WEB_MODULES:
                    with self.subTest(file=name, module=module):
                        self.assertNotIn(module, text)

    def test_shared_mymeet_payload_keeps_its_bot_only_surface(self):
        # The Web helper lives in neuroday_imports, so the bot image is byte-for-byte unaffected.
        self.assertNotIn("explicit_google_event_id", (ROOT / "mymeet_payload.py").read_text(encoding="utf-8"))

    def test_web_modules_do_not_log_or_read_bot_storage(self):
        for module in WEB_MODULES:
            text = (ROOT / f"{module}.py").read_text(encoding="utf-8")
            with self.subTest(module=module):
                self.assertNotIn("import logging", text)
                self.assertNotIn("print(", text)
                self.assertNotIn("bot.db", text)
                self.assertNotIn("/data/", text)
                self.assertFalse(self.imports(ROOT / f"{module}.py") & {"db", "crypto", "main", "mymeet_sync"})


if __name__ == "__main__":
    unittest.main()
