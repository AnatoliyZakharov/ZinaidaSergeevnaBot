"""Account-scoped integrations for the isolated Neuroday Web workspace."""
import base64
from datetime import datetime, timezone
import hashlib
import os
import secrets
import time
from urllib.parse import urlencode

from aiohttp import ClientError, ClientSession, ClientTimeout
from cryptography.fernet import Fernet, InvalidToken

from demo_core import Rejected, digest

GOOGLE = {
    "google-calendar": (
        "https://www.googleapis.com/auth/calendar.events.owned.readonly",
        "https://www.googleapis.com/calendar/v3/calendars/primary/events",
    ),
    "google-tasks": (
        "https://www.googleapis.com/auth/tasks.readonly",
        "https://tasks.googleapis.com/tasks/v1/users/@me/lists",
    ),
}
PROVIDERS = (*GOOGLE, "telegram", "mymeet")
CALLBACK = "/api/integrations/google/callback"
STATE_TTL = 300
CALLBACK_COOKIE = "__Host-neuroday_google"


class GoogleTransport:
    async def exchange(self, fields):
        return await self.request("https://oauth2.googleapis.com/token", fields=fields)

    async def check_access(self, url, token):
        await self.request(url, token=token)

    async def request(self, url, *, fields=None, token=None):
        options = ({"data": fields} if fields is not None else {
            "headers": {"Authorization": "Bearer " + token}, "params": {"maxResults": 1, "fields": "nextPageToken"},
        })
        try:
            async with ClientSession(timeout=ClientTimeout(total=10), trust_env=False) as client:
                async with client.request("POST" if fields is not None else "GET", url,
                                          allow_redirects=False, **options) as response:
                    if response.status in {401, 403}:
                        raise Rejected(409, "Google отклонил доступ. Подключите сервис повторно.")
                    if response.status == 400 and fields and fields.get("grant_type") == "refresh_token":
                        body = await response.json()
                        if isinstance(body, dict) and body.get("error") == "invalid_grant":
                            raise Rejected(409, "Google отозвал доступ. Подключите сервис повторно.")
                    if response.status == 200:
                        return await response.json()
        except (ClientError, TimeoutError, ValueError):
            pass
        raise Rejected(502, "Google временно недоступен.")


class Integrations:
    def __init__(self, workspace, origin, *, transport=None):
        self.workspace = workspace
        self.callback = origin + CALLBACK
        self.client_id = os.environ.get("NEURODAY_GOOGLE_CLIENT_ID")
        self.client_secret = os.environ.get("NEURODAY_GOOGLE_CLIENT_SECRET")
        key = os.environ.get("NEURODAY_INTEGRATIONS_KEY")
        self.cipher = Fernet(key.encode()) if self.client_id and self.client_secret and key else None
        self.transport = transport or GoogleTransport()
        with workspace.connect(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS web_google_state (
                state TEXT PRIMARY KEY, account INTEGER NOT NULL REFERENCES accounts(id),
                provider TEXT NOT NULL, session TEXT NOT NULL, expires INTEGER NOT NULL,
                verifier BLOB NOT NULL, browser TEXT NOT NULL, claimed INTEGER NOT NULL DEFAULT 0,
                UNIQUE(account, provider))""")
            db.execute("""CREATE TABLE IF NOT EXISTS web_google_connections (
                account INTEGER NOT NULL REFERENCES accounts(id), provider TEXT NOT NULL,
                revision TEXT NOT NULL, refresh BLOB NOT NULL,
                last_checked TEXT, retry INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(account, provider))""")

    def require_provider(self, provider):
        if provider not in PROVIDERS:
            raise Rejected(404, "Интеграция не найдена.")
        if provider not in GOOGLE or not self.cipher:
            raise Rejected(503, "Подключение сервиса в этой среде пока недоступно.")

    def list(self, account):
        with self.workspace.connect() as db:
            rows = {row["provider"]: row for row in db.execute(
                "SELECT provider,last_checked,retry FROM web_google_connections WHERE account=?", (account,))}
        results = []
        for provider in PROVIDERS:
            row = rows.get(provider)
            status = "not_configured"
            if self.cipher and provider in GOOGLE:
                status = "disconnected" if row is None else ("reauth_required" if row["retry"] else "connected")
            results.append({"id": provider, "status": status,
                            "lastChecked": row["last_checked"] if row else None, "lastSync": None})
        return results

    def start(self, account, provider, session):
        self.require_provider(provider)
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        browser = secrets.token_urlsafe(32)
        now = int(time.time())
        with self.workspace.connect(write=True) as db:
            db.execute("DELETE FROM web_google_state WHERE expires<=? OR (account=? AND provider=?)",
                       (now, account, provider))
            db.execute("INSERT INTO web_google_state VALUES (?,?,?,?,?,?,?,0)",
                       (digest(state), account, provider, digest(session), now + STATE_TTL,
                        self.cipher.encrypt(verifier.encode()), digest(browser)))
        # S256 uses base64url without padding.
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        url = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
            "client_id": self.client_id, "redirect_uri": self.callback, "response_type": "code",
            "scope": GOOGLE[provider][0], "access_type": "offline", "prompt": "consent select_account",
            "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
            "include_granted_scopes": "false",
        })

        return url, browser

    async def finish(self, browser, state, code):
        if self.cipher is None:
            raise Rejected(503, "Подключение Google пока недоступно.")
        with self.workspace.connect(write=True) as db:
            pending = db.execute("""SELECT p.* FROM web_google_state p
                JOIN sessions s ON s.token=p.session AND s.account=p.account
                WHERE p.state=? AND p.browser=? AND p.expires>? AND s.expires>? AND p.claimed=0""",
                                 (digest(state), digest(browser), int(time.time()), int(time.time()))).fetchone()
            if pending is None:
                raise Rejected(400, "Запрос Google истёк или уже использован.")
            db.execute("UPDATE web_google_state SET claimed=1 WHERE state=?", (pending["state"],))
            account = pending["account"]
            previous = db.execute("SELECT revision FROM web_google_connections WHERE account=? AND provider=?",
                                  (account, pending["provider"])).fetchone()
        if not isinstance(code, str) or not 1 <= len(code) <= 2048:
            raise Rejected(400, "Подключение Google отменено или код недействителен.")
        provider = pending["provider"]
        payload = await self.exchange({"grant_type": "authorization_code", "code": code,
                                       "redirect_uri": self.callback,
                                       "code_verifier": self.decrypt(pending["verifier"])})
        if str(payload.get("scope", "")).split() != [GOOGLE[provider][0]]:
            raise Rejected(403, "Разрешения Google не соответствуют этому подключению.")
        refresh = self.token(payload, "refresh_token")
        await self.transport.check_access(GOOGLE[provider][1], self.token(payload, "access_token"))
        with self.workspace.connect(write=True) as db:
            current = db.execute("SELECT revision FROM web_google_connections WHERE account=? AND provider=?",
                                 (account, provider)).fetchone()
            active = db.execute("""SELECT 1 FROM web_google_state p
                JOIN sessions s ON s.token=p.session AND s.account=p.account
                WHERE p.state=? AND p.expires>? AND s.expires>?""",
                                (pending["state"], int(time.time()), int(time.time()))).fetchone()
            if current != previous or not active:
                raise Rejected(409, "Подключение изменилось. Повторите запрос.")
            db.execute("DELETE FROM web_google_state WHERE state=?", (pending["state"],))
            db.execute("""INSERT INTO web_google_connections VALUES (?,?,?,?,?,0)
                          ON CONFLICT(account,provider) DO UPDATE SET revision=excluded.revision,
                          refresh=excluded.refresh, last_checked=excluded.last_checked, retry=0""",
                       (account, provider, secrets.token_hex(16), self.cipher.encrypt(refresh.encode()), timestamp()))

    async def exchange(self, fields):
        result = await self.transport.exchange({**fields, "client_id": self.client_id,
                                                "client_secret": self.client_secret})
        if not isinstance(result, dict) or str(result.get("token_type", "")).lower() != "bearer":
            raise Rejected(502, "Google вернул неполный ответ.")
        return result

    @staticmethod
    def token(payload, name):
        token = payload.get(name)
        if not isinstance(token, str) or not token or any(not 33 <= ord(char) <= 126 for char in token):
            raise Rejected(502, "Google вернул неполный ответ.")
        return token

    def decrypt(self, value):
        try:
            return self.cipher.decrypt(value).decode()
        except InvalidToken:
            raise Rejected(409, "Подключите Google повторно.") from None

    async def check(self, account, provider):
        self.require_provider(provider)
        with self.workspace.connect() as db:
            row = db.execute("SELECT * FROM web_google_connections WHERE account=? AND provider=?",
                             (account, provider)).fetchone()
        if row is None:
            raise Rejected(409, "Сначала подключите сервис.")
        replacement = None
        try:
            payload = await self.exchange({"grant_type": "refresh_token",
                                           "refresh_token": self.decrypt(row["refresh"])})
            if "scope" in payload and str(payload["scope"]).split() != [GOOGLE[provider][0]]:
                raise Rejected(409, "Разрешения Google изменились. Подключите сервис повторно.")
            if "refresh_token" in payload:
                replacement = self.cipher.encrypt(self.token(payload, "refresh_token").encode())
            await self.transport.check_access(GOOGLE[provider][1], self.token(payload, "access_token"))
        except Rejected as exc:
            if exc.status == 409:
                self.update_check(account, provider, row["revision"], retry=1)
            raise
        self.update_check(account, provider, row["revision"], checked=timestamp(), refresh=replacement)

    def update_check(self, account, provider, revision, *, checked=None, retry=0, refresh=None):
        with self.workspace.connect(write=True) as db:
            result = db.execute("""UPDATE web_google_connections SET last_checked=COALESCE(?,last_checked), retry=?,
                                   refresh=COALESCE(?,refresh), revision=?
                                   WHERE account=? AND provider=? AND revision=?""",
                                (checked, retry, refresh, secrets.token_hex(16), account, provider, revision))
            if not result.rowcount:
                raise Rejected(409, "Подключение изменилось. Повторите запрос.")

    def disconnect(self, account, provider):
        self.require_provider(provider)
        with self.workspace.connect(write=True) as db:
            db.execute("DELETE FROM web_google_state WHERE account=? AND provider=?", (account, provider))
            db.execute("DELETE FROM web_google_connections WHERE account=? AND provider=?", (account, provider))


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
