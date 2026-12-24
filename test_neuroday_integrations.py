import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, MagicMock, patch

from cryptography.fernet import Fernet

from demo_core import Rejected, Workspace
from neuroday_integrations import CALLBACK, CALLBACK_COOKIES, GOOGLE, GoogleTransport, Integrations, MissingRefreshToken, SubjectMismatch
from staging.backup import copy_workspace

PROVIDER = "google-tasks"
ORIGIN = "https://preview.example.test"


class FakeGoogle:
    def __init__(self):
        self.calls = []
        self.error = None
        self.on_check = None
        self.scope = GOOGLE[PROVIDER][0] + " openid"
        self.subject_value = "synthetic-subject"

    async def exchange(self, fields):
        self.calls.append(fields)
        if self.error:
            raise self.error
        return {"token_type": "Bearer", "access_token": "synthetic-access",
                "refresh_token": "synthetic-refresh", "scope": self.scope}

    async def subject(self, token):
        return self.subject_value

    async def identity(self, token):
        return {"sub": self.subject_value, "email": "tasks@example.test",
                "email_verified": True, "hd": "example.test"}

    async def check_access(self, url, token):
        if self.on_check:
            self.on_check()


class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Workspace(Path(temp.name) / "fixture.sqlite")
        self.workspace.initialize(allow_fixtures=True)
        with self.workspace.connect(write=True) as db:
            self.session = self.workspace.issue_session(db, 1)
        self.env = {"NEURODAY_GOOGLE_OIDC_APPROVED": "1",
                    "NEURODAY_GOOGLE_CLIENT_ID": "synthetic-client",
                    "NEURODAY_GOOGLE_CLIENT_SECRET": "synthetic-secret",
                    "NEURODAY_INTEGRATIONS_KEY": Fernet.generate_key().decode()}
        self.google = FakeGoogle()
        with patch.dict(os.environ, self.env, clear=True):
            self.integration = Integrations(self.workspace, ORIGIN, transport=self.google)

    def begin(self, provider=PROVIDER, *, identity_scope="openid"):
        url, proof = self.integration.start(1, provider, self.session)
        self.assertEqual(urlsplit(url).hostname, "accounts.google.com")
        params = parse_qs(urlsplit(url).query)
        self.assertEqual(params["scope"], [identity_scope + " " + GOOGLE[provider][0]])
        self.assertEqual(params["redirect_uri"], [ORIGIN + "/api/integrations/google/callback"])
        return params, {CALLBACK_COOKIES[provider]: proof}

    async def test_state_pkce_isolation_and_replay(self):
        params, proof = self.begin()
        state = params["state"][0]
        with self.assertRaises(Rejected):
            await self.integration.finish({CALLBACK_COOKIES[PROVIDER]: "wrong-browser"}, state, "code")
        self.assertFalse(self.google.calls)
        await self.integration.finish(proof, state, "code")
        verifier = self.google.calls[0]["code_verifier"]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        self.assertEqual(params["code_challenge"], [challenge])
        with self.assertRaises(Rejected):
            await self.integration.finish(proof, state, "code")
        rows = self.integration.list(1)
        self.assertEqual(rows[1]["status"], "connected")
        self.assertIsNotNone(rows[1]["lastChecked"])
        self.assertIsNone(rows[1]["lastSync"])
        self.assertEqual(self.integration.list(2)[1]["status"], "disconnected")
        self.assertNotIn(b"synthetic-refresh", self.workspace.path.read_bytes())

    async def test_scope_expiry_revocation_and_disconnect(self):
        params, proof = self.begin()
        with self.workspace.connect(write=True) as db:
            db.execute("UPDATE web_google_state SET expires=0")
        with self.assertRaises(Rejected):
            await self.integration.finish(proof, params["state"][0], "code")
        self.assertEqual(self.google.calls, [])
        params, proof = self.begin()
        self.google.scope += " extra"
        with self.assertRaises(Rejected):
            await self.integration.finish(proof, params["state"][0], "code")
        self.assertEqual(self.integration.list(1)[1]["status"], "disconnected")
        self.google.scope = GOOGLE[PROVIDER][0] + " openid"
        params, proof = self.begin()
        await self.integration.finish(proof, params["state"][0], "code")
        self.google.error = Rejected(502, "Temporary")
        with self.assertRaises(Rejected):
            await self.integration.check(1, PROVIDER, self.session)
        self.assertEqual(self.integration.list(1)[1]["status"], "connected")
        self.google.error = Rejected(409, "Revoked")
        with self.assertRaises(Rejected):
            await self.integration.check(1, PROVIDER, self.session)
        self.assertEqual(self.integration.list(1)[1]["status"], "reauth_required")
        self.integration.disconnect(1, PROVIDER)
        self.assertEqual(self.integration.list(1)[1]["status"], "disconnected")

    async def test_disconnect_or_logout_during_exchange_cannot_reconnect(self):
        params, proof = self.begin()
        self.google.on_check = lambda: self.integration.disconnect(1, PROVIDER)
        with self.assertRaises(Rejected):
            await self.integration.finish(proof, params["state"][0], "code")
        self.assertEqual(self.integration.list(1)[1]["status"], "disconnected")
        params, proof = self.begin()
        self.google.on_check = lambda: self.workspace.logout(self.session)
        with self.assertRaises(Rejected):
            await self.integration.finish(proof, params["state"][0], "code")
        self.assertEqual(self.integration.list(1)[1]["status"], "disconnected")

    async def test_two_tabs_same_subject_and_conflicting_subject(self):
        calendar = "google-calendar"
        old, old_proof = self.begin(calendar)
        tasks, tasks_proof = self.begin()
        meetings, meeting_proof = self.begin(calendar)
        cookies = {**tasks_proof, **meeting_proof}
        with self.assertRaises(Rejected):
            await self.integration.finish(old_proof, old["state"][0], "old")
        self.assertEqual(self.google.calls, [])

        await self.integration.finish(cookies, tasks["state"][0], "tasks")
        self.google.scope = GOOGLE[calendar][0] + " openid"
        self.google.subject_value = "different-google-account"
        with self.assertRaises(SubjectMismatch):
            await self.integration.finish(cookies, meetings["state"][0], "calendar")
        self.assertEqual([row["status"] for row in self.integration.list(1)[:2]],
                         ["disconnected", "connected"])
        meetings, meeting_proof = self.begin(calendar)
        self.google.subject_value = "synthetic-subject"
        await self.integration.finish(meeting_proof, meetings["state"][0], "calendar")
        self.assertTrue(all(row["status"] == "connected" for row in self.integration.list(1)[:2]))

    async def test_concurrent_finish_commits_only_one_of_two_google_subjects(self):
        calendar = "google-calendar"
        tasks, tasks_proof = self.begin()
        meetings, meeting_proof = self.begin(calendar)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def exchange(fields):
            is_calendar = fields["code"] == "calendar"
            if is_calendar:
                entered.set()
                await release.wait()
            provider = calendar if is_calendar else PROVIDER
            return {"token_type": "Bearer", "access_token": provider, "refresh_token": "test-refresh",
                    "scope": GOOGLE[provider][0] + " openid"}

        async def subject(token):
            return token  # distinct verified principals for this test

        self.google.exchange = exchange
        self.google.subject = subject
        pending = asyncio.create_task(self.integration.finish(meeting_proof, meetings["state"][0], "calendar"))
        await entered.wait()
        await self.integration.finish(tasks_proof, tasks["state"][0], "tasks")
        release.set()
        with self.assertRaises(SubjectMismatch):
            await pending
        self.assertEqual([row["status"] for row in self.integration.list(1)[:2]],
                         ["disconnected", "connected"])

    async def test_account_switch_and_expired_session_reject_before_exchange(self):
        params, proof = self.begin()
        with self.workspace.connect(write=True) as db:
            other_session = self.workspace.issue_session(db, 2)
        with self.assertRaises(Rejected):
            await self.integration.finish(proof, params["state"][0], "code", current_session=other_session)
        with self.workspace.connect(write=True) as db:
            db.execute("UPDATE sessions SET expires=0 WHERE account=1")
        with self.assertRaises(Rejected):
            await self.integration.finish(proof, params["state"][0], "code")
        self.assertFalse(self.google.calls)

    async def test_refresh_identity_mismatch_and_logout_during_check(self):
        params, proof = self.begin()
        await self.integration.finish(proof, params["state"][0], "code")
        self.google.on_check = lambda: self.workspace.logout(self.session)
        with self.assertRaises(Rejected):
            await self.integration.check(1, PROVIDER, self.session)
        self.assertEqual(self.integration.list(1)[1]["status"], "connected")
        with self.workspace.connect(write=True) as db:
            self.session = self.workspace.issue_session(db, 1)
        self.google.subject_value = "different-google-account"
        with self.assertRaises(Rejected):
            await self.integration.check(1, PROVIDER, self.session)
        self.assertEqual(self.integration.list(1)[1]["status"], "reauth_required")

    async def test_backup_restores_binding_and_removes_pending_oauth(self):
        params, proof = self.begin()
        await self.integration.finish(proof, params["state"][0], "code")
        self.begin("google-calendar")
        backup = self.workspace.path.with_name("backup.sqlite")
        restored = self.workspace.path.with_name("restored.sqlite")
        copy_workspace(self.workspace.path, backup)
        copy_workspace(backup, restored)
        for copy in (backup, restored):
            with Workspace(copy).connect() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM web_google_state").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)
        with patch.dict(os.environ, self.env, clear=True):
            copied = Integrations(Workspace(restored), ORIGIN, transport=self.google)
        self.assertEqual(copied.list(1), self.integration.list(1))
        self.assertNotIn(b"synthetic-subject", restored.read_bytes())
        self.assertNotIn(b"synthetic-refresh", restored.read_bytes())

    def test_approval_required_even_with_all_credentials(self):
        env = dict(self.env)
        del env["NEURODAY_GOOGLE_OIDC_APPROVED"]
        with patch.dict(os.environ, env, clear=True):
            disabled = Integrations(self.workspace, ORIGIN, transport=self.google)
        self.assertEqual(disabled.list(1)[1]["status"], "not_configured")
        with self.assertRaises(Rejected):
            disabled.start(1, PROVIDER, self.session)

    async def test_old_credentials_are_preserved_but_cannot_verify_without_subject(self):
        with self.workspace.connect(write=True) as db:
            db.execute("ALTER TABLE web_google_connections DROP COLUMN subject")
            db.execute("ALTER TABLE web_google_connections DROP COLUMN last_sync")
            db.execute("ALTER TABLE web_google_connections DROP COLUMN calendar_email")
            db.execute("ALTER TABLE web_google_connections DROP COLUMN tasks_email")
            db.execute("INSERT INTO web_google_connections VALUES (?,?,?,?,?,0)",
                       (1, PROVIDER, "old-revision", b"old-encrypted-token", "old-check"))
        with patch.dict(os.environ, self.env, clear=True):
            migrated = Integrations(self.workspace, ORIGIN, transport=self.google)
        self.assertEqual(migrated.list(1)[1]["status"], "reauth_required")
        self.assertIsNone(migrated.list(1)[1]["lastChecked"])
        with self.assertRaises(Rejected):
            await migrated.check(1, PROVIDER, self.session)
        self.assertFalse(self.google.calls)
        with self.workspace.connect() as db:
            self.assertEqual(db.execute("SELECT refresh FROM web_google_connections").fetchone()[0],
                             b"old-encrypted-token")

    async def test_google_errors_redact_response_and_quota_does_not_revoke(self):
        response = MagicMock()
        response.status = 403
        marker = "synthetic-sensitive-provider-message"
        body = {"error": {"message": marker, "errors": [{"reason": "rateLimitExceeded"}]}}

        def chunks(size):  # the transport streams provider bodies with a size cap
            async def stream():
                yield json.dumps(body).encode()
            return stream()
        response.content.iter_chunked = chunks
        request = MagicMock()
        request.__aenter__.return_value = response
        client = MagicMock()
        client.request.return_value = request
        transport = GoogleTransport()
        with patch("neuroday_integrations.ClientSession") as factory:
            factory.return_value.__aenter__.return_value = client
            with self.assertRaises(Rejected) as error:
                await transport.check_access(GOOGLE[PROVIDER][1], "synthetic-access")
            self.assertEqual(error.exception.status, 502)
            self.assertNotIn(marker, str(error.exception))
            self.assertFalse(client.request.call_args.kwargs["allow_redirects"])

            body = {"error": {"message": marker, "errors": [{"reason": "insufficientPermissions"}]}}
            with self.assertRaises(Rejected) as error:
                await transport.check_access(GOOGLE[PROVIDER][1], "synthetic-access")
            self.assertEqual(error.exception.status, 409)
            self.assertNotIn(marker, str(error.exception))

    def test_tasks_preview_does_not_expose_calendar_connect(self):
        env = {**self.env, "NEURODAY_GOOGLE_TASKS_SYNC_APPROVED": "1",
               "NEURODAY_GOOGLE_TASKS_ACCOUNTS": "1", "NEURODAY_GOOGLE_TASKS_EMAIL": "tasks@example.test"}
        with patch.dict(os.environ, env, clear=True):
            integrations = Integrations(self.workspace, ORIGIN, transport=self.google)
        self.assertTrue(integrations.provider_available("google-tasks", 1))
        self.assertFalse(integrations.provider_available("google-tasks", 2))
        self.assertFalse(integrations.provider_available("google-calendar", 1))
        with self.assertRaises(Rejected):
            integrations.start(1, "google-calendar", self.session)
        self.assertEqual(integrations.scope_request("google-tasks"),
                         "openid email https://www.googleapis.com/auth/tasks.readonly")

    async def test_complete_tasks_import_is_gated_and_disconnect_blocks_commit(self):
        import demo_workflows
        import neuroday_google_tasks

        params, proof = self.begin()
        await self.integration.finish(proof, params["state"][0], "code")
        with self.assertRaises(Rejected) as disabled:
            await self.integration.sync_google_tasks(1)
        self.assertEqual(disabled.exception.status, 503)

        env = {**self.env, "NEURODAY_GOOGLE_TASKS_SYNC_APPROVED": "1",
               "NEURODAY_GOOGLE_TASKS_ACCOUNTS": "1", "NEURODAY_GOOGLE_TASKS_EMAIL": "tasks@example.test"}
        self.google.scope += " email"
        with patch.dict(os.environ, env, clear=True):
            self.integration = Integrations(self.workspace, ORIGIN, transport=self.google)
        params, proof = self.begin(identity_scope="openid email")
        await self.integration.finish(proof, params["state"][0], "code")
        demo_workflows.prepare(self.workspace)
        neuroday_google_tasks.prepare(self.workspace)

        async def feed(endpoint, **_kwargs):
            if endpoint.endswith("/lists"):
                return {"items": [{"id": "test-list"}]}
            return {"items": [{"id": "item", "title": "Синтетическая задача",
                               "status": "needsAction", "updated": "2026-12-01T10:00:00Z"}]}

        self.google.request = feed
        result = await self.integration.sync_google_tasks(1)
        self.assertEqual(result["created"], 1)
        self.assertIsNotNone(self.integration.list(1)[1]["lastSync"])
        before = demo_workflows.snapshot(self.workspace, 1)
        self.assertEqual(self.integration.list(2)[1]["status"], "not_configured")
        status_before = self.integration.list(1)

        async def incomplete(endpoint, **kwargs):
            if endpoint.endswith("/lists"):
                return await feed(endpoint, **kwargs)
            if kwargs["params"].get("pageToken"):
                return {"error": {"message": "synthetic truncated response"}}
            return {"items": [{"id": "item", "deleted": True, "updated": "2026-12-03T10:00:00Z"}],
                    "nextPageToken": "last"}

        self.google.request = incomplete
        with self.assertRaises(Rejected):
            await self.integration.sync_google_tasks(1)
        self.assertEqual(demo_workflows.snapshot(self.workspace, 1), before)
        after_failure = self.integration.list(1)
        self.assertTrue(after_failure[1]["syncFailed"])
        after_failure[1]["syncFailed"] = False
        self.assertEqual(after_failure, status_before)

        async def disconnected(endpoint, **kwargs):
            if endpoint.endswith("/tasks"):
                self.integration.disconnect(1, PROVIDER)
            return await feed(endpoint, **kwargs)

        self.google.request = disconnected
        with self.assertRaises(Rejected):
            await self.integration.sync_google_tasks(1)
        self.assertEqual(demo_workflows.snapshot(self.workspace, 1), before)

    async def test_background_revocation_requires_reauthorization_but_outage_does_not(self):
        params, proof = self.begin()
        await self.integration.finish(proof, params["state"][0], "code")
        env = {**self.env, "NEURODAY_GOOGLE_TASKS_SYNC_APPROVED": "1",
               "NEURODAY_GOOGLE_TASKS_ACCOUNTS": "1", "NEURODAY_GOOGLE_TASKS_EMAIL": "tasks@example.test"}
        self.google.scope += " email"
        with patch.dict(os.environ, env, clear=True):
            self.integration = Integrations(self.workspace, ORIGIN, transport=self.google)
        params, proof = self.begin(identity_scope="openid email")
        await self.integration.finish(proof, params["state"][0], "code")
        self.google.error = Rejected(502, "Fixture outage")
        with self.assertRaises(Rejected):
            await self.integration.sync_google_tasks(1)
        self.assertEqual(self.integration.list(1)[1]["status"], "connected")
        self.google.error = Rejected(409, "Fixture revocation")
        with self.assertRaises(Rejected):
            await self.integration.sync_google_tasks(1)
        self.assertEqual(self.integration.list(1)[1]["status"], "reauth_required")

    async def test_failed_sync_does_not_mark_a_newer_connection(self):
        env = {**self.env, "NEURODAY_GOOGLE_TASKS_SYNC_APPROVED": "1", "NEURODAY_GOOGLE_CALENDAR_READ_APPROVED": "1"}
        with patch.dict(os.environ, env, clear=True):
            self.integration = Integrations(self.workspace, ORIGIN, transport=self.google)
        for provider, sync, inner, errors in (
                ("google-calendar", lambda: self.integration.sync_google_calendar(1, None),
                 "_sync_google_calendar", self.integration.calendar_sync_errors),
                ("google-tasks", lambda: self.integration.sync_google_tasks(1),
                 "_sync_google_tasks", self.integration.tasks_sync_errors)):
            for reconnected in (False, True):
                with self.subTest(provider=provider, reconnected=reconnected):
                    async def fail(*_args):
                        if reconnected:
                            with self.workspace.connect(write=True) as db:
                                db.execute("UPDATE web_google_connections SET revision='newer'")
                        raise Rejected(502, "Fixture outage")

                    errors.clear()
                    with self.workspace.connect(write=True) as db:
                        db.execute("DELETE FROM web_google_connections")
                        db.execute("""INSERT INTO web_google_connections(account,provider,revision,refresh)
                            VALUES (1,?,'older',X'00')""", (provider,))
                    with patch.object(self.integration, inner, fail), self.assertRaises(Rejected):
                        await sync()
                    self.assertEqual(1 in errors, not reconnected)
            with patch.object(self.integration, "_revision", side_effect=Rejected(503, "Fixture generation")), \
                    self.assertRaises(Rejected) as stopped:
                await sync()
            self.assertEqual(stopped.exception.status, 503)
        self.assertFalse(self.integration.calendar_pending | self.integration.tasks_pending)

    async def test_reconnecting_clears_the_previous_failure(self):
        for provider, errors in (("google-calendar", self.integration.calendar_sync_errors),
                                 ("google-tasks", self.integration.tasks_sync_errors)):
            with self.subTest(provider=provider):
                self.google.scope = GOOGLE[provider][0] + " openid"
                errors.add(1)
                params, proof = self.begin(provider)
                await self.integration.finish(proof, params["state"][0], "code")
                self.assertNotIn(1, errors)

    async def test_calendar_read_uses_verified_connection_and_revocation_prevents_writes(self):
        from test_neuroday_google_calendar import event

        provider = "google-calendar"
        self.google.scope = GOOGLE[provider][0] + " openid"
        params, proof = self.begin(provider)
        await self.integration.finish(proof, params["state"][0], "code")
        with self.assertRaises(Rejected):
            await self.integration.sync_google_calendar(1, self.session)

        class Client:
            def __init__(self):
                self.calls = []
                self.on_read = None

            def get(self, target, token):
                self.calls.append(target)
                if self.on_read is not None:
                    self.on_read()
                return {"accessRole": "owner", "items": [event("bound-event")], "nextSyncToken": "first"}

        client = Client()
        env = {**self.env, "NEURODAY_GOOGLE_CALENDAR_READ_APPROVED": "1"}
        with patch.dict(os.environ, env, clear=True):
            self.integration = Integrations(self.workspace, ORIGIN, transport=self.google, calendar_client=client)
        self.assertEqual(await self.integration.sync_google_calendar(1, self.session), {"events": 1})
        original = self.integration.calendar_items(1, "Europe/Saratov")
        self.assertEqual(len(original), 1)
        self.assertEqual(self.integration.calendar_items(2, "Europe/Saratov"), [])
        self.assertIsNotNone(self.integration.list(1)[0]["lastSync"])
        client.on_read = lambda: self.workspace.logout(self.session)
        with self.assertRaises(Rejected):
            await self.integration.sync_google_calendar(1, self.session)
        self.assertEqual(self.integration.calendar_items(1, "Europe/Saratov"), original)
        self.assertTrue(all("/primary/events?" in url for url in client.calls))

    async def test_preview_calendar_only_worker_and_disconnect(self):
        from test_neuroday_google_calendar import event

        provider = "google-calendar"
        self.google.scope = GOOGLE[provider][0] + " openid https://www.googleapis.com/auth/userinfo.email"
        identity = {"sub": "synthetic-subject", "email": "owner@example.test",
                    "email_verified": True, "hd": "example.test"}
        self.google.identity = AsyncMock(return_value=identity)
        client = MagicMock()
        client.get.return_value = {"accessRole": "owner", "items": [event("worker-event")],
                                   "nextSyncToken": "first"}
        env = {**self.env, "NEURODAY_GOOGLE_CALENDAR_READ_APPROVED": "1",
               "NEURODAY_GOOGLE_TASKS_SYNC_APPROVED": "1", "NEURODAY_GOOGLE_CALENDAR_ACCOUNTS": "1",
               "NEURODAY_GOOGLE_CALENDAR_EMAIL": "owner@example.test"}
        with patch.dict(os.environ, env, clear=True):
            self.integration = Integrations(self.workspace, ORIGIN, transport=self.google,
                                            calendar_client=client, calendar_only=True)
        self.assertFalse(self.integration.tasks_sync_enabled)
        self.assertEqual(self.integration.list(2)[0]["status"], "not_configured")
        self.assertEqual(self.integration.list(1)[1]["status"], "not_configured")
        with self.assertRaises(Rejected):
            self.begin("google-tasks")
        params, proof = self.begin(provider, identity_scope="openid email")
        await self.integration.finish(proof, params["state"][0], "code")
        original_schedule = self.workspace.items(1, "schedule")
        with patch("neuroday_integrations.asyncio.sleep", AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await self.integration.run_google_calendar_sync()
            with self.assertRaises(asyncio.CancelledError):
                await self.integration.run_google_calendar_sync()
        self.assertEqual(client.get.call_count, 1)
        snapshot = self.integration.calendar_items(1, "Europe/Saratov")
        self.assertEqual(len(snapshot), 1)
        backup = self.workspace.path.with_name("calendar-backup.sqlite")
        restored = self.workspace.path.with_name("calendar-restored.sqlite")
        copy_workspace(self.workspace.path, backup)
        copy_workspace(backup, restored)
        with patch.dict(os.environ, env, clear=True):
            recovered = Integrations(Workspace(restored), ORIGIN, transport=self.google, calendar_only=True)
        self.assertEqual(recovered.calendar_items(1, "Europe/Saratov"), snapshot)
        with patch.dict(os.environ, {**env, "NEURODAY_GOOGLE_CALENDAR_ACCOUNTS": "1,*"}, clear=True):
            closed = Integrations(Workspace(restored), ORIGIN, transport=self.google, calendar_only=True)
        self.assertEqual(closed.calendar_items(1, "Europe/Saratov"), [])
        self.assertEqual(closed.list(1)[0]["status"], "not_configured")
        self.integration.disconnect(1, provider)
        self.assertEqual(self.integration.calendar_items(1, "Europe/Saratov"), [])
        self.assertEqual(self.workspace.items(1, "schedule"), original_schedule)
        params, proof = self.begin(provider, identity_scope="openid email")
        original_exchange = self.google.exchange
        async def without_refresh(fields):
            response = await original_exchange(fields)
            del response["refresh_token"]
            return response
        with patch.object(self.google, "exchange", without_refresh):
            with self.assertRaises(MissingRefreshToken):
                await self.integration.finish(proof, params["state"][0], "code")
        self.assertEqual(self.integration.list(1)[0]["status"], "disconnected")
        params, proof = self.begin(provider, identity_scope="openid email")
        await self.integration.finish(proof, params["state"][0], "code")
        await self.integration.sync_google_calendar(1, self.session)
        self.assertEqual(len(self.integration.calendar_items(1, "Europe/Saratov")), 1)
        self.integration.disconnect(1, provider)
        identity["email"] = "other@example.test"
        self.google.check_access = AsyncMock()
        params, proof = self.begin(provider, identity_scope="openid email")
        with self.assertRaises(SubjectMismatch):
            await self.integration.finish(proof, params["state"][0], "code")
        for claims in ({"email": "owner@example.test", "email_verified": False},
                       {"email_verified": True}, {"email": "owner@example.test", "email_verified": "true"},
                       {"email": "owner@example.test", "email_verified": True, "hd": "other.test"},
                       {"email": "owner@example.test", "email_verified": True}):
            self.google.identity.return_value = {"sub": "synthetic-subject", **claims}
            params, proof = self.begin(provider, identity_scope="openid email")
            with self.assertRaises(SubjectMismatch):
                await self.integration.finish(proof, params["state"][0], "code")
        self.google.check_access.assert_not_awaited()
        self.assertEqual(self.integration.list(1)[0]["status"], "disconnected")
        self.assertEqual(client.get.call_count, 2)
        with patch.dict(os.environ, {**env, "NEURODAY_GOOGLE_CALENDAR_EMAIL": ""}, clear=True):
            disabled = Integrations(self.workspace, ORIGIN, transport=self.google, calendar_only=True)
        self.assertEqual(disabled.list(1)[0]["status"], "not_configured")

    async def test_closed_access_drops_a_google_connection_in_progress(self):
        params, proof = self.begin()
        self.workspace.close_access(1)
        with self.workspace.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM web_google_state").fetchone()[0], 0)
        with self.assertRaises(Rejected):
            await self.integration.finish(proof, params["state"][0], "code")
        self.assertEqual(self.google.calls, [])

    async def test_closed_access_stops_background_sync_even_in_flight(self):
        import demo_workflows
        import neuroday_google_tasks
        from neuroday_google_calendar import ProviderError
        from test_neuroday_google_calendar import event

        env = {**self.env, "NEURODAY_GOOGLE_CALENDAR_READ_APPROVED": "1",
               "NEURODAY_GOOGLE_TASKS_SYNC_APPROVED": "1", "NEURODAY_GOOGLE_TASKS_ACCOUNTS": "1",
               "NEURODAY_GOOGLE_TASKS_EMAIL": "tasks@example.test"}
        client = MagicMock()
        demo_workflows.prepare(self.workspace)
        neuroday_google_tasks.prepare(self.workspace)
        with patch.dict(os.environ, env, clear=True):
            self.integration = Integrations(self.workspace, ORIGIN, transport=self.google, calendar_client=client)
        for provider, scope in (("google-calendar", "openid"), (PROVIDER, "openid email")):
            self.google.scope = GOOGLE[provider][0] + " " + scope
            params, proof = self.begin(provider, identity_scope=scope)
            await self.integration.finish(proof, params["state"][0], "code")

        def dump():
            with self.workspace.connect() as db:
                return "\n".join(db.iterdump())

        def closing(answer, *, reopen):
            """Close access while Google is working, then let Google answer."""
            def respond(*_args, **_kwargs):
                self.workspace.close_access(1)
                if reopen:
                    self.workspace.open_access(1)
                self.closed = dump()
                if isinstance(answer, Exception):
                    raise answer
                return answer
            return respond

        events = {"accessRole": "owner", "items": [event("one")], "nextSyncToken": "first"}
        for reopen in (True, False):
            for answer in (events, {**events, "accessRole": "writer"}, ProviderError(401), ProviderError(503)):
                with self.subTest("calendar", reopen=reopen, answer=str(answer)[:40]):
                    self.workspace.open_access(1)
                    self.google.scope = GOOGLE["google-calendar"][0] + " openid"
                    client.get.side_effect = closing(answer, reopen=reopen)
                    with self.assertRaises(Rejected):
                        await self.integration.sync_google_calendar(1, None)
                    self.assertEqual(dump(), self.closed)
            for answer in ({"items": [{"id": "list"}]}, Rejected(409, "Revoked"), Rejected(502, "Outage")):
                with self.subTest("tasks", reopen=reopen, answer=str(answer)):
                    self.workspace.open_access(1)
                    self.google.scope = GOOGLE[PROVIDER][0] + " openid email"
                    respond = closing(answer, reopen=reopen)

                    async def feed(endpoint, **_kwargs):
                        if endpoint.endswith("/lists"):
                            return respond()
                        return {"items": [{"id": "item", "title": "Задача", "status": "needsAction",
                                           "updated": "2026-12-01T10:00:00Z"}]}

                    self.google.request = feed
                    with self.assertRaises(Rejected):
                        await self.integration.sync_google_tasks(1)
                    self.assertEqual(dump(), self.closed)

        # Access opened again after all that: the connection itself is intact.
        self.workspace.open_access(1)
        self.google.scope = GOOGLE["google-calendar"][0] + " openid"
        client.get.side_effect = None
        client.get.return_value = events
        self.assertEqual(await self.integration.sync_google_calendar(1, None), {"events": 1})
        self.google.scope = GOOGLE[PROVIDER][0] + " openid email"

        async def tasks(endpoint, **_kwargs):
            return {"items": [{"id": "list", "title": "Список"}] if endpoint.endswith("/lists") else []}

        self.google.request = tasks
        await self.integration.sync_google_tasks(1)
        self.workspace.close_access(1)

        # The account is closed now: the loops do not even ask Google.
        self.google.calls.clear()
        client.get.reset_mock()
        with patch("neuroday_integrations.asyncio.sleep", AsyncMock(side_effect=asyncio.CancelledError)):
            for loop in (self.integration.run_google_calendar_sync, self.integration.run_google_tasks_sync):
                with self.assertRaises(asyncio.CancelledError):
                    await loop()
        for sync in (self.integration.sync_google_calendar(1, None), self.integration.sync_google_tasks(1)):
            with self.assertRaises(Rejected):
                await sync
        self.assertIsNone(self.integration._active_calendar(1))  # MYmeet runs only while this is set
        self.assertEqual(self.google.calls, [])
        client.get.assert_not_called()

    async def test_calendar_provider_outage_and_revocation_have_distinct_statuses(self):
        from neuroday_google_calendar import ProviderError
        from test_neuroday_google_calendar import event

        provider = "google-calendar"
        self.google.scope = GOOGLE[provider][0] + " openid"
        params, proof = self.begin(provider)
        await self.integration.finish(proof, params["state"][0], "code")

        class Client:
            error = None
            role = "owner"

            def get(self, target, token):
                if self.error is not None:
                    raise ProviderError(self.error)
                return {"accessRole": self.role, "items": [event("bound-event")], "nextSyncToken": "first"}

        client = Client()
        env = {**self.env, "NEURODAY_GOOGLE_CALENDAR_READ_APPROVED": "1"}
        with patch.dict(os.environ, env, clear=True):
            self.integration = Integrations(self.workspace, ORIGIN, transport=self.google, calendar_client=client)
        await self.integration.sync_google_calendar(1, self.session)
        last_sync = self.integration.list(1)[0]["lastSync"]

        client.error = 503
        with self.assertRaises(Rejected) as outage:
            await self.integration.sync_google_calendar(1, self.session)
        self.assertEqual(outage.exception.status, 502)
        self.assertEqual(self.integration.list(1)[0]["status"], "connected")
        self.assertEqual(len(self.integration.calendar_items(1, "Europe/Saratov")), 1)

        client.error = 401
        with self.assertRaises(Rejected) as revoked:
            await self.integration.sync_google_calendar(1, self.session)
        self.assertEqual(revoked.exception.status, 409)
        self.assertEqual(self.integration.list(1)[0]["status"], "reauth_required")
        self.assertEqual(self.integration.list(1)[0]["lastSync"], last_sync)
        self.assertEqual(self.integration.calendar_items(1, "Europe/Saratov"), [])

        client.error = None
        client.role = "writer"
        params, proof = self.begin(provider)
        await self.integration.finish(proof, params["state"][0], "code")
        self.assertEqual(self.integration.calendar_items(1, "Europe/Saratov"), [])
        with self.assertRaises(Rejected) as ownership:
            await self.integration.check(1, provider, self.session)
        self.assertEqual(ownership.exception.status, 409)
        self.assertEqual(self.integration.list(1)[0]["status"], "reauth_required")
        self.assertEqual(self.integration.calendar_items(1, "Europe/Saratov"), [])
