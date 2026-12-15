from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from demo_core import Rejected, Workspace
import demo_workflows
import neuroday_preferences
from neuroday_commands import execute
from saas_demo import demo_telegram


class SharedCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Workspace(Path(directory.name) / "workspace.sqlite")
        self.workspace.initialize()
        demo_workflows.prepare(self.workspace)
        neuroday_preferences.prepare(self.workspace)

    def test_find_slots_uses_display_zone_and_merges_busy_intervals(self):
        rows = [
            {"canonical_start": "2026-12-15T06:00:00Z", "canonical_end": "2026-12-15T07:00:00Z"},
            {"starts_at": "2026-12-15T10:30", "ends_at": "2026-12-15T11:00"},
            {"all_day": True, "canonical_start": "2026-12-14", "canonical_end": "2026-12-15"},
        ]
        observed = []

        def slots_reader(day):
            observed.append(day.isoformat())
            return rows

        kwargs = {"now": datetime(2026, 12, 14, 18, tzinfo=timezone.utc),
                  "display_timezone": "Europe/Saratov", "slot_reader": slots_reader,
                  "business_hours": ("09:00", "12:00")}
        message = execute(self.workspace, 1, "Свободные слоты на завтра", **kwargs)["message"]
        self.assertEqual(observed, ["2026-12-15"])
        self.assertIn("09:00–10:00", message)
        self.assertIn("11:00–12:00", message)
        rows.append({"starts_at": "2026-12-15T08:30"})
        self.assertIn("без окончания", execute(self.workspace, 1, "Свободные слоты на завтра", **kwargs)["message"])

    async def test_meeting_replay_is_shared_between_telegram_and_web(self):
        request_id = "00000000-0000-4000-8000-000000000001"
        command = "Добавь встречу: Встреча нейросекретаря; 2027-01-05 10:00; 10:30"
        from_telegram = await demo_telegram(self.workspace, 1, f"/assistant_fixture {request_id} {command}")
        result = execute(self.workspace, 1, command, request_id)
        self.assertEqual(json.loads(from_telegram), result)
        self.assertIn("Приглашения не отправлены", result["message"])
        owned = demo_workflows.snapshot(self.workspace, 1)["schedule"]
        foreign = demo_workflows.snapshot(self.workspace, 2)["schedule"]
        self.assertEqual(sum(row["id"] == result["meeting"] for row in owned), 1)
        self.assertFalse(any(row["id"] == result["meeting"] for row in foreign))
        with self.assertRaises(Rejected):
            execute(self.workspace, 1, command.replace("10:30", "11:30"), request_id)

    def test_schedule_date_uses_account_zone_without_mutating_events(self):
        before = demo_workflows.snapshot(self.workspace, 1)
        instant = datetime(2026, 12, 5, 15, tzinfo=timezone.utc)
        self.assertIn("2026-12-05", execute(self.workspace, 1, "Покажи расписание", now=instant)["message"])
        neuroday_preferences.save(self.workspace, 1, {
            "name": "Анна", "timezoneMode": "manual", "timezone": "Asia/Anadyr", "revision": 0,
            "workStart": "09:00", "workEnd": "18:00",
        }, "synthetic-session")
        self.assertIn("2026-12-06", execute(self.workspace, 1, "Покажи расписание", now=instant)["message"])
        self.assertEqual(demo_workflows.snapshot(self.workspace, 1), before)

    def test_injected_web_reader_counts_only_the_requested_data(self):
        calls = []

        def reader(kind):
            calls.append(kind)
            return [{"status": "В работе"}, {"status": "В работе"}, {"status": "Выполнено"}]

        before = demo_workflows.snapshot(self.workspace, 1)
        result = execute(self.workspace, 1, "Покажи задачи", workspace_reader=reader)
        self.assertEqual(result["message"], "Задач в работе: 2.")
        self.assertEqual(calls, ["tasks"])
        self.assertEqual(demo_workflows.snapshot(self.workspace, 1), before)
        request_id = "00000000-0000-4000-8000-000000000002"
        execute(self.workspace, 1, "Добавь задачу: Локальная", request_id, workspace_reader=reader)
        self.assertEqual(calls, ["tasks"])

    def test_injected_schedule_uses_canonical_all_day_and_overnight_bounds(self):
        calls = []
        rows = [
            {"canonical_start": "2027-03-27T22:30:00Z", "canonical_end": "2027-03-27T23:15:00Z",
             "starts_at": "2027-03-26T23:30", "ends_at": "2027-03-26T23:45"},
            {"canonical_start": "2027-03-27T22:10:00Z", "canonical_end": "2027-03-27T23:00:00Z"},
            {"canonical_start": "2027-03-28T22:00:00Z", "canonical_end": "2027-03-28T23:00:00Z"},
            {"canonical_start": "2027-03-27", "canonical_end": "2027-03-29", "all_day": True},
            {"canonical_start": "2027-03-27", "canonical_end": "2027-03-28", "all_day": True},
            {"starts_at": "2027-03-27T23:30", "ends_at": "2027-03-28T00:15"},
            {"starts_at": "2027-03-28T16:00"},
        ]

        def reader(kind):
            calls.append(kind)
            return rows

        now = datetime(2027, 3, 28, 12, tzinfo=timezone.utc)
        result = execute(self.workspace, 1, "Расписание на сегодня", now=now,
                         display_timezone="Europe/Paris", workspace_reader=reader)
        self.assertEqual(result["message"], "Встреч на 2027-03-28: 4.")
        self.assertEqual(calls, ["schedule"])

    async def test_fixture_web_link_runs_commands_in_selected_workspace(self):
        from aiohttp.test_utils import TestClient, TestServer
        from saas_demo import COOKIE, create_app

        fixture = Workspace(self.workspace.path.with_name("linked.sqlite"))
        fixture.initialize(allow_fixtures=True)
        origin = "https://preview.example.test"
        app = create_app(fixture, origin, deliver_code=lambda email, code: None)
        with fixture.connect(write=True) as db:
            session = fixture.issue_session(db, 2)
        _, csrf, _ = fixture.session(session)
        headers = {"Host": "preview.example.test", "Origin": origin,
                   "Cookie": f"{COOKIE}={session}", "X-CSRF-Token": csrf}
        base = "/api/fixture/telegram-link"
        async with TestClient(TestServer(app)) as client:
            response = await client.post(base + "/start", headers=headers)
            self.assertEqual(response.status, 200)
            code = (await response.json())["code"]
            await demo_telegram(fixture, 1, "/telegram_confirm " + code)
            response = await client.post(base + "/finish", headers=headers, json={"actor": "1"})
            self.assertEqual(response.status, 200)
            self.assertEqual((await response.json())["status"], "connected")
            request = "/linked_assistant 00000000-0000-4000-8000-000000000001 Добавь задачу: Общая задача"
            created = json.loads(await demo_telegram(fixture, 1, request))["created"]
            response = await client.get("/api/workspace", headers=headers)
            self.assertTrue(any(row["id"] == created for row in (await response.json())["tasks"]))
            self.assertFalse(any(row["id"] == created for row in demo_workflows.snapshot(fixture, 1)["tasks"]))
            forward = "/linked_forward 42 Пересланная задача"
            forwarded = json.loads(await demo_telegram(fixture, 1, forward))
            replay = json.loads(await demo_telegram(fixture, 1, forward))
            self.assertTrue(forwarded["created"])
            self.assertEqual(replay, {"id": forwarded["id"], "created": False})
            response = await client.get("/api/workspace", headers=headers)
            self.assertTrue(any(row["id"] == forwarded["id"] and row["source"] == "Telegram"
                                for row in (await response.json())["tasks"]))
            self.assertFalse(any(row["id"] == forwarded["id"]
                                 for row in demo_workflows.snapshot(fixture, 1)["tasks"]))
            from neuroday_telegram_link import assert_binding, resolve_binding
            account, stale = resolve_binding(fixture, bot_id=1, sender=1, private_chat=1)
            await client.post(base + "/disconnect", headers=headers)
            with self.assertRaises(Rejected):
                await demo_telegram(fixture, 1, request)
            with self.assertRaises(Rejected):
                await demo_telegram(fixture, 1, forward)
            response = await client.post(base + "/start", headers=headers)
            await demo_telegram(fixture, 1, "/telegram_confirm " + (await response.json())["code"])
            await client.post(base + "/finish", headers=headers, json={"actor": "1"})
            with fixture.connect() as db, self.assertRaises(Rejected):
                assert_binding(db, account, bot_id=1, sender=1, private_chat=1, generation=stale)

    async def test_voice_recognition_requires_fixture_and_does_not_execute_transcript(self):
        from aiohttp.test_utils import TestClient, TestServer
        from saas_demo import COOKIE, create_app

        fixture = Workspace(self.workspace.path.with_name("voice.sqlite"))
        fixture.initialize(allow_fixtures=True)
        origin = "https://preview.example.test"
        calls = []

        async def transcribe(data, content_type):
            calls.append((data, content_type))
            return "Добавь задачу: Голос"

        with self.assertRaises(Rejected):
            create_app(self.workspace, origin, deliver_code=lambda email, code: None, voice_fixture=transcribe)
        app = create_app(fixture, origin, deliver_code=lambda email, code: None, voice_fixture=transcribe)
        with fixture.connect(write=True) as db:
            session = fixture.issue_session(db, 1)
        _, csrf, _ = fixture.session(session)
        headers = {"Host": "preview.example.test", "Origin": origin,
                   "Cookie": f"{COOKIE}={session}", "Content-Type": "audio/ogg"}
        endpoint = "/api/fixture/voice"
        async with TestClient(TestServer(app)) as client:
            response = await client.post(endpoint, headers=headers, data=b"synthetic-ogg")
            self.assertEqual(response.status, 403)
            headers["X-CSRF-Token"] = csrf
            response = await client.post(endpoint, headers=headers, data=b"synthetic-ogg")
            self.assertEqual(response.status, 200)
            self.assertEqual((await response.json())["transcript"], "Добавь задачу: Голос")
            response = await client.post(endpoint, headers={**headers, "Content-Type": "audio/mp4"},
                                         data=b"synthetic-mp4")
            self.assertEqual(response.status, 200)
            self.assertEqual(calls, [(b"synthetic-ogg", "audio/ogg"), (b"synthetic-mp4", "audio/mp4")])
            self.assertFalse(any(row["title"] == "Голос" for row in demo_workflows.snapshot(fixture, 1)["tasks"]))

    async def test_authenticated_web_reads_only_bound_calendar_projection(self):
        from aiohttp.test_utils import TestClient, TestServer
        from neuroday_google_calendar import OwnedCalendar
        from saas_demo import COOKIE, create_app
        from test_neuroday_google_calendar import CalendarFixture, event

        fixture = Workspace(self.workspace.path.with_name("calendar.sqlite"))
        fixture.initialize(allow_fixtures=True)
        origin = "https://preview.example.test"
        transport = CalendarFixture()
        subject, calendar_id, _ = transport.identity
        adapter = OwnedCalendar(transport, subject=subject, calendar_id=calendar_id)
        transport.pages[(None, None)] = {"items": [event("projected")], "nextSyncToken": "first"}
        app = create_app(fixture, origin, deliver_code=lambda email, code: None, calendar_fixture={1: adapter})
        with fixture.connect(write=True) as db:
            sessions = [fixture.issue_session(db, index) for index in (1, 2)]
        async with TestClient(TestServer(app)) as client:
            for index, session in enumerate(sessions):
                headers = {"Host": "preview.example.test", "Cookie": f"{COOKIE}={session}"}
                headers.update({"Origin": origin, "X-CSRF-Token": fixture.session(session)[1]})
                response = await client.post("/api/fixture/calendar/refresh", headers=headers,
                                             json={"confirmed": True})
                self.assertEqual(response.status, 200 if index == 0 else 403)
                response = await client.get("/api/workspace", headers=headers)
                schedule = (await response.json())["schedule"]
                projected = [row for row in schedule if row.get("source") == "Google Calendar"]
                self.assertEqual(len(projected), 1 if index == 0 else 0)
                if projected:
                    self.assertTrue(projected[0]["read_only"])
                    self.assertTrue(projected[0]["canonical_start"].endswith("+00:00"))

    async def test_admin_fixture_analytics_exposes_aggregate_only(self):
        from aiohttp.test_utils import TestClient, TestServer
        from neuroday_analytics import record
        from saas_demo import COOKIE, create_app

        fixture = Workspace(self.workspace.path.with_name("analytics.sqlite"))
        fixture.initialize(allow_fixtures=True)
        origin = "https://preview.example.test"
        with self.assertRaises(Rejected):
            create_app(self.workspace, origin, deliver_code=lambda email, code: None, admin_fixture_accounts={1})
        app = create_app(fixture, origin, deliver_code=lambda email, code: None, admin_fixture_accounts={1})
        with fixture.connect(write=True) as db:
            sessions = [fixture.issue_session(db, index) for index in (1, 2)]
        record(fixture, 2, "user_active")
        record(fixture, 2, "first_value")
        record(fixture, 2, "first_value")
        async with TestClient(TestServer(app)) as client:
            for index, token in enumerate(sessions):
                headers = {"Host": "preview.example.test", "Cookie": f"{COOKIE}={token}",
                           "X-CSRF-Token": fixture.session(token)[1]}
                response = await client.get("/api/fixture/admin/analytics?days=7", headers=headers)
                self.assertEqual(response.status, 200 if index == 0 else 403)
                if index == 0:
                    result = await response.json()
                    self.assertEqual(result["registeredAccounts"], 0)
                    self.assertEqual(result["activeAccounts"], 1)
                    self.assertEqual(result["firstValue"], 1)
                    self.assertEqual(result["features"], {"tasks_used": 0, "calendar_used": 0})
                    point, = result["activity"]
                    self.assertEqual(point["accounts"], 1)
                    self.assertEqual(set(point), {"day", "accounts"})
                    fixture.email_auth("registered@example.test", "synthetic-password", register=True)
                    updated = await client.get("/api/fixture/admin/analytics?days=7", headers=headers)
                    self.assertEqual((await updated.json())["registeredAccounts"], 1)
                    mutation = {**headers, "Origin": origin}
                    rejected = await client.post("/api/workspace/create", headers=mutation, json={"title": ""})
                    self.assertEqual(rejected.status, 400)
                    created = await client.post("/api/workspace/create", headers=mutation,
                                                json={"title": "Synthetic analytics task"})
                    self.assertEqual(created.status, 200)
                    updated = await client.get("/api/fixture/admin/analytics?days=7", headers=headers)
                    metrics = await updated.json()
                    self.assertEqual(metrics["features"]["tasks_used"], 1)
                    self.assertEqual(metrics["firstValue"], 2)


    async def test_fixture_reminders_require_account_csrf_and_marked_workspace(self):
        from aiohttp.test_utils import TestClient, TestServer
        from neuroday_daily_notifications import deliver_inbox
        from saas_demo import COOKIE, create_app

        origin = "https://preview.example.test"
        with self.assertRaises(Rejected):
            create_app(self.workspace, origin, deliver_code=lambda email, code: None, reminder_fixture_accounts=(1,))
        fixture = Workspace(self.workspace.path.with_name("reminders.sqlite"))
        fixture.initialize(allow_fixtures=True)
        app = create_app(fixture, origin, deliver_code=lambda email, code: None, reminder_fixture_accounts=(1,))
        deliver_inbox(fixture, 1, "morning", now=datetime(2026, 12, 7, 9, tzinfo=timezone.utc))
        with fixture.connect(write=True) as db:
            tokens = [fixture.issue_session(db, account) for account in (1, 2)]
        headers = [{"Host": "preview.example.test", "Origin": origin, "Cookie": f"{COOKIE}={token}"}
                   for token in tokens]
        endpoint = "/api/fixture/reminders"
        async with TestClient(TestServer(app)) as client:
            response = await client.get(endpoint, headers=headers[0])
            self.assertEqual(response.status, 200)
            notice = next(item for item in (await response.json())["items"] if item["day"] == "2026-12-07")
            denied = await client.get(endpoint, headers=headers[1])
            self.assertEqual(denied.status, 403)
            payload = {"receipt": notice["receipt"]}
            denied = await client.post(endpoint, headers=headers[0], json=payload)
            self.assertEqual(denied.status, 403)
            accepted = await client.post(endpoint, headers={
                **headers[0], "X-CSRF-Token": fixture.session(tokens[0])[1]
            }, json=payload)
            self.assertEqual(accepted.status, 200)
            self.assertNotIn(notice, (await accepted.json())["items"])

    async def test_fixture_calendar_commands_require_confirmation_and_account_binding(self):
        from aiohttp.test_utils import TestClient, TestServer
        from neuroday_google_calendar import OwnedCalendar
        from saas_demo import COOKIE, create_app
        from test_neuroday_google_calendar import CalendarFixture

        fixture = Workspace(self.workspace.path.with_name("calendar-commands.sqlite"))
        fixture.initialize(allow_fixtures=True)
        origin = "https://preview.example.test"
        transport = CalendarFixture()
        transport.fixture_notifications = True
        subject, calendar_id, _ = transport.identity
        adapter = OwnedCalendar(transport, subject=subject, calendar_id=calendar_id)
        app = create_app(fixture, origin, deliver_code=lambda email, code: None, calendar_fixture={1: adapter})
        with fixture.connect(write=True) as db:
            session = fixture.issue_session(db, 1)
        headers = {"Host": "preview.example.test", "Origin": origin,
                   "Cookie": f"{COOKIE}={session}", "X-CSRF-Token": fixture.session(session)[1]}
        base = "/api/fixture/calendar/"
        data = {"confirmed": True, "operationId": "0000000000000001", "title": "Synthetic",
                "start": {"dateTime": "2027-01-05T10:00:00+03:00"},
                "end": {"dateTime": "2027-01-05T10:30:00+03:00"}}
        async with TestClient(TestServer(app)) as client:
            response = await client.post(base + "create", headers=headers, json={**data, "confirmed": False})
            self.assertEqual(response.status, 400)
            self.assertFalse(transport.writes)
            created = await client.post(base + "create", headers=headers, json=data)
            repeated = await client.post(base + "create", headers=headers, json=data)
            self.assertEqual(created.status, 200)
            result = await created.json()
            self.assertEqual(await repeated.json(), result)
            changed = await client.post(base + "update", headers=headers,
                                        json={**data, **result, "title": "Обновление"})
            self.assertEqual(changed.status, 200)
            stale = await client.post(base + "cancel", headers=headers, json={**result, "confirmed": True})
            self.assertEqual(stale.status, 409)
            invited = await client.post(base + "invite", headers=headers,
                                        json={**(await changed.json()), "confirmed": True,
                                              "addresses": ["invite@example.test"]})
            self.assertEqual(invited.status, 200)
            self.assertEqual(len(transport.writes), 3)

    async def test_uncertain_invitation_is_not_retried_after_restart_or_edit(self):
        from aiohttp.test_utils import TestClient, TestServer
        from neuroday_google_calendar import OwnedCalendar, ProviderError
        from saas_demo import COOKIE, create_app
        from test_neuroday_google_calendar import CalendarFixture, event

        class UncertainCalendar(CalendarFixture):
            fixture_notifications = True

            def patch_event(self, calendar, event_id, data, **options):
                self.writes.append((event_id, options["send_updates"]))
                raise ProviderError(503)

        fixture = Workspace(self.workspace.path.with_name("invitation-replay.sqlite"))
        fixture.initialize(allow_fixtures=True)
        origin = "https://preview.example.test"
        transport = UncertainCalendar()
        transport.events["meeting"] = event("meeting")
        subject, calendar_id, _ = transport.identity
        adapter = OwnedCalendar(transport, subject=subject, calendar_id=calendar_id)

        async def submit(revision, addresses):
            app = create_app(fixture, origin, deliver_code=lambda email, code: None,
                             calendar_fixture={1: adapter})
            with fixture.connect(write=True) as db:
                session = fixture.issue_session(db, 1)
            headers = {"Host": "preview.example.test", "Origin": origin,
                       "Cookie": f"{COOKIE}={session}", "X-CSRF-Token": fixture.session(session)[1]}
            async with TestClient(TestServer(app)) as client:
                response = await client.post("/api/fixture/calendar/invite", headers=headers, json={
                    "confirmed": True, "eventId": "meeting", "revision": revision, "addresses": addresses,
                })
                return response.status

        self.assertEqual(await submit('"v1"', ["guest@example.test"]), 502)
        self.assertEqual(await submit('"v1"', ["guest@example.test"]), 409)
        transport.events["meeting"]["etag"] = '"v2"'
        self.assertEqual(await submit('"v2"', ["GUEST@example.test", "other@example.test"]), 409)
        transport.events["meeting"]["attendees"] = [{"email": "guest@example.test"}]
        self.assertEqual(await submit('"v2"', ["guest@example.test"]), 200)
        self.assertEqual(await submit('"v2"', ["other@example.test"]), 409)
        self.assertEqual(transport.writes, [("meeting", "all")])

    async def test_fixture_mymeet_import_checks_calendar_before_fetch(self):
        from aiohttp.test_utils import TestClient, TestServer
        from neuroday_google_calendar import OwnedCalendar
        from neuroday_mymeet_projection import MymeetFixture
        from saas_demo import COOKIE, create_app
        from test_neuroday_google_calendar import CalendarFixture, event

        fixture = Workspace(self.workspace.path.with_name("mymeet.sqlite"))
        fixture.initialize(allow_fixtures=True)
        origin = "https://preview.example.test"
        transport = CalendarFixture()
        subject, calendar_id, _ = transport.identity
        transport.events["owned-event"] = event("owned-event")
        transport.events["foreign-event"] = event("foreign-event", organizer={"self": False})
        primary = OwnedCalendar(transport, subject=subject, calendar_id=calendar_id)
        calls = []

        def fetch(meeting_id):
            calls.append(meeting_id)
            return {"followup_v2": {"templates": [{"entities": [{
                "name": "tasks", "html_text": [{"id": "p1", "task": "Синтетическое поручение"}],
            }]}]}}

        meetings = {key: {"id": key, "calendarEventId": key + "-event", "name": "Тестовый протокол",
                           "startTime": "2026-12-04T10:00:00Z"} for key in ("owned", "foreign")}
        app = create_app(fixture, origin, deliver_code=lambda email, code: None,
                         calendar_fixture={1: primary}, mymeet_fixture={1: MymeetFixture(subject, meetings, fetch)})
        with fixture.connect(write=True) as db:
            sessions = {account: fixture.issue_session(db, account) for account in (1, 2)}

        def headers(account):
            session = sessions[account]
            return {"Host": "preview.example.test", "Origin": origin,
                    "Cookie": f"{COOKIE}={session}", "X-CSRF-Token": fixture.session(session)[1]}

        endpoint = "/api/fixture/mymeet/import"
        async with TestClient(TestServer(app)) as client:
            for actor, meeting, expected in ((2, "owned", 403), (1, "foreign", 409), (1, "missing", 404)):
                response = await client.post(endpoint, headers=headers(actor),
                                             json={"meetingId": meeting, "confirmed": True})
                self.assertEqual(response.status, expected)
            self.assertEqual(calls, [])
            payload = {"meetingId": "owned", "confirmed": True}
            first = await client.post(endpoint, headers=headers(1), json=payload)
            repeat = await client.post(endpoint, headers=headers(1), json=payload)
            self.assertEqual((await first.json())["tasks_created"], 1)
            self.assertEqual((await repeat.json())["tasks_created"], 0)
            for actor in (1, 2):
                response = await client.get("/api/workspace", headers=headers(actor))
                protocols = (await response.json())["protocols"]
                self.assertEqual(len(protocols), 1 if actor == 1 else 0)
