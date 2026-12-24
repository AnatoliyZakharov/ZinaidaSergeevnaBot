"""HTTP boundary of Neuroday Web: modes, tenant isolation and authority of every write."""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from aiohttp.test_utils import TestClient, TestServer
from cryptography.fernet import Fernet

from demo_core import Rejected, Workspace
import demo_workflows
from neuroday_google_calendar import OwnedCalendar, SyntheticCalendarTransport
from neuroday_integrations import CALLBACK, CALLBACK_COOKIES
from neuroday_tasks_sync import SyntheticTasksTransport
from neuroday_web_guard import GuardedWorkspace
import saas_demo
from saas_demo import COOKIE, create_app
from test_neuroday_integrations import FakeGoogle

HOST = "127.0.0.1:8443"
ORIGIN = "https://" + HOST
DOMAIN = "preview.example.test"
PREVIEW = "https://" + DOMAIN
APPROVED = {"NEURODAY_WEB_PREVIEW_APPROVED": "1"}


def dump(path):
    with sqlite3.connect(path) as db:
        return "\n".join(db.iterdump())


FIRST, SECOND = 1001, 1002  # real accounts start after the ids reserved for synthetic ones


class WebCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.workspace = Workspace(self.root / "fixture.sqlite")
        self.workspace.initialize(allow_fixtures=True)

    def private(self):
        workspace = Workspace(self.root / "private.sqlite")
        workspace.initialize()
        with workspace.connect(write=True) as db:
            self.assertEqual([workspace.create_account(db, name) for name in ("Ольга", "Пётр")], [FIRST, SECOND])
        return workspace

    async def serve(self, app):
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    def headers(self, workspace, account=None, origin=ORIGIN):
        account = account or (1 if workspace.fixture_writes_enabled() else FIRST)
        with workspace.connect(write=True) as db:
            token = workspace.issue_session(db, account)
        return {"Host": origin.removeprefix("https://"), "Origin": origin, "Cookie": f"{COOKIE}={token}",
                "X-CSRF-Token": workspace.session(token)[1]}


class ModeTests(WebCase):
    def test_nothing_starts_without_an_explicit_mode(self):
        deliver = lambda email, code: None
        private = self.private()
        before = dump(self.workspace.path), dump(private.path)
        with patch.dict(os.environ, {}, clear=True):
            for workspace, origin, options in (
                (self.workspace, ORIGIN, {}),                                    # no sign-in, no mode
                (private, PREVIEW, {"private_preview": True}),                   # preview not approved
                (private, ORIGIN, {"deliver_code": deliver}),                    # test codes on a real database
                (self.workspace, PREVIEW, {"deliver_code": deliver}),            # test codes on a public host
                (self.workspace, "https://127.0.0.1.example.test", {"deliver_code": deliver}),
                (self.workspace, "http://127.0.0.1", {"deliver_code": deliver}),
            ):
                with self.subTest(origin=origin, options=options), self.assertRaises(Rejected) as error:
                    create_app(workspace, origin, **options)
                self.assertEqual(error.exception.status, 403)
        with patch.dict(os.environ, APPROVED, clear=True):
            with self.assertRaises(Rejected):
                create_app(private, PREVIEW, private_preview=True, deliver_code=deliver)
            with self.assertRaises(Rejected):
                create_app(self.workspace, PREVIEW, private_preview=True)
            for origin in ("http://preview.example.test", "https://preview.example.test/", "https://Preview.test"):
                with self.assertRaises(ValueError):
                    create_app(private, origin, private_preview=True)
        self.assertEqual((dump(self.workspace.path), dump(private.path)), before)

    async def test_approved_preview_has_no_entry_point_and_no_integrations_by_default(self):
        private = self.private()
        with patch.dict(os.environ, APPROVED, clear=True):
            app = create_app(private, PREVIEW, private_preview=True)
        self.assertEqual(len(app.cleanup_ctx), 0)  # no background workers
        client = await self.serve(app)
        headers = {"Host": DOMAIN, "Origin": PREVIEW}
        session = await client.get("/api/session", headers=headers)
        self.assertEqual(await session.json(), {"linked": False, "signIn": False})
        for path in ("/api/link/start", "/api/link/finish", "/api/email/register", "/api/email/login",
                     "/api/email/code", "/api/email/verify", "/api/fixture/google-tasks",
                     "/api/fixture/telegram-link/start", "/api/fixture/calendar/refresh"):
            denied = await client.post(path, headers=headers, json={"actor": 1, "email": "a@example.test"})
            self.assertEqual(denied.status, 404, path)
        listed = await client.get("/api/integrations", headers=self.headers(private, origin=PREVIEW))
        self.assertEqual({row["status"] for row in (await listed.json())["integrations"]}, {"not_configured"})

    async def test_background_sync_needs_its_own_approval(self):
        env = {**APPROVED, "NEURODAY_GOOGLE_OIDC_APPROVED": "1", "NEURODAY_GOOGLE_CLIENT_ID": "synthetic",
               "NEURODAY_GOOGLE_CLIENT_SECRET": "synthetic", "NEURODAY_INTEGRATIONS_KEY": Fernet.generate_key().decode(),
               "NEURODAY_GOOGLE_CALENDAR_READ_APPROVED": "1"}
        for approval, expected in ({}, 0), ({"NEURODAY_BACKGROUND_SYNC_APPROVED": "1"}, 1):
            workspace = Workspace(self.root / f"background-{expected}.sqlite")
            workspace.initialize()
            loop = AsyncMock()
            with patch.dict(os.environ, {**env, **approval}, clear=True), \
                    patch("neuroday_integrations.Integrations.run_google_calendar_sync", loop):
                client = await self.serve(create_app(workspace, PREVIEW, private_preview=True))
                await asyncio.sleep(0)
                await client.close()
            self.assertEqual(loop.await_count, expected)

    async def test_closed_access_stops_a_running_mymeet_import(self):
        import neuroday_daily_runner

        private = self.private()
        env = {**APPROVED, "NEURODAY_GOOGLE_OIDC_APPROVED": "1", "NEURODAY_GOOGLE_CLIENT_ID": "synthetic",
               "NEURODAY_GOOGLE_CLIENT_SECRET": "synthetic", "NEURODAY_INTEGRATIONS_KEY": Fernet.generate_key().decode(),
               "NEURODAY_GOOGLE_CALENDAR_READ_APPROVED": "1", "NEURODAY_GOOGLE_CALENDAR_ACCOUNTS": str(FIRST),
               "NEURODAY_GOOGLE_CALENDAR_EMAIL": "owner@example.test",
               "NEURODAY_BACKGROUND_SYNC_APPROVED": "1", "NEURODAY_MYMEET_READ_APPROVED": "1",
               "NEURODAY_MYMEET_ACCOUNT": str(FIRST), "NEURODAY_MYMEET_API_KEY": "synthetic-key-synthetic",
               "NEURODAY_MYMEET_BACKGROUND_APPROVED": "1"}
        sync_due, closed, outcome, done = neuroday_daily_runner.sync_due, [], [], asyncio.Event()

        async def verified(integrations, account, _session):
            """Google answers with a new refresh token after access was closed and opened again."""
            row = integrations._active_calendar(account)
            private.close_access(account)
            private.open_access(account)
            closed.append(dump(private.path))
            return row, {"refresh_token": "replacement"}, MagicMock()

        async def due(*args, clock, **options):
            outcome.append(await sync_due(*args, clock=lambda: datetime(2026, 12, 8, 20, tzinfo=timezone.utc), **options))
            done.set()

        with patch.dict(os.environ, env, clear=True), \
                patch("neuroday_integrations.Integrations.run_google_calendar_sync", AsyncMock()), \
                patch("neuroday_integrations.Integrations.calendar_binding_matches", return_value=True), \
                patch("neuroday_integrations.Integrations.verified_primary_calendar", verified), \
                patch("saas_demo.neuroday_daily_runner.sync_due", due), \
                patch("saas_demo.neuroday_mymeet_read.sync") as imported:
            app = create_app(private, PREVIEW, private_preview=True)
            with private.connect(write=True) as db:
                db.execute("""INSERT INTO web_google_connections(account,provider,revision,refresh,subject,retry)
                    VALUES (?,'google-calendar','before',X'00',X'00',0)""", (FIRST,))
            client = await self.serve(app)
            await asyncio.wait_for(done.wait(), 10)
            await client.close()
        self.assertEqual(outcome, ["stale"])
        imported.assert_not_called()
        self.assertEqual(dump(private.path), closed[0])

    async def test_failure_response_and_log_hide_details(self):
        client = await self.serve(create_app(self.workspace, ORIGIN, deliver_code=lambda email, code: None))
        with patch("saas_demo.demo_workflows.snapshot", side_effect=RuntimeError("private title")), \
                self.assertLogs("saas_demo", "ERROR") as logs:
            response = await client.get("/api/workspace", headers=self.headers(self.workspace))
        self.assertEqual(response.status, 500)
        self.assertIn("default-src 'none'", response.headers["Content-Security-Policy"])
        self.assertNotIn("private title", await response.text() + "".join(logs.output))
        self.assertIsNone(logs.records[0].exc_info)


class BoundaryTests(WebCase):
    async def asyncSetUp(self):
        self.inbox = {}
        self.client = await self.serve(create_app(self.workspace, ORIGIN, deliver_code=self.inbox.__setitem__))

    async def call(self, method, path, headers=None, **options):
        response = await self.client.request(method, path, headers=headers or {"Host": HOST, "Origin": ORIGIN}, **options)
        return response.status, await response.json()

    async def test_code_sign_in_cookie_and_logout(self):
        email = "anna@neuroday.test"
        status, started = await self.call("POST", "/api/email/code", json={"email": email})
        self.assertEqual(status, 200)
        response = await self.client.post("/api/email/verify", headers={"Host": HOST, "Origin": ORIGIN}, json={
            "email": email, "challenge": started["challenge"], "code": self.inbox[email]})
        self.assertEqual(response.status, 200)
        cookie = response.cookies[COOKIE]
        self.assertTrue(cookie["secure"] and cookie["httponly"])
        self.assertEqual((cookie["samesite"], cookie["path"]), ("Strict", "/"))
        headers = {"Host": HOST, "Origin": ORIGIN, "Cookie": f"{COOKIE}={cookie.value}"}
        _, session = await self.call("GET", "/api/session", headers)
        headers["X-CSRF-Token"] = session["csrf"]
        self.assertEqual(await response.json(), {"linked": True, "csrf": session["csrf"]})  # entry.js compares them
        self.assertEqual(len((await self.call("GET", "/api/workspace", headers))[1]["protocols"]), 3)
        self.assertEqual((await self.call("POST", "/api/logout", headers))[0], 200)
        self.assertEqual((await self.call("GET", "/api/workspace", headers))[0], 401)

    async def test_host_origin_csrf_and_rate_limit(self):
        headers = self.headers(self.workspace)
        payload = {"json": {"title": "Проверка"}}
        create = "/api/workspace/create"
        for changed, status in (({"Host": "untrusted.example"}, 400), ({"Origin": "https://untrusted.example"}, 403),
                                ({"X-CSRF-Token": "wrong"}, 401), ({"X-CSRF-Token": "чужой"}, 401), ({"X-CSRF-Token": ""}, 403)):
            with self.subTest(changed=changed):
                self.assertEqual((await self.call("POST", create, {**headers, **changed}, **payload))[0], status)
        for missing, status in (("Origin", 403), ("X-CSRF-Token", 403), ("Cookie", 401)):
            partial = {key: value for key, value in headers.items() if key != missing}
            self.assertEqual((await self.call("POST", create, partial, **payload))[0], status)
        self.assertEqual((await self.call("POST", create, headers, **payload))[0], 200)
        statuses = [(await self.call("POST", "/api/email/code", json={"email": "x"}))[0] for _ in range(21)]
        self.assertEqual((statuses[0], statuses[-1]), (400, 429))

    async def test_two_accounts_are_isolated(self):
        one, two = self.headers(self.workspace, 1), self.headers(self.workspace, 2)
        for headers, actor in ((one, 1), (two, 2)):
            for path in ("/api/tasks", "/api/schedule"):
                rows = (await self.call("GET", path, headers))[1]["items"]
                self.assertTrue(rows and all(row["id"] // 100 == actor for row in rows))
            exported = (await self.call("GET", "/api/export", headers))[1]
            self.assertTrue(all(row["id"] // 100 == actor for rows in exported.values() for row in rows))
        for path in ("/api/tasks?space=2", "/api/export?account=2", "/api/workday?space=2"):
            self.assertEqual((await self.call("GET", path, one))[0], 400)
        before = self.workspace.items(2, "tasks")
        self.assertEqual((await self.call("PATCH", "/api/tasks/201", one, json={"title": "x", "version": 1}))[0], 404)
        self.assertEqual((await self.call("POST", "/api/workspace/delete", one, json={"id": 201, "version": 1}))[0], 404)
        self.assertEqual(self.workspace.items(2, "tasks"), before)

    async def test_stale_version_conflicts_and_schedule_has_one_editor(self):
        headers = self.headers(self.workspace)
        done = {"status": "Выполнено", "version": 1}
        self.assertEqual((await self.call("PATCH", "/api/tasks/101", headers, json=done))[1]["item"]["version"], 2)
        self.assertEqual((await self.call("PATCH", "/api/tasks/101", headers, json=done))[0], 409)
        # Workspace.edit() would bypass the rules for cancelled and past meetings.
        self.assertEqual((await self.call("PATCH", "/api/schedule/101", headers,
                                          json={"title": "x", "version": 1}))[0], 400)

    async def test_page_and_assets_are_served_with_policy(self):
        page = await self.client.get("/", headers={"Host": HOST})
        text = await page.text()
        self.assertEqual(page.status, 200)
        self.assertNotRegex(text, r"<script(?![^>]+src=)|\son[a-z]+=|style=\"")
        for path in re.findall(r'(?:src|href)="(/[^"#]+)"', text):
            response = await self.client.get(path, headers={"Host": HOST})
            await response.read()
            self.assertEqual(response.status, 200, path)
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        for script in saas_demo.ASSETS.glob("*.js"):
            self.assertNotRegex(script.read_text(encoding="utf-8"),
                                r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(|new Function")


class WriteAuthorityTests(WebCase):
    """The proof checked at the start of a request must still hold in the writing transaction."""

    async def asyncSetUp(self):
        calendar = SyntheticCalendarTransport(subject="synthetic-owner", calendar_id="synthetic-primary")
        self.provider = calendar
        self.tasks = SyntheticTasksTransport(lists=[{"id": "synthetic-inbox", "title": "Входящие"}])
        self.app = create_app(
            self.workspace, ORIGIN, deliver_code=lambda email, code: None,
            calendar_fixture={1: OwnedCalendar(calendar, subject="synthetic-owner", calendar_id="synthetic-primary",
                                               include_received=True)},
            tasks_fixture={1: ("synthetic-tasks", self.tasks)})
        self.client = await self.serve(self.app)

    def table(self):
        """One request for each mutating route that really writes to the database."""
        meeting = {"title": "Встреча", "starts_at": "2090-05-04T10:00", "ends_at": "2090-05-04T11:00",
                   "displayTimezone": "UTC"}
        event = demo_workflows.meeting(self.workspace, 1, meeting, display_timezone="UTC")
        contact = self.contact()
        demo_workflows.seed(self.workspace, 1)
        pending = next(row for row in demo_workflows.snapshot(self.workspace, 1)["tasks"] if row["source"] == "MYmeet")
        command = {"command": "Добавь задачу: Команда", "requestId": "00000000-0000-4000-8000-000000000001"}
        own = f"/api/contacts/{contact['id']}"
        workspace = "/api/workspace/"
        return [
            ("POST", workspace + "create", {"title": "Новая"}),
            ("POST", workspace + "edit", {"id": 101, "version": 1, "title": "Правка"}),
            ("POST", workspace + "status", {"id": 102, "version": 1, "status": "Выполнено"}),
            ("POST", workspace + "verify", {"id": pending["id"], "version": 1, "title": "Да", "assigner": "Я", "no_due": True}),
            ("POST", workspace + "delete", {"id": 103, "version": 1}),
            ("POST", workspace + "meeting", meeting),
            ("POST", workspace + "move_meeting", {"id": event, "version": 1, "starts_at": "2090-05-05T10:00",
                                                  "displayTimezone": "UTC"}),
            ("POST", workspace + "cancel_meeting", {"id": event, "version": 2, "confirmed": True}),
            ("PATCH", "/api/tasks/101", {"title": "Ещё правка", "version": 2}),
            ("POST", "/api/contacts", {"first_name": "Анна", "email": "anna@example.test"}),
            ("PATCH", own, {"version": contact["version"], "first_name": "Мария", "email": "olga@example.test",
                             "birth_day": contact["birth_day"], "birth_month": contact["birth_month"]}),
            ("POST", own + "/birthday-greeting", {"day": self.birthday, "greeted": True}),
            ("DELETE", own, {"version": contact["version"] + 1}),
            ("POST", "/api/preferences", {"browserTimezone": "Europe/Saratov"}),
            ("POST", "/api/calendar-settings", {"region": "Саратовская область"}),
            ("POST", "/api/assistant", {"portrait": "female", "name": "Зина"}),
            ("POST", "/api/assistant/command", command),
            ("POST", "/api/fixture/google-tasks", {"action": "refresh"}),
            ("POST", "/api/fixture/calendar/refresh", {"confirmed": True}),
            ("POST", "/api/logout", {}),
        ]

    def contact(self):
        from datetime import datetime, timezone
        import neuroday_contacts

        today = datetime.now(timezone.utc).date()
        self.birthday = today.isoformat()
        return neuroday_contacts.create_contact(self.workspace, 1, {
            "first_name": "Ольга", "email": "olga@example.test", "birth_day": today.day, "birth_month": today.month})

    @contextmanager
    def between_check_and_write(self, change):
        """Run change(db) after the early check of each request, before any of its transactions."""
        original = GuardedWorkspace.session

        def session(workspace, token):
            result = original(workspace, token)
            with self.workspace.connect(write=True) as db:
                change(db)
            return result

        with patch.object(GuardedWorkspace, "session", session):
            yield

    def test_every_mutating_route_and_action_is_tested(self):
        # Covered by the named tests below and by IntegrationRouteTests.
        # PATCH /api/schedule/{id} always answers 400: meetings change only through their card.
        separate = {"/api/schedule/{id}", "/api/email/code", "/api/email/verify", "/api/integrations/google-tasks/task",
                    *("/api/integrations/{provider}/" + action for action in ("connect", "check", "sync", "disconnect")),
                    *("/api/fixture/calendar/" + action for action in ("create", "update", "invite", "cancel"))}
        table = [(method, path) for method, path, _ in self.table()]
        for route in self.app.router.routes():
            if route.method in {"GET", "HEAD"}:
                continue
            canonical = route.resource.canonical
            pattern = route.resource.get_info().get("pattern")
            choices = re.search(r"\(\?P<(\w+)>([a-z_]+(?:\|[a-z_]+)*)\)", pattern.pattern) if pattern else None
            paths = ([canonical.replace("{" + choices[1] + "}", value) for value in choices[2].split("|")]
                     if choices else [canonical])
            for path in paths:
                if path not in separate:
                    concrete = re.compile(re.sub(r"\{[a-z_]+\}", "[0-9]+", path))
                    self.assertTrue(any(method == route.method and concrete.fullmatch(item) for method, item in table),
                                    (route.method, path))

    async def test_revoked_session_stops_provider_commands(self):
        """These change the provider, not only the database: nothing may be sent."""
        when = {"start": {"dateTime": "2090-01-05T10:00:00+00:00"}, "end": {"dateTime": "2090-01-05T10:30:00+00:00"}}
        base = "/api/fixture/calendar/"

        async def send(path, data, revoke=False):
            headers = self.headers(self.workspace)
            change = (lambda db: db.execute("DELETE FROM sessions")) if revoke else (lambda db: None)
            with self.between_check_and_write(change):
                response = await self.client.post(path, headers=headers, json=data)
            return response.status, await response.json()

        event = {}
        for action, fields in (("create", {"operationId": "0000000000000001", "title": "Встреча", **when}),
                               ("update", {"title": "Новая", **when}),
                               ("cancel", {}),
                               ("create", {"operationId": "0000000000000002", "title": "Вторая", **when}),
                               ("invite", {"addresses": ["guest@example.test"]})):
            with self.subTest(action=action):
                payload = {"confirmed": True, **fields, **({} if action == "create" else event)}
                before = repr(vars(self.provider))
                self.assertEqual((await send(base + action, payload, revoke=True))[0], 401)
                self.assertEqual(repr(vars(self.provider)), before)
                status, result = await send(base + action, payload)
                self.assertEqual(status, 200, result)
                self.assertNotEqual(repr(vars(self.provider)), before)
                event = result
        path = "/api/fixture/google-tasks"
        self.assertEqual((await send(path, {"action": "refresh"}))[0], 200)
        create = {"action": "create", "requestId": "00000000-0000-4000-8000-000000000001",
                  "listId": "synthetic-inbox", "title": "Задача"}
        before = repr(vars(self.tasks)), self.content()
        self.assertEqual((await send(path, create, revoke=True))[0], 401)
        self.assertEqual((repr(vars(self.tasks)), self.content()), before)
        status, result = await send(path, create)
        self.assertEqual(status, 200, result)

    async def test_revoked_session_stops_optional_fixture_routes(self):
        """Routes registered only with their own fixture; the voice ones store nothing."""
        from datetime import datetime, timedelta, timezone
        from neuroday_mymeet_projection import MymeetFixture

        soon = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=3)
        when = {"start": {"dateTime": soon.isoformat()}, "end": {"dateTime": (soon + timedelta(hours=1)).isoformat()}}
        calendar = OwnedCalendar(self.provider, subject="synthetic-owner", calendar_id="synthetic-primary",
                                 include_received=True)
        conference = MagicMock(return_value="https://telemost.yandex.ru/j/12345678901234")
        meetings = {}
        protocol = MagicMock(return_value={"tasks": []})
        voice = AsyncMock(return_value="Покажи задачи")
        app = create_app(self.workspace, ORIGIN, deliver_code=lambda email, code: None, voice_fixture=voice,
                         calendar_fixture={1: calendar}, telemost_fixture={1: conference},
                         mymeet_fixture={1: MymeetFixture("synthetic-owner", meetings, protocol)},
                         reminder_fixture_accounts=(1,))
        client = await self.serve(app)
        created = await client.post("/api/fixture/calendar/create", headers=self.headers(self.workspace), json={
            "confirmed": True, "operationId": "0000000000000003", "title": "Скоро", **when})
        self.assertEqual(created.status, 200)
        meetings["m1"] = {"id": "m1", "title": "Скоро", "startTime": int(soon.timestamp() * 1000),
                          "googleEventId": (await created.json())["eventId"]}
        with self.workspace.connect(write=True) as db:
            db.execute("INSERT INTO web_reminder_inbox VALUES ('receipt-1',1,'2026-12-07','job','text',0)")
        for path, data in (("/api/fixture/reminders", {"receipt": "receipt-1"}),
                           ("/api/fixture/calendar/telemost", {"confirmed": True}),
                           ("/api/fixture/mymeet/import", {"confirmed": True, "meetingId": "m1"}),
                           ("/api/fixture/voice", None)):
            with self.subTest(path=path):
                async def send():
                    headers = self.headers(self.workspace)
                    if data is not None:
                        return await client.post(path, headers=headers, json=data)
                    return await client.post(path, data=b"voice", headers={**headers, "Content-Type": "audio/ogg"})

                before = self.content(), repr(vars(self.provider))
                with self.between_check_and_write(lambda db: db.execute("DELETE FROM sessions")):
                    response = await send()
                self.assertEqual(response.status, 401, await response.text())
                self.assertEqual((self.content(), repr(vars(self.provider))), before)
                conference.assert_not_called() if path.endswith("telemost") else None
                response = await send()
                self.assertEqual(response.status, 200, await response.text())
                if data is not None:
                    self.assertNotEqual(self.content(), before[0])

    async def test_sign_in_seeds_only_for_a_live_session(self):
        inbox = {}
        client = await self.serve(create_app(self.workspace, ORIGIN, deliver_code=inbox.__setitem__))
        boundary = {"Host": HOST, "Origin": ORIGIN}
        email = "olga@neuroday.test"
        started = await (await client.post("/api/email/code", headers=boundary, json={"email": email})).json()
        with self.between_check_and_write(lambda db: db.execute("DELETE FROM sessions")):
            response = await client.post("/api/email/verify", headers=boundary, json={
                "email": email, "challenge": started["challenge"], "code": inbox[email]})
        self.assertEqual(response.status, 401)
        with self.workspace.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM demo_protocols").fetchone()[0], 0)

    def test_page_restarts_when_its_session_ends_or_changes(self):
        """No JavaScript runtime here: the behaviour itself is checked in a browser."""
        script = (saas_demo.ASSETS / "app.js").read_text(encoding="utf-8")
        for rule in ("if (response.status === 401 && state.csrf) return restartPage(true);",
                     'if (state.csrf && state.csrf !== (session.linked ? session.csrf : "")) return restartPage(true);',
                     "await restartPage(false);", "location.reload();"):
            self.assertEqual(script.count(rule), 1, rule)
        voice = (saas_demo.ASSETS / "voice.js").read_text(encoding="utf-8")
        self.assertEqual(voice.count("if (response.status === 401) return restartPage(true);"), 1)
        for name in ("app.js", "workflow.js", "contacts.js", "preferences.js", "admin.js", "voice.js", "entry.js"):
            source = (saas_demo.ASSETS / name).read_text(encoding="utf-8")
            self.assertEqual(source.count("fetch("), int(name == "app.js") + int(name == "voice.js"), name)

    def test_synthetic_stand_binds_its_test_address_or_refuses(self):
        def serve():
            with tempfile.TemporaryDirectory() as mailbox, patch.object(saas_demo.web, "run_app") as run, \
                    patch("saas_demo.ssl"), patch.object(sys, "argv", [
                        "saas_demo", "serve", "--db", str(self.workspace.path), "--cert", "c", "--key", "k",
                        "--test-mailbox", mailbox, "--synthetic-workflows"]):
                try:
                    saas_demo.main()
                finally:
                    self.assertEqual(run.call_count, 0 if conflict else 1)
            self.assertEqual(run.call_args.kwargs["host"], "127.0.0.1")

        conflict = False
        serve()
        with self.workspace.connect() as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT email, account FROM demo_otp_accounts")],
                             [("anna@neuroday.test", 1)])
        conflict = True
        with self.workspace.connect(write=True) as db:
            db.execute("UPDATE demo_otp_accounts SET account=2")
        with self.assertRaisesRegex(SystemExit, "новую тестовую базу"):
            serve()
        with self.workspace.connect(write=True) as db:
            db.execute("UPDATE demo_otp_accounts SET email='olga@neuroday.test', account=1")
        with self.assertRaisesRegex(SystemExit, "новую тестовую базу"):
            serve()

    async def test_head_never_runs_an_api_handler(self):
        headers = self.headers(self.workspace)
        before = self.content()
        for path in ("/api/session", "/api/workspace", "/api/export"):
            self.assertEqual((await self.client.head(path, headers=headers)).status, 405, path)
        self.assertEqual(self.content(), before)
        self.assertEqual((await self.client.head("/", headers=headers)).status, 200)

    async def test_page_of_one_account_never_reads_another(self):
        """Another tab replaced the shared cookie; this tab still sends its own proof."""
        first, second = self.headers(self.workspace, 1), self.headers(self.workspace, 2)
        mixed = {**second, "X-CSRF-Token": first["X-CSRF-Token"]}
        for path in ("/api/workspace", "/api/tasks", "/api/workday", "/api/export", "/api/calendar-settings"):
            self.assertEqual((await self.client.get(path, headers=mixed)).status, 401, path)
            self.assertEqual((await self.client.get(path, headers=second)).status, 200, path)
        # Requests that demand the proof say the same, so the page restarts instead of keeping its data.
        for method, path in (("GET", "/api/contacts"), ("POST", "/api/logout"), ("POST", "/api/workspace/create")):
            response = await self.client.request(method, path, headers=mixed, json={"title": "x"} if "create" in path else None)
            self.assertEqual(response.status, 401, path)
        self.assertEqual((await self.client.get("/api/workspace", headers=second)).status, 200)  # still signed in
        script = (saas_demo.ASSETS / "app.js").read_text(encoding="utf-8")
        self.assertIn('if (csrf || state.csrf && path !== "/api/session") headers["X-CSRF-Token"]', script)

    async def test_revoked_authority_stops_every_write(self):
        def generation(db):
            db.execute("UPDATE web_id_floor SET last=last+1 WHERE tbl='__generation'")

        changes = {
            "logout": (401, lambda db: db.execute("DELETE FROM sessions")),
            "expired": (401, lambda db: db.execute("UPDATE sessions SET expires=0")),
            "other account": (401, lambda db: db.execute("UPDATE sessions SET account=2")),
            "csrf": (403, lambda db: db.execute("UPDATE sessions SET csrf='replaced'")),
            "id generation": (503, generation),
        }
        with self.workspace.connect() as db:
            saved = db.execute("SELECT last FROM web_id_floor WHERE tbl='__generation'").fetchone()[0]
        for method, path, payload in self.table():
            for name, (status, change) in changes.items():
                with self.subTest(path=path, change=name):
                    headers = self.headers(self.workspace)
                    before = self.content()
                    with self.between_check_and_write(change):
                        response = await self.client.request(method, path, headers=headers, json=payload)
                    self.assertEqual(response.status, status, await response.text())
                    self.assertEqual(self.content(), before)
                    with self.workspace.connect(write=True) as db:
                        db.execute("UPDATE web_id_floor SET last=? WHERE tbl='__generation'", (saved,))
            # The same request with a live session does write: the refusals above are not vacuous.
            headers = self.headers(self.workspace)
            before = dump(self.workspace.path)
            response = await self.client.request(method, path, headers=headers, json=payload)
            self.assertEqual(response.status, 200, (path, await response.text()))
            self.assertNotEqual(dump(self.workspace.path), before, path)

    def content(self):
        """Everything except the session rows and the generation, which the test itself changes."""
        return [line for line in dump(self.workspace.path).splitlines()
                if not line.startswith('INSERT INTO "sessions"') and "__generation" not in line]

    async def test_authority_does_not_outlive_its_request(self):
        """aiohttp handles requests of one connection in one task and one context."""
        leaked = []
        original = GuardedWorkspace.request_scope

        @contextmanager
        def scope(workspace):
            with original(workspace):
                yield
            try:
                with workspace.connect(write=True):
                    leaked.append("write")
            except Rejected:
                leaked.append(None)

        with patch.object(GuardedWorkspace, "request_scope", scope):
            headers = self.headers(self.workspace)
            for method, path, data in (("POST", "/api/workspace/create", {"title": "Одна"}),
                                       ("GET", "/api/session", None), ("POST", "/api/email/code", {"email": "x"})):
                await self.client.request(method, path, headers=headers, json=data)
        self.assertEqual(leaked, [None] * 3)

    def test_guard_refuses_writes_without_authority_or_through_reads(self):
        guarded = GuardedWorkspace(self.workspace)
        token = self.headers(self.workspace)["Cookie"].split("=", 1)[1]
        with self.assertRaises(Rejected) as error:
            demo_workflows.task(guarded, 1, "create", {"title": "Без полномочий"})
        self.assertEqual(error.exception.status, 403)
        with self.assertRaises(Rejected), guarded.connect():
            pass  # a handler that forgot authenticate() cannot even read
        with guarded.request_scope():
            guarded.authorize_session(token, 1, None, writable=False)
            with self.assertRaises(sqlite3.OperationalError), guarded.connect() as db:
                db.execute("DELETE FROM tasks")
            with self.assertRaises(Rejected):
                demo_workflows.task(guarded, 1, "create", {"title": "Чтение"})
        other = GuardedWorkspace(self.workspace)
        with guarded.system_scope(), self.assertRaises(Rejected):
            demo_workflows.task(other, 1, "create", {"title": "Чужие полномочия"})
        with self.assertRaises(ValueError), guarded.connect(create=True):
            pass
        bare = self.private()
        with bare.connect(write=True) as db:
            db.execute("DELETE FROM web_id_floor")
        with self.assertRaises(ValueError):
            GuardedWorkspace(bare)


class WorkerTests(WebCase):
    async def test_worker_retries_failures_but_stops_after_a_new_generation(self):
        calls = []

        def deliver(workspace, account, job, *, now):
            calls.append(job)
            if len(calls) == 1:
                raise Rejected(400, "one job is skipped")
            if len(calls) == 2:
                raise RuntimeError("private detail")
            if len(calls) == 3:
                with self.workspace.connect(write=True) as db:
                    db.execute("UPDATE web_id_floor SET last=last+1 WHERE tbl='__generation'")
            with workspace.connect(write=True) as db:  # refused once the ids may have moved
                db.execute("INSERT INTO web_reminder_inbox VALUES (?,1,'2026-12-07',?,'text',0)", (str(len(calls)), job))

        with patch("saas_demo.neuroday_daily_notifications.deliver_inbox", deliver), \
                patch("saas_demo.WORKER_RETRY", 0), self.assertLogs("saas_demo", "ERROR") as logs:
            client = await self.serve(create_app(self.workspace, ORIGIN, deliver_code=lambda email, code: None,
                                                 reminder_fixture_accounts=(1,)))
            for _ in range(20):
                await asyncio.sleep(0)
            await client.close()
        self.assertEqual(len(calls), 3)
        self.assertIn("stopped until restart", logs.output[-1])
        self.assertNotIn("private detail", "".join(logs.output))
        with self.workspace.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM web_reminder_inbox").fetchone()[0], 0)


class IntegrationRouteTests(WebCase):
    PROVIDER = "google-calendar"

    def setUp(self):
        super().setUp()
        self.workspace = self.private()
        self.google = FakeGoogle()
        self.env = {**APPROVED, "NEURODAY_GOOGLE_OIDC_APPROVED": "1",
                    "NEURODAY_GOOGLE_CLIENT_ID": "synthetic-client",
                    "NEURODAY_GOOGLE_CLIENT_SECRET": "synthetic-secret",
                    "NEURODAY_INTEGRATIONS_KEY": Fernet.generate_key().decode(),
                    "NEURODAY_GOOGLE_CALENDAR_ACCOUNTS": str(FIRST),
                    "NEURODAY_GOOGLE_CALENDAR_EMAIL": "tasks@example.test"}

    async def start(self, **env):
        with patch.dict(os.environ, {**self.env, **env}, clear=True):
            return await self.serve(create_app(self.workspace, PREVIEW, private_preview=True,
                                               integration_transport=self.google))

    async def test_routes_fail_closed_and_validate_csrf(self):
        client = await self.start(NEURODAY_GOOGLE_OIDC_APPROVED="0")
        path = "/api/integrations"
        headers = self.headers(self.workspace, origin=PREVIEW)
        anonymous = {key: headers[key] for key in ("Host", "Origin")}
        self.assertEqual((await client.get(path, headers=anonymous)).status, 401)
        for proof, status in (({}, 403), ({"X-CSRF-Token": "stale-tab"}, 401)):
            partial = {**{key: headers[key] for key in ("Host", "Origin", "Cookie")}, **proof}
            self.assertEqual((await client.get(path, headers=partial)).status, status)
            self.assertEqual((await client.post(path + "/google-calendar/connect", headers=partial)).status, status)
        for provider, status in (("google-calendar", 503), ("telegram", 503), ("speechkit", 404)):
            self.assertEqual((await client.post(f"{path}/{provider}/connect", headers=headers)).status, status)
        self.assertEqual(self.google.calls, [])

    async def test_allowlist_applies_without_the_read_approval(self):
        client = await self.start()
        connect = f"/api/integrations/{self.PROVIDER}/connect"
        self.assertEqual((await client.post(connect, headers=self.headers(self.workspace, SECOND, PREVIEW))).status, 503)
        self.assertEqual((await client.post("/api/integrations/google-tasks/connect",
                                            headers=self.headers(self.workspace, FIRST, PREVIEW))).status, 503)
        self.assertEqual((await client.post(connect, headers=self.headers(self.workspace, FIRST, PREVIEW))).status, 200)

    async def connect(self, client):
        headers = self.headers(self.workspace, origin=PREVIEW)
        response = await client.post(f"/api/integrations/{self.PROVIDER}/connect", headers=headers)
        self.assertEqual(response.status, 200)
        proof = response.cookies[CALLBACK_COOKIES[self.PROVIDER]]
        self.assertEqual((proof["path"], proof["samesite"]), ("/", "Lax"))
        self.assertTrue(proof["secure"] and proof["httponly"])
        query = parse_qs(urlsplit((await response.json())["url"]).query)
        self.assertEqual(query["redirect_uri"], [PREVIEW + CALLBACK])
        return headers, proof.value, {"state": query["state"][0], "code": "synthetic-code"}

    async def finish(self, client, cookies, query):
        response = await client.get(CALLBACK, headers={"Host": DOMAIN, "Cookie": cookies}, params=query,
                                    allow_redirects=False)
        self.assertEqual(response.status, 303)
        return response.headers["Location"].rpartition("=")[2]

    def connections(self):
        with self.workspace.connect() as db:
            return db.execute("SELECT COUNT(*) FROM web_google_connections").fetchone()[0]

    async def test_callback_requires_browser_cookie_and_the_starting_session(self):
        client = await self.start()
        with patch.object(self.google, "scope", create=True):
            _, proof, query = await self.connect(client)
            cookie = f"{CALLBACK_COOKIES[self.PROVIDER]}={proof}"
            self.assertEqual(await self.finish(client, "a=b", query), "failed")
            other = self.headers(self.workspace, SECOND, PREVIEW)["Cookie"]
            self.assertEqual(await self.finish(client, cookie + "; " + other, query), "failed")
            self.assertFalse(self.google.calls)
        self.assertEqual(self.connections(), 0)

    async def test_revoked_session_stops_connect_disconnect_and_callback(self):
        client = await self.start()
        original = GuardedWorkspace.session

        def revoked(workspace, token):
            result = original(workspace, token)
            with self.workspace.connect(write=True) as db:
                db.execute("DELETE FROM sessions")
            return result

        for action in ("connect", "disconnect"):
            with patch.object(GuardedWorkspace, "session", revoked):
                response = await client.post(f"/api/integrations/{self.PROVIDER}/{action}",
                                             headers=self.headers(self.workspace, origin=PREVIEW))
            self.assertEqual(response.status, 401)
        with self.workspace.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM web_google_state").fetchone()[0], 0)
        _, proof, query = await self.connect(client)
        with self.workspace.connect(write=True) as db:
            db.execute("DELETE FROM sessions")
        self.assertEqual(await self.finish(client, f"{CALLBACK_COOKIES[self.PROVIDER]}={proof}", query), "failed")
        self.assertEqual(self.connections(), 0)

    async def test_revocation_during_provider_calls_writes_nothing(self):
        """check, sync and a Google Tasks write: the session ends while Google is answering."""
        tasks = "google-tasks"
        self.PROVIDER = tasks
        scope = "https://www.googleapis.com/auth/tasks"
        self.google.scope = f"openid email {scope}"
        client = await self.start(NEURODAY_GOOGLE_TASKS_SYNC_APPROVED="1", NEURODAY_GOOGLE_TASKS_ACCOUNTS=str(FIRST),
                                  NEURODAY_GOOGLE_TASKS_EMAIL="tasks@example.test",
                                  NEURODAY_GOOGLE_TASKS_WRITE_LISTS="inbox",
                                  NEURODAY_GOOGLE_TASKS_WRITE_APPROVED="1")
        _, proof, query = await self.connect(client)
        self.assertEqual(await self.finish(client, f"{CALLBACK_COOKIES[tasks]}={proof}", query), "connected")

        async def feed(endpoint, **_kwargs):
            if endpoint.endswith("/lists"):
                return {"items": [{"id": "inbox", "title": "Входящие"}]}
            return {"items": [{"id": "item", "title": "Задача", "status": "needsAction",
                               "updated": "2026-12-01T10:00:00Z"}]}

        self.google.request = feed
        exchange = self.google.exchange

        async def revoked(fields):
            with self.workspace.connect(write=True) as db:
                db.execute("DELETE FROM sessions")
            return await exchange(fields)

        create = {"action": "create", "requestId": "00000000-0000-4000-8000-000000000001",
                  "listId": "inbox", "title": "Новая"}
        base = "/api/integrations/google-tasks/"
        sent = AsyncMock(side_effect=AssertionError("nothing may reach Google"))
        with patch("neuroday_tasks_sync.TasksMutationTransport._send", sent):
            for path, data in ((base + "check", None), (base + "sync", None), (base + "task", create)):
                headers = self.headers(self.workspace, origin=PREVIEW)
                before = [line for line in dump(self.workspace.path).splitlines() if '"sessions"' not in line]
                self.google.exchange = revoked
                response = await client.post(path, headers=headers, json=data)
                self.assertEqual(response.status, 401, (path, await response.text()))
                self.assertEqual([line for line in dump(self.workspace.path).splitlines() if '"sessions"' not in line],
                                 before, path)
        sent.assert_not_called()
        self.google.exchange = exchange
        response = await client.post(base + "sync", headers=self.headers(self.workspace, origin=PREVIEW))
        self.assertEqual(response.status, 200)
        with self.workspace.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks WHERE title='Задача'").fetchone()[0], 1)

    async def test_event_details_record_a_revoked_google_access(self):
        client = await self.start(NEURODAY_GOOGLE_CALENDAR_READ_APPROVED="1")
        self.google.scope = "openid email https://www.googleapis.com/auth/calendar.events.owned.readonly"
        with patch.object(self.google, "on_check", None):
            _, proof, query = await self.connect(client)
            self.assertEqual(await self.finish(client, f"{CALLBACK_COOKIES[self.PROVIDER]}={proof}", query), "connected")
        self.google.error = Rejected(409, "Google отозвал доступ.")
        headers = self.headers(self.workspace, origin=PREVIEW)
        path = "/api/workspace/google_calendar_event?id=google-calendar:" + "0" * 64
        with patch("neuroday_integrations.neuroday_calendar_projection.provider_event_id", return_value="event"):
            unproven = {key: value for key, value in headers.items() if key != "X-CSRF-Token"}
            self.assertEqual((await client.get(path, headers=unproven)).status, 403)
            self.assertEqual((await client.get(path, headers=headers)).status, 409)
        listed = await (await client.get("/api/integrations", headers=headers)).json()
        self.assertEqual(listed["integrations"][0]["status"], "reauth_required")


class ClosedAccessTests(WebCase):
    async def test_closing_access_ends_every_session_of_the_account_at_once(self):
        private = self.private()
        with patch.dict(os.environ, APPROVED, clear=True):
            client = await self.serve(create_app(private, PREVIEW, private_preview=True))
        phone, laptop = (self.headers(private, FIRST, PREVIEW) for _ in range(2))
        other = self.headers(private, SECOND, PREVIEW)
        self.assertEqual((await client.get("/api/workspace", headers=phone)).status, 200)
        private.close_access(FIRST)
        for headers in (phone, laptop):
            self.assertEqual((await client.get("/api/workspace", headers=headers)).status, 401)
            created = await client.post("/api/workspace/create", headers=headers, json={"title": "Поздно"})
            self.assertEqual(created.status, 401)
            session = await (await client.get("/api/session", headers=headers)).json()
            self.assertFalse(session["linked"])
        self.assertEqual((await client.get("/api/workspace", headers=other)).status, 200)
        private.open_access(FIRST)
        self.assertEqual((await client.get("/api/workspace", headers=phone)).status, 401)

    async def test_access_closed_between_the_check_and_the_write_stops_the_write(self):
        private = self.private()
        with patch.dict(os.environ, APPROVED, clear=True):
            client = await self.serve(create_app(private, PREVIEW, private_preview=True))
        headers = self.headers(private, FIRST, PREVIEW)
        before = private.items(FIRST, "tasks")
        original = GuardedWorkspace.session

        def session(workspace, token):
            result = original(workspace, token)
            private.close_access(FIRST)
            return result

        with patch.object(GuardedWorkspace, "session", session):
            late = await client.post("/api/workspace/create", headers=headers, json={"title": "Поздно"})
        self.assertEqual(late.status, 401)
        private.open_access(FIRST)
        self.assertEqual(private.items(FIRST, "tasks"), before)


class PreviewFeatureTests(WebCase):
    async def test_voice_and_analytics_require_independent_account_approval(self):
        private = self.private()
        voice = AsyncMock(return_value="Покажи задачи")
        env = {**APPROVED, "NEURODAY_SPEECHKIT_APPROVED": "1", "NEURODAY_SPEECHKIT_ACCOUNTS": str(FIRST),
               "NEURODAY_SPEECHKIT_API_KEY": "synthetic-only-credential",
               "NEURODAY_ANALYTICS_APPROVED": "1", "NEURODAY_ANALYTICS_ACCOUNTS": str(SECOND)}
        with patch.dict(os.environ, env, clear=True), patch("saas_demo.SpeechKit", return_value=voice):
            client = await self.serve(create_app(private, PREVIEW, private_preview=True))
        for account in (FIRST, SECOND):
            headers = self.headers(private, account, PREVIEW)
            session = await (await client.get("/api/session", headers=headers)).json()
            self.assertEqual(bool(session.get("voicePcm")), account == FIRST)
            self.assertEqual(bool(session.get("adminAnalytics")), account == SECOND)
            report = await client.get("/api/admin/analytics?days=7", headers=headers)
            self.assertEqual(report.status, 200 if account == SECOND else 403)
            if account == SECOND:
                self.assertEqual((await report.json())["activeAccounts"], 1)
            pcm = b"\x00" * 16000
            denied = await client.post("/api/assistant/voice", data=pcm, headers={
                key: value for key, value in headers.items() if key != "X-CSRF-Token"})
            self.assertEqual(denied.status, 403)
            result = await client.post("/api/assistant/voice", headers=headers, data=pcm)
            self.assertEqual(result.status, 200 if account == FIRST else 403)
            if account == FIRST:
                self.assertEqual((await result.json())["transcript"], "Покажи задачи")
                self.assertEqual((await client.post("/api/assistant/voice", headers=headers, data=pcm)).status, 429)
        voice.assert_awaited_once()

    async def test_calendar_region_survives_a_new_session_and_stays_private(self):
        private = self.private()
        with patch.dict(os.environ, APPROVED, clear=True):
            client = await self.serve(create_app(private, PREVIEW, private_preview=True))
        saved = await client.post("/api/calendar-settings", headers=self.headers(private, FIRST, PREVIEW),
                                  json={"region": "Саратовская область"})
        self.assertEqual(saved.status, 200)
        for account, label in ((FIRST, "Радоница"), (SECOND, "Рабочий день")):
            result = await client.get("/api/production-calendar?start=2027-05-11&days=1",
                                      headers=self.headers(private, account, PREVIEW))
            self.assertEqual((await result.json())["days"][0]["label"], label)

    async def test_speechkit_uses_fixed_endpoint_and_bounds_response(self):
        from neuroday_speechkit import ENDPOINT, SpeechKit

        async def chunks(value):
            yield value

        client = MagicMock()
        response = MagicMock(status=200)
        client.post.return_value.__aenter__.return_value = response
        response.content.iter_chunked.return_value = chunks(b'{"result":"hello"}')
        transcribe = SpeechKit("synthetic-only-credential")
        with patch("neuroday_speechkit.ClientSession") as factory:
            factory.return_value.__aenter__.return_value = client
            self.assertEqual(await transcribe(b"\x00\x00"), "hello")
            args, kwargs = client.post.call_args
            self.assertEqual(args, (ENDPOINT,))
            self.assertFalse(kwargs["allow_redirects"])
            self.assertFalse(factory.call_args.kwargs["trust_env"])
            response.content.iter_chunked.return_value = chunks(b"a" * 8193)
            with self.assertRaises(Rejected) as error:
                await transcribe(b"\x00\x00")
            self.assertEqual(error.exception.status, 502)


if __name__ == "__main__":
    unittest.main()
