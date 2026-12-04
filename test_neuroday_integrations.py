import base64
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from cryptography.fernet import Fernet
from aiohttp.test_utils import TestClient, TestServer

from demo_core import Rejected, Workspace
from neuroday_integrations import CALLBACK, CALLBACK_COOKIE, GOOGLE, Integrations
from saas_demo import COOKIE, create_app

PROVIDER = "google-tasks"
ORIGIN = "https://preview.example.test"


class FakeGoogle:
    def __init__(self):
        self.calls = []
        self.error = None
        self.on_check = None
        self.scope = GOOGLE[PROVIDER][0]

    async def exchange(self, fields):
        self.calls.append(fields)
        if self.error:
            raise self.error
        return {"token_type": "Bearer", "access_token": "synthetic-access",
                "refresh_token": "synthetic-refresh", "scope": self.scope}

    async def check_access(self, url, token):
        if self.on_check:
            self.on_check()


class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Workspace(Path(temp.name) / "fixture.sqlite")
        self.workspace.initialize()
        with self.workspace.connect(write=True) as db:
            self.session = self.workspace.issue_session(db, 1)
        self.env = {"NEURODAY_GOOGLE_CLIENT_ID": "synthetic-client",
                    "NEURODAY_GOOGLE_CLIENT_SECRET": "synthetic-secret",
                    "NEURODAY_INTEGRATIONS_KEY": Fernet.generate_key().decode()}
        self.google = FakeGoogle()
        with patch.dict(os.environ, self.env, clear=True):
            self.integration = Integrations(self.workspace, ORIGIN, transport=self.google)

    def begin(self):
        url, proof = self.integration.start(1, PROVIDER, self.session)
        self.assertEqual(urlsplit(url).hostname, "accounts.google.com")
        params = parse_qs(urlsplit(url).query)
        self.assertEqual(params["scope"], [GOOGLE[PROVIDER][0]])
        self.assertEqual(params["redirect_uri"], [ORIGIN + "/api/integrations/google/callback"])
        return params, proof

    async def test_state_pkce_isolation_and_replay(self):
        params, proof = self.begin()
        state = params["state"][0]
        with self.assertRaises(Rejected):
            await self.integration.finish("wrong-browser", state, "code")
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
        self.google.scope = GOOGLE[PROVIDER][0]
        params, proof = self.begin()
        await self.integration.finish(proof, params["state"][0], "code")
        self.google.error = Rejected(502, "Temporary")
        with self.assertRaises(Rejected):
            await self.integration.check(1, PROVIDER)
        self.assertEqual(self.integration.list(1)[1]["status"], "connected")
        self.google.error = Rejected(409, "Revoked")
        with self.assertRaises(Rejected):
            await self.integration.check(1, PROVIDER)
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

    async def test_routes_fail_closed_without_configuration_and_validate_csrf(self):
        with patch.dict(os.environ, {}, clear=True):
            app = create_app(self.workspace, ORIGIN, private_preview=True)
        async with TestClient(TestServer(app)) as client:
            headers = {"Host": urlsplit(ORIGIN).netloc, "Origin": ORIGIN}
            path = "/api/integrations"
            self.assertEqual((await client.get(path, headers=headers)).status, 401)
            headers["Cookie"] = f"{COOKIE}={self.session}"
            response = await client.get(path, headers=headers)
            self.assertEqual(response.status, 200)
            self.assertEqual([row["status"] for row in (await response.json())["integrations"]],
                             ["not_configured"] * 4)
            self.assertEqual((await client.post(path + "/telegram/connect", headers=headers)).status, 403)
            headers["X-CSRF-Token"] = self.workspace.session(self.session)[1]
            self.assertEqual((await client.post(path + "/telegram/connect", headers=headers)).status, 503)
            self.assertEqual((await client.post(path + "/speechkit/connect", headers=headers)).status, 404)
            self.assertEqual(self.google.calls, [])

    async def test_configured_callback_requires_browser_cookie_and_live_session(self):
        with patch.dict(os.environ, self.env, clear=True):
            app = create_app(self.workspace, ORIGIN, private_preview=True,
                             integration_transport=self.google)
        async with TestClient(TestServer(app)) as client:
            host = urlsplit(ORIGIN).netloc
            headers = {"Host": host, "Origin": ORIGIN, "Cookie": f"{COOKIE}={self.session}",
                       "X-CSRF-Token": self.workspace.session(self.session)[1]}
            response = await client.post(f"/api/integrations/{PROVIDER}/connect", headers=headers)
            self.assertEqual(response.status, 200)
            proof = response.cookies[CALLBACK_COOKIE]
            self.assertEqual((proof["path"], proof["samesite"]), ("/", "Lax"))
            self.assertTrue(proof["secure"] and proof["httponly"])
            url = (await response.json())["url"]
            state = parse_qs(urlsplit(url).query)["state"][0]
            query = {"state": state, "code": "synthetic-code"}
            response = await client.get(CALLBACK, headers={"Host": host}, params=query, allow_redirects=False)
            self.assertEqual(response.headers["Location"], "/?section=integrations&google=failed")
            self.assertFalse(self.google.calls)
            # A cross-site top-level redirect carries the Lax proof, without the Strict session cookie.
            callback_headers = {"Host": host, "Cookie": f"{CALLBACK_COOKIE}={proof.value}"}
            response = await client.get(CALLBACK, headers=callback_headers, params=query, allow_redirects=False)
            self.assertEqual(response.status, 303)
            self.assertEqual(response.headers["Location"], "/?section=integrations&google=connected")
            self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
            response = await client.get("/api/integrations", headers=headers)
            self.assertEqual((await response.json())["integrations"][1]["status"], "connected")
