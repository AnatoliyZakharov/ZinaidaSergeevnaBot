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
        self.workspace.initialize()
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
            '<a href="javascript:alert(1)">https://telemost.yandex.ru/j/1</a>': "https://telemost.yandex.ru/j/1",
            "&lt;script&gt;https://telemost.yandex.ru.evil.test/j/9&lt;/script&gt;": None,
            # The attribute payload is cut off: only the exact, quote-free link survives.
            '<img src=x onerror=alert(1)> https://telemost.yandex.ru/j/5"onmouseover=x': "https://telemost.yandex.ru/j/5",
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
