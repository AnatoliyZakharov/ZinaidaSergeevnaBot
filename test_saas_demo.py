"""Integration and tenant-boundary tests for the offline Web/Telegram slice."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from demo_core import Rejected, Workspace
from saas_demo import COOKIE, create_app, demo_telegram

HOST = "127.0.0.1:8443"
ORIGIN = "https://" + HOST


class DemoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Workspace(Path(tmp.name) / "demo.sqlite")
        self.workspace.initialize()
        self.client = TestClient(TestServer(create_app(self.workspace, ORIGIN)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def request(self, method, path, *, data=None, token=None, csrf=None, origin=ORIGIN, host=HOST):
        headers = {"Host": host}
        if origin is not None:
            headers["Origin"] = origin
        if token:
            headers["Cookie"] = f"{COOKIE}={token}"
        if csrf:
            headers["X-CSRF-Token"] = csrf
        return await self.client.request(method, path, json=data, headers=headers)

    async def test_speechkit_uses_fixed_endpoint_and_bounds_response(self):
        from unittest.mock import MagicMock, patch
        from demo_core import Rejected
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
            self.assertEqual(kwargs["params"]["sampleRateHertz"], "16000")
            response.content.iter_chunked.return_value = chunks(b"a" * 8193)
            with self.assertRaises(Rejected) as error:
                await transcribe(b"\x00\x00")
            self.assertEqual(error.exception.status, 502)

    async def test_preview_voice_and_analytics_require_independent_account_dopusk(self):
        import os
        from unittest.mock import AsyncMock, patch

        domain = "preview.example.test"
        origin = "https://" + domain
        voice = AsyncMock(return_value="Покажи задачи")
        env = {
            "NEURODAY_SPEECHKIT_APPROVED": "1",
            "NEURODAY_SPEECHKIT_ACCOUNTS": "1",
            "NEURODAY_SPEECHKIT_API_KEY": "synthetic-only-credential",
            "NEURODAY_ANALYTICS_APPROVED": "1",
            "NEURODAY_ANALYTICS_ACCOUNTS": "2",
        }
        with patch.dict(os.environ, env, clear=True), patch("saas_demo.SpeechKit", return_value=voice):
            app = create_app(self.workspace, origin, private_preview=True)
        async with TestClient(TestServer(app)) as client:
            for account in (1, 2):
                with self.workspace.connect(write=True) as db:
                    token = self.workspace.issue_session(db, account)
                headers = {"Host": domain, "Origin": origin, "Cookie": f"{COOKIE}={token}"}
                session = await (await client.get("/api/session", headers=headers)).json()
                self.assertEqual(bool(session.get("voicePcm")), account == 1)
                self.assertEqual(bool(session.get("adminAnalytics")), account == 2)
                headers["X-CSRF-Token"] = session["csrf"]
                report = await client.get("/api/admin/analytics?days=7", headers=headers)
                self.assertEqual(report.status, 200 if account == 2 else 403)
                if account == 2:
                    self.assertEqual((await report.json())["activeAccounts"], 2)
                pcm = b"\x00" * 16000
                denied = await client.post("/api/assistant/voice", headers={
                    key: value for key, value in headers.items() if key != "X-CSRF-Token"
                }, data=pcm)
                self.assertEqual(denied.status, 403)
                result = await client.post("/api/assistant/voice", headers=headers, data=pcm)
                self.assertEqual(result.status, 200 if account == 1 else 403)
                if account == 1:
                    self.assertEqual((await result.json())["transcript"], "Покажи задачи")
                    again = await client.post("/api/assistant/voice", headers=headers, data=pcm)
                    self.assertEqual(again.status, 429)
        voice.assert_awaited_once()

    async def test_domain_preview_provisioned_login_and_closed_entry_points(self):
        domain = "preview.example.test"
        origin = "https://" + domain
        prepared = {"email": "preview@example.test", "password": "synthetic-only-password-123"}
        token = self.workspace.email_auth(**prepared, register=True)
        self.workspace.logout(token)
        self.client = TestClient(TestServer(create_app(self.workspace, origin, private_preview=True)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        headers = {"origin": origin, "host": domain}
        session = await self.request("GET", "/api/session", **headers)
        self.assertTrue((await session.json())["passwordLogin"])
        for path in ("/api/link/start", "/api/email/register", "/api/email/code"):
            denied = await self.request("POST", path, data=prepared, **headers)
            self.assertEqual(denied.status, 404, path)
        cross_origin = await self.request("POST", "/api/email/login", data=prepared, host=domain)
        self.assertEqual(cross_origin.status, 403)
        denied = await self.request("POST", "/api/email/login",
                                    data={**prepared, "email": "unknown@example.test"}, **headers)
        self.assertEqual(denied.status, 401)
        login = await self.request("POST", "/api/email/login", data=prepared, **headers)
        self.assertEqual(login.status, 200)
        cookie = login.cookies[COOKIE]
        self.assertTrue(cookie["secure"] and cookie["httponly"])
        session = await self.request("GET", "/api/session", token=cookie.value, **headers)
        active = await session.json()
        self.assertTrue(active["linked"])
        self.assertTrue(active["passwordLogin"])

        data = await self.request("GET", "/api/workspace", token=cookie.value, **headers)
        self.assertEqual(len((await data.json())["protocols"]), 3)

    async def test_calendar_preference_survives_relogin_and_stays_private(self):
        domain = "preview.example.test"
        boundary = {"origin": "https://" + domain, "host": domain}
        self.client = TestClient(TestServer(create_app(self.workspace, boundary["origin"], private_preview=True)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

        async def sign_in(data):
            result = await self.request("POST", "/api/email/login", data=data, **boundary)
            self.assertEqual(result.status, 200)
            token = result.cookies[COOKIE].value
            status = await self.request("GET", "/api/session", token=token, **boundary)
            return token, (await status.json())["csrf"]

        first = {"email": "calendar-a@example.test", "password": "synthetic-calendar-a-only"}
        second = {"email": "calendar-b@example.test", "password": "synthetic-calendar-b-only"}
        for profile in (first, second):
            self.workspace.logout(self.workspace.email_auth(**profile, register=True))
        token, csrf = await sign_in(first)
        updated = await self.request("POST", "/api/calendar-settings", token=token, csrf=csrf,
                                     data={"region": "Саратовская область"}, **boundary)
        self.assertEqual(updated.status, 200)
        self.assertEqual((await self.request("POST", "/api/logout", token=token, csrf=csrf,
                                             data={}, **boundary)).status, 200)
        repeat, _ = await sign_in(first)
        other, _ = await sign_in(second)
        path = "/api/production-calendar?start=2027-05-11&days=1"
        for active, label in ((repeat, "Радоница"), (other, "Рабочий день")):
            result = await self.request("GET", path, token=active, **boundary)
            self.assertEqual(result.status, 200)
            self.assertEqual((await result.json())["days"][0]["label"], label)

    async def login(self, actor):
        start = await self.request("POST", "/api/link/start", data={"actor": actor})
        self.assertEqual(start.status, 200)
        challenge = await start.json()
        await demo_telegram(self.workspace, actor, "/web_link " + challenge["code"])
        end = await self.request("POST", "/api/link/finish", data=challenge)
        self.assertEqual(end.status, 200)
        cookie = end.cookies[COOKIE]
        self.assertTrue(cookie["secure"] and cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Strict")
        session = await self.request("GET", "/api/session", token=cookie.value)
        return cookie.value, (await session.json())["csrf"]

    async def test_link_confirmation_replay_expiry_and_origin(self):
        denied = await self.request("POST", "/api/link/start", data={"actor": 1}, origin=None)
        self.assertEqual(denied.status, 403)
        denied = await self.request("GET", "/api/session", host="untrusted.example")
        self.assertEqual(denied.status, 400)
        start = await self.request("POST", "/api/link/start", data={"actor": 1})
        challenge = await start.json()
        end = await self.request("POST", "/api/link/finish", data=challenge)
        self.assertEqual(end.status, 403)
        with self.assertRaises(Rejected):
            await demo_telegram(self.workspace, 2, "/web_link " + challenge["code"])
        await demo_telegram(self.workspace, 1, "/web_link " + challenge["code"])
        end = await self.request("POST", "/api/link/finish", data={**challenge, "browser_secret": "wrong"})
        self.assertEqual(end.status, 403)
        end = await self.request("POST", "/api/link/finish", data=challenge)
        self.assertEqual(end.status, 200)
        end = await self.request("POST", "/api/link/finish", data=challenge)
        self.assertEqual(end.status, 403)
        expired = self.workspace.start_link(2)
        with self.workspace.connect(write=True) as db:
            db.execute("UPDATE links SET expires=0")
        with self.assertRaises(Rejected):
            await demo_telegram(self.workspace, 2, "/web_link " + expired["code"])

    async def test_two_users_scoped_queries_export_edit_and_jobs(self):
        one, csrf = await self.login(1)
        two, _ = await self.login(2)
        for token, actor in [(one, 1), (two, 2)]:
            for table in ("tasks", "schedule"):
                listing = await self.request("GET", f"/api/{table}", token=token)
                self.assertEqual(listing.status, 200)
                rows = (await listing.json())["items"]
                self.assertTrue(rows)
                self.assertTrue(all(item["id"] // 100 == actor for item in rows))
            export = await self.request("GET", "/api/export", token=token)
            self.assertEqual(export.status, 200)
            data = await export.json()
            self.assertTrue(all(x["id"] // 100 == actor for rows in data.values() for x in rows))
        for path in ("/api/tasks?space=2", "/api/export?account=2"):
            denied = await self.request("GET", path, token=one)
            self.assertEqual(denied.status, 400)
        for table in ("tasks", "schedule"):
            denied = await self.request("PATCH", f"/api/{table}/201", token=one, csrf=csrf,
                                        data={"title": "Forbidden", "version": 1})
            self.assertEqual(denied.status, 404)
        before = self.workspace.items(2, "tasks")
        with self.assertRaises(Rejected) as caught:
            self.workspace.run_background(1, 201, 1, "Выполнено")
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(self.workspace.items(2, "tasks"), before)

    async def test_same_command_conflicts_csrf_edit_and_logout(self):
        token, csrf = await self.login(1)
        payload = {"status": "Выполнено", "version": 1}
        denied = await self.request("PATCH", "/api/tasks/101", token=token, data=payload)
        self.assertEqual(denied.status, 403)
        reply = await self.request("PATCH", "/api/tasks/101", token=token, csrf=csrf, data=payload)
        self.assertEqual(reply.status, 200)
        web_item = (await reply.json())["item"]
        telegram_item = json.loads(await demo_telegram(self.workspace, 1, "/task_status 102 1 Выполнено"))
        self.assertEqual((web_item["status"], web_item["version"]),
                         (telegram_item["status"], telegram_item["version"]))
        for old in (lambda: self.request("PATCH", "/api/tasks/101", token=token, csrf=csrf, data=payload),
                    lambda: demo_telegram(self.workspace, 1, "/task_status 102 1 Выполнено")):
            try:
                self.assertEqual((await old()).status, 409)
            except Rejected as exc:
                self.assertEqual(exc.status, 409)
        reply = await self.request("PATCH", "/api/schedule/101", token=token, csrf=csrf,
                                   data={"title": "Новая встреча", "starts_at": "2026-12-20T14:00",
                                         "version": 1})
        self.assertEqual(reply.status, 200)
        self.assertEqual((await reply.json())["item"]["version"], 2)
        result = await self.request("GET", "/api/schedule?q=Новая", token=token)
        self.assertEqual(len((await result.json())["items"]), 1)
        self.assertEqual((await self.request("POST", "/api/logout", token=token, csrf=csrf)).status, 200)
        self.assertEqual((await self.request("GET", "/api/tasks", token=token)).status, 401)

    async def test_demo_email_register_login_and_isolation(self):
        def sample(email):
            return {"email": email, "password": "test-password-long-enough"}

        one = sample("anna@example.test")
        two = sample("boris@example.test")
        invalid = await self.request("POST", "/api/email/register", data=sample("anna@example.org"))
        self.assertEqual(invalid.status, 400)
        first = await self.request("POST", "/api/email/register", data=one)
        second = await self.request("POST", "/api/email/register", data=two)
        self.assertEqual((first.status, second.status), (200, 200))
        token = first.cookies[COOKIE].value
        other_token = second.cookies[COOKIE].value
        own = await self.request("GET", "/api/tasks", token=token)
        row = (await own.json())["items"][0]
        other = await self.request("GET", "/api/session", token=other_token)
        denied = await self.request("PATCH", f'/api/tasks/{row["id"]}', token=other_token,
                                    csrf=(await other.json())["csrf"],
                                    data={"title": "wrong", "version": row["version"]})
        self.assertEqual(denied.status, 404)
        duplicate = await self.request("POST", "/api/email/register", data=one)
        self.assertEqual(duplicate.status, 409)
        wrong = await self.request("POST", "/api/email/login",
                                   data={**one, "password": "wrong-password-123"})
        self.assertEqual(wrong.status, 401)
        entered = await self.request("POST", "/api/email/login", data=one, token=token)
        self.assertEqual(entered.status, 200)
        prior = await self.request("GET", "/api/tasks", token=token)
        self.assertEqual(prior.status, 401)
        with self.workspace.connect() as db:
            credential = db.execute("SELECT salt, verifier FROM demo_email_credentials LIMIT 1").fetchone()
            self.assertEqual(len(credential["salt"]), 16)
            self.assertNotEqual(credential["verifier"], one["password"].encode())

    async def test_workday_snapshot_matches_telegram_and_hides_other_spaces(self):
        app = create_app(self.workspace, ORIGIN, deliver_code=lambda email, code: None)
        async with TestClient(TestServer(app)) as client:
            code = self.workspace.start_link(1)
            await demo_telegram(self.workspace, 1, "/web_link " + code["code"])
            token = self.workspace.finish_link(code["code"], code["browser_secret"])
            headers = {"Host": HOST, "Cookie": f"{COOKIE}={token}"}
            async with client.get("/api/workday", headers=headers) as reply:
                self.assertEqual(reply.status, 200)
                snapshot = await reply.json()
            telegram = json.loads(await demo_telegram(self.workspace, 1, "/workday"))
            self.assertEqual(snapshot, telegram)
            self.assertTrue(all(item["id"] // 100 == 1
                                for rows in snapshot.values() for item in rows))
            async with client.get("/api/workday?space=2", headers=headers) as reply:
                self.assertEqual(reply.status, 400)

    async def test_rate_limit_and_legacy_database_guard(self):
        for _ in range(20):
            self.assertEqual((await self.request("POST", "/api/link/start",
                                                 data={"actor": 1})).status, 200)
        self.assertEqual((await self.request("POST", "/api/link/start", data={"actor": 1})).status, 429)
        legacy = self.workspace.path.with_name("legacy.sqlite")
        with sqlite3.connect(legacy) as db:
            db.execute("CREATE TABLE users (id INTEGER)")
        original = legacy.read_bytes()
        with self.assertRaises(ValueError):
            Workspace(legacy).start_link(1)
        with self.assertRaises(FileExistsError):
            Workspace(legacy).initialize()
        self.assertEqual(legacy.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
