"""Account-scoped integrations for the isolated Neuroday Web workspace."""
import asyncio
import json
from html.parser import HTMLParser
import base64
from datetime import datetime, timezone
import hashlib
import html
import os
import re
import secrets
import time
from urllib.parse import urlencode

from aiohttp import ClientError, ClientSession, ClientTimeout
from cryptography.fernet import Fernet, InvalidToken

from demo_core import Rejected, digest
import neuroday_google_tasks
from neuroday_tasks_sync import complete_snapshot
import neuroday_calendar_projection
from neuroday_google_calendar import OwnedCalendar, ProviderError, _video_url
from neuroday_calendar_read_transport import CalendarOwnershipLost, CalendarReadTransport, VerifiedPrimary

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
CALLBACK_COOKIES = {provider: "__Host-neuroday_" + provider for provider in GOOGLE}
USERINFO = "https://openidconnect.googleapis.com/v1/userinfo"
# Same cap as the Calendar and MYmeet clients: a provider cannot exhaust memory.
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


def google_scopes(provider):
    return {"openid", GOOGLE[provider][0]}


class MissingRefreshToken(Rejected):
    def __init__(self):
        super().__init__(409, "Google не выдал разрешение на фоновое обновление календаря.")


class SubjectMismatch(Rejected):
    def __init__(self):
        super().__init__(409, "Выберите Google-аккаунт, уже подключённый к этому пространству.")


class GoogleTransport:
    async def exchange(self, fields):
        return await self.request("https://oauth2.googleapis.com/token", fields=fields)

    async def check_access(self, url, token):
        await self.request(url, token=token, params={"maxResults": 1, "fields": "nextPageToken"})

    async def subject(self, token):
        payload = await self.identity(token)
        return payload.get("sub") if isinstance(payload, dict) else None

    async def identity(self, token):
        return await self.request(USERINFO, token=token)

    async def request(self, url, *, fields=None, token=None, params=None):
        options = ({"data": fields} if fields is not None else {
            "headers": {"Authorization": "Bearer " + token}, "params": params,
        })
        try:
            async with ClientSession(timeout=ClientTimeout(total=10), trust_env=False) as client:
                async with client.request("POST" if fields is not None else "GET", url,
                                          allow_redirects=False, **options) as response:
                    if response.status == 403 and token:
                        body = await _bounded_json(response)
                        error = body.get("error") if isinstance(body, dict) else None
                        errors = error.get("errors", []) if isinstance(error, dict) else []
                        if isinstance(errors, list) and any(
                            isinstance(item, dict) and item.get("reason") == "insufficientPermissions"
                            for item in errors
                        ):
                            raise Rejected(409, "Google отклонил доступ. Подключите сервис повторно.")
                    if response.status == 401 and token:
                        raise Rejected(409, "Google отклонил доступ. Подключите сервис повторно.")
                    if response.status == 400 and fields and fields.get("grant_type") == "refresh_token":
                        body = await _bounded_json(response)
                        if isinstance(body, dict) and body.get("error") == "invalid_grant":
                            raise Rejected(409, "Google отозвал доступ. Подключите сервис повторно.")
                    if response.status == 200:
                        return await _bounded_json(response)
        except (ClientError, TimeoutError, ValueError, RecursionError):
            pass
        raise Rejected(502, "Google временно недоступен.")


async def _bounded_json(response):
    """Read a provider JSON body of any status with the same size cap."""
    body = bytearray()
    async for chunk in response.content.iter_chunked(65536):
        body.extend(chunk)
        if len(body) > MAX_RESPONSE_BYTES:
            raise ValueError
    return json.loads(body)


class CalendarDescription(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag in {"br", "p", "div", "li"}:
            self.parts.append("\n")
        if tag == "a":
            link = _video_url(dict(attrs).get("href"))
            if link:
                self.links.append(link)

    def handle_endtag(self, tag):
        if tag == "a":
            self.parts.append(" ")

    def handle_data(self, data):
        self.parts.append(data)

    MAX_TAGS = 1000  # see neuroday_google_calendar._DescriptionLinks: quadratic stdlib parser

    @classmethod
    def text(cls, value):
        parser = cls()
        if isinstance(value, str):
            value = value[:16384]
            if value.count("<") > cls.MAX_TAGS:
                # Linear fallback: drop markup, keep text, take no links from attributes.
                parser.parts.append(html.unescape(re.sub(r"<[^<>]*>?", " ", value)))
            else:
                try:
                    parser.feed(value)
                    parser.close()
                except Exception:
                    # Hostile markup can crash the stdlib parser with input in the message.
                    parser = cls()
                    parser.parts.append(html.unescape(re.sub(r"<[^<>]*>?", " ", value)))
        text = "".join(parser.parts).strip()
        visible_urls = set(re.findall(r'https://[^\s<>"\']+', text))
        missing = [link for link in dict.fromkeys(parser.links) if link not in visible_urls]
        return "\n".join(filter(None, [text, *missing]))


class Integrations:
    def __init__(self, workspace, origin, *, transport=None, calendar_client=None, calendar_only=False, tasks_preview=True, oauth_allowed=True):
        self.workspace = workspace
        self.callback = origin + CALLBACK
        self.client_id = os.environ.get("NEURODAY_GOOGLE_CLIENT_ID")
        self.client_secret = os.environ.get("NEURODAY_GOOGLE_CLIENT_SECRET")
        key = os.environ.get("NEURODAY_INTEGRATIONS_KEY")
        approved = oauth_allowed and os.environ.get("NEURODAY_GOOGLE_OIDC_APPROVED") == "1"
        self.cipher = Fernet(key.encode()) if approved and self.client_id and self.client_secret and key else None
        self.transport = transport or GoogleTransport()
        self.tasks_requested = tasks_preview and os.environ.get("NEURODAY_GOOGLE_TASKS_SYNC_APPROVED") == "1"
        allowed = os.environ.get("NEURODAY_GOOGLE_CALENDAR_ACCOUNTS", "")
        self.calendar_accounts = (frozenset(map(int, allowed.split(",")))
                                  if calendar_only and re.fullmatch(r"[1-9][0-9]{0,17}(?:,[1-9][0-9]{0,17})*", allowed)
                                  else frozenset() if calendar_only else None)
        self.calendar_email = os.environ.get("NEURODAY_GOOGLE_CALENDAR_EMAIL", "").strip().lower() if calendar_only else None
        tasks_allowed = os.environ.get("NEURODAY_GOOGLE_TASKS_ACCOUNTS", "")
        self.tasks_accounts = (frozenset(map(int, tasks_allowed.split(",")))
                              if re.fullmatch(r"[1-9][0-9]{0,17}(?:,[1-9][0-9]{0,17})*", tasks_allowed)
                              else frozenset())
        self.tasks_email = os.environ.get("NEURODAY_GOOGLE_TASKS_EMAIL", "").strip().lower()
        self.tasks_sync_enabled = bool(self.cipher and self.tasks_requested and self.tasks_accounts
                                       and re.fullmatch(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.-]+", self.tasks_email, re.ASCII))
        self.providers = frozenset({"google-calendar"} if calendar_only and not self.tasks_sync_enabled else GOOGLE)
        writable_lists = os.environ.get("NEURODAY_GOOGLE_TASKS_WRITE_LISTS", "").split(",")
        self.tasks_write_lists = (frozenset(writable_lists)
                                  if all(re.fullmatch(r"[A-Za-z0-9_=-]{1,255}", value) for value in writable_lists)
                                  else frozenset())
        self.tasks_write_enabled = bool(self.tasks_sync_enabled and self.tasks_write_lists
                                        and os.environ.get("NEURODAY_GOOGLE_TASKS_WRITE_APPROVED") == "1")
        self.tasks_update_enabled = (self.tasks_write_enabled
                                     and os.environ.get("NEURODAY_GOOGLE_TASKS_CONDITIONAL_APPROVED") == "1")
        self.tasks_pending = set()
        self.tasks_sync_errors = set()
        if self.tasks_sync_enabled:
            neuroday_google_tasks.prepare(workspace)
        self.calendar_read_enabled = bool(self.cipher and os.environ.get("NEURODAY_GOOGLE_CALENDAR_READ_APPROVED") == "1")
        self.calendar_client = calendar_client
        self.calendar_pending = set()
        self.calendar_sync_errors = set()
        if self.calendar_read_enabled:
            neuroday_calendar_projection.prepare(workspace)
        with workspace.connect(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS web_google_state (
                state TEXT PRIMARY KEY, account INTEGER NOT NULL REFERENCES accounts(id),
                provider TEXT NOT NULL, session TEXT NOT NULL, expires INTEGER NOT NULL,
                verifier BLOB NOT NULL, browser TEXT NOT NULL, claimed INTEGER NOT NULL DEFAULT 0,
                UNIQUE(account, provider))""")
            db.execute("""CREATE TABLE IF NOT EXISTS web_google_connections (
                account INTEGER NOT NULL REFERENCES accounts(id), provider TEXT NOT NULL,
                revision TEXT NOT NULL, refresh BLOB NOT NULL,
                last_checked TEXT, retry INTEGER NOT NULL DEFAULT 0, subject BLOB,
                PRIMARY KEY(account, provider))""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(web_google_connections)")}
            if "last_sync" not in columns:
                db.execute("ALTER TABLE web_google_connections ADD COLUMN last_sync TEXT")
            if "subject" not in columns:
                db.execute("ALTER TABLE web_google_connections ADD COLUMN subject BLOB")
            if "calendar_email" not in columns:
                db.execute("ALTER TABLE web_google_connections ADD COLUMN calendar_email BLOB")
            if "tasks_email" not in columns:
                db.execute("ALTER TABLE web_google_connections ADD COLUMN tasks_email BLOB")

    def provider_available(self, provider, account):
        if provider == "google-calendar" and self.tasks_requested and not self.calendar_read_enabled:
            return False
        if provider == "google-tasks" and self.tasks_requested:
            return self.tasks_sync_enabled and account in self.tasks_accounts
        return bool(self.cipher and provider in self.providers and (
            provider != "google-calendar" or self.calendar_accounts is None or (
                account in self.calendar_accounts and bool(re.fullmatch(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.-]+", self.calendar_email, re.ASCII)))))

    def scope_request(self, provider):
        if provider == "google-tasks" and self.tasks_sync_enabled:
            scope = "https://www.googleapis.com/auth/tasks" if self.tasks_write_enabled else GOOGLE[provider][0]
            return f"openid email {scope}"
        identity = "openid email" if provider == "google-calendar" and self.calendar_email is not None else "openid"
        return f"{identity} {GOOGLE[provider][0]}"

    def grants_match(self, provider, scope):
        granted = set(str(scope).split())
        expected = set(self.scope_request(provider).split())
        if "email" in expected and "https://www.googleapis.com/auth/userinfo.email" in granted:
            granted.remove("https://www.googleapis.com/auth/userinfo.email")
            granted.add("email")
        return granted == expected

    def require_provider(self, provider, account):
        if provider not in PROVIDERS:
            raise Rejected(404, "Интеграция не найдена.")
        if not self.provider_available(provider, account):
            raise Rejected(503, "Подключение сервиса в этой среде пока недоступно.")

    def list(self, account):
        with self.workspace.connect() as db:
            rows = {row["provider"]: row for row in db.execute(
                "SELECT provider,last_checked,last_sync,retry,tasks_email,subject IS NOT NULL AS verified FROM web_google_connections WHERE account=?", (account,))}
        results = []
        for provider in PROVIDERS:
            row = rows.get(provider)
            status = "not_configured"
            available = self.provider_available(provider, account)
            identity_matches = (not row or provider != "google-tasks" or not self.tasks_sync_enabled
                                or self._tasks_email_matches(row))
            if available:
                reauth = row and (row["retry"] or not row["verified"] or not identity_matches)
                status = "disconnected" if row is None else ("reauth_required" if reauth else "connected")
            results.append({"id": provider, "status": status,
                            "syncFailed": status == "connected" and (
                                provider == "google-calendar" and account in self.calendar_sync_errors
                                or provider == "google-tasks" and account in self.tasks_sync_errors),
                            "lastChecked": row["last_checked"] if available and row and row["verified"] and identity_matches else None,
                            "lastSync": row["last_sync"] if available and row and row["verified"] and identity_matches else None,
                            "syncEnabled": (provider == "google-tasks" and self.tasks_sync_enabled)
                            or (provider == "google-calendar" and available and self.calendar_read_enabled)})
        return results

    def start(self, account, provider, session):
        self.require_provider(provider, account)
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
            "scope": self.scope_request(provider), "access_type": "offline", "prompt": "consent select_account",
            "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
            "include_granted_scopes": "false",
        })

        return url, browser

    async def finish(self, cookies, state, code, *, current_session=None):
        if self.cipher is None:
            raise Rejected(503, "Подключение Google пока недоступно.")
        with self.workspace.connect(write=True) as db:
            pending = db.execute("""SELECT p.* FROM web_google_state p
                JOIN sessions s ON s.token=p.session AND s.account=p.account
                WHERE p.state=? AND p.expires>? AND s.expires>? AND p.claimed=0""",
                                 (digest(state), int(time.time()), int(time.time()))).fetchone()
            if (pending is None
                    or digest(cookies.get(CALLBACK_COOKIES.get(pending["provider"]))) != pending["browser"]
                    or (current_session and digest(current_session) != pending["session"])):
                raise Rejected(400, "Запрос Google истёк или уже использован.")
            db.execute("UPDATE web_google_state SET claimed=1 WHERE state=?", (pending["state"],))
            account = pending["account"]
            previous = db.execute("SELECT revision FROM web_google_connections WHERE account=? AND provider=?",
                                  (account, pending["provider"])).fetchone()
        if not isinstance(code, str) or not 1 <= len(code) <= 2048:
            raise Rejected(400, "Подключение Google отменено или код недействителен.")
        provider = pending["provider"]
        self.require_provider(provider, account)
        payload = await self.exchange({"grant_type": "authorization_code", "code": code,
                                       "redirect_uri": self.callback,
                                       "code_verifier": self.decrypt(pending["verifier"])})
        if not self.grants_match(provider, payload.get("scope")):
            raise Rejected(403, "Разрешения Google не соответствуют этому подключению.")
        access = self.token(payload, "access_token")
        subject = await self.verified_subject(access, provider)
        if provider == "google-calendar" and not payload.get("refresh_token"):
            raise MissingRefreshToken()
        refresh = self.token(payload, "refresh_token")
        await self.transport.check_access(GOOGLE[provider][1], access)
        with self.workspace.connect(write=True) as db:
            current = db.execute("SELECT revision FROM web_google_connections WHERE account=? AND provider=?",
                                 (account, provider)).fetchone()
            active = db.execute("""SELECT 1 FROM web_google_state p
                JOIN sessions s ON s.token=p.session AND s.account=p.account
                WHERE p.state=? AND p.expires>? AND s.expires>?""",
                                (pending["state"], int(time.time()), int(time.time()))).fetchone()
            if current != previous or not active:
                raise Rejected(409, "Подключение изменилось. Повторите запрос.")
            # SQLite serializes finish transactions, including Calendar and Tasks in different tabs.
            bindings = db.execute("""SELECT subject FROM web_google_connections
                WHERE account=? AND subject IS NOT NULL""", (account,))
            if any(self.decrypt(row["subject"]) != subject for row in bindings):
                raise SubjectMismatch()
            db.execute("DELETE FROM web_google_state WHERE state=?", (pending["state"],))
            db.execute("""INSERT INTO web_google_connections
                          (account,provider,revision,refresh,last_checked,retry,subject,calendar_email,tasks_email)
                          VALUES (?,?,?,?,?,0,?,?,?)
                          ON CONFLICT(account,provider) DO UPDATE SET revision=excluded.revision,
                          refresh=excluded.refresh, last_checked=excluded.last_checked, retry=0,
                          subject=excluded.subject,calendar_email=excluded.calendar_email,
                          tasks_email=excluded.tasks_email,last_sync=NULL""",
                       (account, provider, secrets.token_hex(16), self.cipher.encrypt(refresh.encode()),
                        timestamp(), self.cipher.encrypt(subject.encode()),
                        self.cipher.encrypt(self.calendar_email.encode())
                        if provider == "google-calendar" and self.calendar_email else None,
                        self.cipher.encrypt(self.tasks_email.encode())
                        if provider == "google-tasks" and self.tasks_sync_enabled else None))
        # Failures of the previous connection say nothing about this one.
        (self.calendar_sync_errors if provider == "google-calendar" else self.tasks_sync_errors).discard(account)

    async def verified_subject(self, access, provider=None):
        expected_email = (self.calendar_email if provider == "google-calendar"
                          else self.tasks_email if provider == "google-tasks" and self.tasks_sync_enabled else None)
        if expected_email is not None:
            identity = await self.transport.identity(access)
            email = identity.get("email") if isinstance(identity, dict) else None
            if (not isinstance(email, str) or email.lower() != expected_email
                    or identity.get("email_verified") is not True):
                raise SubjectMismatch()
            domain = expected_email.rsplit("@", 1)[1]
            if domain != "gmail.com" and identity.get("hd") != domain:
                raise SubjectMismatch()
            subject = identity.get("sub")
        else:
            subject = await self.transport.subject(access)
        if not isinstance(subject, str) or not re.fullmatch(r"[!-~]{1,255}", subject):
            raise Rejected(502, "Не удалось подтвердить Google-аккаунт.")
        return subject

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

    async def check(self, account, provider, session):
        self.require_provider(provider, account)
        if provider == "google-calendar" and self.calendar_read_enabled:
            await self.sync_google_calendar(account, session)
            return
        if provider == "google-tasks" and self.tasks_sync_enabled:
            await self.sync_google_tasks(account, session)
            return
        with self.workspace.connect() as db:
            row = db.execute("SELECT * FROM web_google_connections WHERE account=? AND provider=?",
                             (account, provider)).fetchone()
        if row is None:
            raise Rejected(409, "Сначала подключите сервис.")
        if row["subject"] is None:
            raise Rejected(409, "Подключите Google повторно.")
        replacement = None
        try:
            payload = await self.exchange({"grant_type": "refresh_token",
                                           "refresh_token": self.decrypt(row["refresh"])})
            if "scope" in payload and set(str(payload["scope"]).split()) != google_scopes(provider):
                raise Rejected(409, "Разрешения Google изменились. Подключите сервис повторно.")
            if "refresh_token" in payload:
                replacement = self.cipher.encrypt(self.token(payload, "refresh_token").encode())
            access = self.token(payload, "access_token")
            if await self.verified_subject(access) != self.decrypt(row["subject"]):
                raise Rejected(409, "Google-аккаунт изменился. Подключите сервис повторно.")
            await self.transport.check_access(GOOGLE[provider][1], access)
        except Rejected as exc:
            if exc.status == 409:
                self.update_check(account, provider, row["revision"], session, retry=1)
            raise
        self.update_check(account, provider, row["revision"], session, checked=timestamp(), refresh=replacement)

    def update_check(self, account, provider, revision, session, *, checked=None, retry=0, refresh=None):
        session_hash = digest(session) if session is not None else None
        with self.workspace.connect(write=True) as db:
            result = db.execute("""UPDATE web_google_connections SET last_checked=COALESCE(?,last_checked), retry=?,
                                   refresh=COALESCE(?,refresh), revision=?
                                   WHERE account=? AND provider=? AND revision=?
                                   AND (? IS NULL OR EXISTS (SELECT 1 FROM sessions WHERE token=? AND account=? AND expires>?))""",
                                (checked, retry, refresh, secrets.token_hex(16), account, provider, revision,
                                 session_hash, session_hash, account, int(time.time())))
            if not result.rowcount:
                raise Rejected(409, "Подключение изменилось. Повторите запрос.")

    def _revision(self, account, provider):
        """A failed sync is remembered only for the connection it ran on, not for a newer one."""
        with self.workspace.connect() as db:
            row = db.execute("SELECT revision FROM web_google_connections WHERE account=? AND provider=?",
                             (account, provider)).fetchone()
        return row and row["revision"]

    def _active_calendar(self, account):
        with self.workspace.connect() as db:
            return db.execute("""SELECT revision,refresh,subject,last_sync,calendar_email FROM web_google_connections
                WHERE account=? AND provider='google-calendar' AND subject IS NOT NULL AND retry=0
                AND account NOT IN (SELECT account FROM web_closed_accounts)""",
                              (account,)).fetchone()

    def calendar_binding_matches(self, row):
        if row is None or self.calendar_email is None:
            return row is not None
        return row["calendar_email"] is not None and self.decrypt(row["calendar_email"]) == self.calendar_email

    def calendar_items(self, account, display_timezone, **view_options):
        if not self.calendar_read_enabled or not self.provider_available("google-calendar", account):
            return []
        row = self._active_calendar(account)
        if not self.calendar_binding_matches(row) or row["last_sync"] is None:
            return []
        return neuroday_calendar_projection.items(self.workspace, account,
            subject=self.decrypt(row["subject"]), calendar_id="primary", display_timezone=display_timezone,
            include_received=True,
            guard=lambda db: self._calendar_current(db, account, row["revision"], None), **view_options)

    @staticmethod
    def _calendar_current(db, account, revision, session):
        binding = db.execute("""SELECT 1 FROM web_google_connections
            WHERE account=? AND provider='google-calendar' AND revision=? AND retry=0""",
                             (account, revision)).fetchone()
        return binding is not None and (session is None or db.execute("""SELECT 1 FROM sessions
            WHERE token=? AND account=? AND expires>?""",
            (digest(session), account, int(time.time()))).fetchone() is not None)

    async def sync_google_calendar(self, account, session):
        if account in self.calendar_pending:
            raise Rejected(409, "Календарь уже обновляется.")
        revision = self._revision(account, "google-calendar")
        self.calendar_pending.add(account)
        try:
            result = await self._sync_google_calendar(account, session)
        except Rejected as error:
            if error.status >= 500 and revision == self._revision(account, "google-calendar"):
                self.calendar_sync_errors.add(account)
            raise
        else:
            self.calendar_sync_errors.discard(account)
            return result
        finally:
            self.calendar_pending.discard(account)

    async def verified_primary_calendar(self, account, session):
        if not self.calendar_read_enabled:
            raise Rejected(503, "Чтение Google Calendar выключено.")
        self.require_provider("google-calendar", account)
        row = self._active_calendar(account)
        if row is None:
            raise Rejected(409, "Сначала подключите Google Calendar.")
        try:
            if not self.calendar_binding_matches(row):
                raise SubjectMismatch()
            bound_subject = self.decrypt(row["subject"])
            payload = await self.exchange({"grant_type": "refresh_token",
                                           "refresh_token": self.decrypt(row["refresh"])})
            if "scope" in payload and not self.grants_match("google-calendar", payload["scope"]):
                raise Rejected(409, "Разрешения Google изменились.")
            access = self.token(payload, "access_token")
            subject = await self.verified_subject(access, "google-calendar")
            if subject != bound_subject:
                raise SubjectMismatch()
        except Rejected as error:
            if error.status == 409:
                self.update_check(account, "google-calendar", row["revision"], session, retry=1)
            raise
        adapter = OwnedCalendar(CalendarReadTransport(
            lambda: VerifiedPrimary(subject, "primary", access, owns_primary=True),
            subject=subject, calendar_id="primary", enabled=True, client=self.calendar_client,
        ), subject=subject, calendar_id="primary", include_received=True)

        return row, payload, adapter

    async def google_calendar_event_details(self, account, session, public_id):
        self.require_provider("google-calendar", account)
        if not re.fullmatch(r"google-calendar:[0-9a-f]{64}", public_id):
            raise Rejected(404, "Встреча не найдена.")
        row = self._active_calendar(account)
        if not self.calendar_read_enabled or not self.calendar_binding_matches(row):
            raise Rejected(404, "Встреча не найдена.")
        with self.workspace.connect() as db:
            if not self._calendar_current(db, account, row["revision"], session):
                raise Rejected(404, "Встреча не найдена.")
            space = self.workspace.actor(db, account)["space"]
            event_id = neuroday_calendar_projection.provider_event_id(
                db, space, self.decrypt(row["subject"]), "primary", public_id)
        if event_id is None:
            raise Rejected(404, "Встреча не найдена.")
        current, _, adapter = await self.verified_primary_calendar(account, session)
        if current["revision"] != row["revision"]:
            raise Rejected(409, "Подключение календаря изменилось.")
        event = await asyncio.to_thread(adapter.transport.get_event, "primary", event_id)
        with self.workspace.connect() as db:
            if not self._calendar_current(db, account, row["revision"], session):
                raise Rejected(409, "Подключение календаря изменилось.")
        if event.get("id") != event_id or event.get("status") == "cancelled":
            raise Rejected(404, "Встреча не найдена.")
        venue = event.get("location")
        return {"venue": venue[:1024] if isinstance(venue, str) else "",
                "description": CalendarDescription.text(event.get("description"))}

    async def _sync_google_calendar(self, account, session):
        row, payload, adapter = await self.verified_primary_calendar(account, session)

        def guard(db):
            if not self._calendar_current(db, account, row["revision"], session):
                raise Rejected(409, "Сессия или подключение Google Calendar изменилось.")
            replacement = (self.cipher.encrypt(self.token(payload, "refresh_token").encode())
                           if "refresh_token" in payload else None)
            checked = timestamp()
            db.execute("""UPDATE web_google_connections SET refresh=COALESCE(?,refresh),revision=?,
                last_sync=?,last_checked=? WHERE account=? AND provider='google-calendar'""",
                       (replacement, secrets.token_hex(16), checked, checked, account))

        try:
            return await asyncio.to_thread(neuroday_calendar_projection.refresh, self.workspace, account,
                                           adapter, guard=guard)
        except CalendarOwnershipLost:
            self.update_check(account, "google-calendar", row["revision"], session, retry=1)
            raise Rejected(409, "Подключите Google Calendar повторно.") from None
        except ProviderError as error:
            if error.status == 401:
                self.update_check(account, "google-calendar", row["revision"], session, retry=1)
                raise Rejected(409, "Подключите Google Calendar повторно.") from None
            raise Rejected(502, "Не удалось обновить Google Calendar.") from None

    async def run_google_calendar_sync(self):
        while self.calendar_read_enabled:
            threshold = time.time() - 900
            with self.workspace.connect() as db:
                accounts = [row[0] for row in db.execute("""SELECT account FROM web_google_connections
                    WHERE provider='google-calendar' AND subject IS NOT NULL AND retry=0 AND
                    (last_sync IS NULL OR CAST(strftime('%s', last_sync) AS INTEGER) <= ?)
                    ORDER BY last_sync, account""", (threshold,))]
            for account in accounts:
                try:
                    await self.sync_google_calendar(account, None)
                except Exception:  # one account or hostile payload must not stop the loop
                    # Preserve the last successful snapshot on transient errors.
                    continue
            await asyncio.sleep(60)

    async def sync_google_tasks(self, account, session=None):
        if account in self.tasks_pending:
            raise Rejected(409, "Google Tasks уже обновляется.")
        revision = self._revision(account, "google-tasks")
        self.tasks_pending.add(account)
        try:
            result = await self._sync_google_tasks(account, session)
        except Rejected as exc:
            if exc.status >= 500 and revision == self._revision(account, "google-tasks"):
                self.tasks_sync_errors.add(account)
            raise
        else:
            self.tasks_sync_errors.discard(account)
            return result
        finally:
            self.tasks_pending.discard(account)

    async def _sync_google_tasks(self, account, session):
        """Read a full provider snapshot and atomically recheck the account binding before import."""
        provider = "google-tasks"
        self.require_provider(provider, account)
        if not self.tasks_sync_enabled:
            raise Rejected(503, "Импорт Google Tasks выключен.")
        with self.workspace.connect() as db:
            row = db.execute("""SELECT revision,refresh,subject,tasks_email FROM web_google_connections
                WHERE account=? AND provider=? AND subject IS NOT NULL AND retry=0
                AND account NOT IN (SELECT account FROM web_closed_accounts)""",
                             (account, provider)).fetchone()
        if row is None or not self._tasks_email_matches(row):
            raise Rejected(409, "Сначала подключите Google Tasks.")
        try:
            payload = await self.exchange({"grant_type": "refresh_token",
                                           "refresh_token": self.decrypt(row["refresh"])})
            if "scope" in payload and not self.grants_match(provider, payload["scope"]):
                raise Rejected(409, "Разрешения Google изменились.")
            access = self.token(payload, "access_token")
            subject = await self.verified_subject(access, provider)
            if subject != self.decrypt(row["subject"]):
                raise SubjectMismatch()
            items, lists = await complete_snapshot(self.transport, access, with_lists=True)
        except Rejected as exc:
            if exc.status == 409:
                with self.workspace.connect(write=True) as db:
                    db.execute("""UPDATE web_google_connections SET retry=1,revision=?
                        WHERE account=? AND provider=? AND revision=?""",
                               (secrets.token_hex(16), account, provider, row["revision"]))
            raise

        def guard(db):
            if not self._tasks_current(db, account, row["revision"], session):
                raise Rejected(409, "Подключение Google Tasks изменилось.")
            replacement = (self.cipher.encrypt(self.token(payload, "refresh_token").encode())
                           if "refresh_token" in payload else None)
            db.execute("""UPDATE web_google_connections SET refresh=COALESCE(?,refresh),
                revision=?,last_sync=? WHERE account=? AND provider=?""",
                       (replacement, secrets.token_hex(16), timestamp(), account, provider))

        return neuroday_google_tasks.project(self.workspace, account, subject, items, complete=True, guard=guard, lists=lists)

    @staticmethod
    def _tasks_current(db, account, revision, session):
        binding = db.execute("""SELECT 1 FROM web_google_connections
            WHERE account=? AND provider='google-tasks' AND revision=? AND retry=0""",
                             (account, revision)).fetchone()
        return binding is not None and (session is None or db.execute("""SELECT 1 FROM sessions
            WHERE token=? AND account=? AND expires>?""",
            (digest(session), account, int(time.time()))).fetchone() is not None)

    def _tasks_email_matches(self, row):
        return bool(row["tasks_email"] and self.decrypt(row["tasks_email"]) == self.tasks_email)

    def google_task_view(self, account):
        subject, connected, writable = None, False, False
        if self.tasks_sync_enabled and self.provider_available("google-tasks", account):
            with self.workspace.connect() as db:
                row = db.execute("""SELECT subject,retry,tasks_email FROM web_google_connections
                    WHERE account=? AND provider='google-tasks' AND subject IS NOT NULL""",
                                 (account,)).fetchone()
            if row and self._tasks_email_matches(row) and not row["retry"]:
                subject, connected, writable = self.decrypt(row["subject"]), True, True
        return {**neuroday_google_tasks.view(self.workspace, account, verified_subject=subject),
                "connected": connected, "writable": writable}

    async def write_google_task(self, account, session, operation):
        from neuroday_tasks_sync import TasksMutationTransport, mutate

        provider = "google-tasks"
        self.require_provider(provider, account)
        if not self.tasks_write_enabled:
            raise Rejected(403, "Запись в Google Tasks выключена.")
        if account in self.tasks_pending:
            raise Rejected(409, "Google Tasks уже обновляется.")
        self.tasks_pending.add(account)
        try:
            with self.workspace.connect() as db:
                row = db.execute("""SELECT revision,refresh,subject,tasks_email FROM web_google_connections
                    WHERE account=? AND provider=? AND subject IS NOT NULL AND retry=0""",
                                 (account, provider)).fetchone()
            if row is None or not self._tasks_email_matches(row):
                raise Rejected(409, "Сначала подключите Google Tasks.")
            payload = await self.exchange({"grant_type": "refresh_token",
                                           "refresh_token": self.decrypt(row["refresh"])})
            if "scope" in payload and not self.grants_match(provider, payload["scope"]):
                raise Rejected(409, "Разрешения Google изменились. Подключите сервис повторно.")
            access = self.token(payload, "access_token")
            subject = await self.verified_subject(access, provider)
            if subject != self.decrypt(row["subject"]):
                raise SubjectMismatch()

            def guard(db):
                if not self._tasks_current(db, account, row["revision"], session):
                    raise Rejected(409, "Сессия или подключение Google Tasks изменились.")

            if "refresh_token" in payload:
                with self.workspace.connect(write=True) as db:
                    guard(db)
                    db.execute("UPDATE web_google_connections SET refresh=? WHERE account=? AND provider=?",
                               (self.cipher.encrypt(self.token(payload, "refresh_token").encode()), account, provider))
            return await mutate(self.workspace, account, subject, operation,
                                transport=TasksMutationTransport(), token=access, allowed=True, guard=guard,
                                conditional_supported=self.tasks_update_enabled,
                                allowed_lists=self.tasks_write_lists)
        finally:
            self.tasks_pending.discard(account)

    async def run_google_tasks_sync(self):
        while True:
            cutoff = int(time.time()) - 900
            with self.workspace.connect() as db:
                accounts = [row[0] for row in db.execute("""SELECT account FROM web_google_connections
                    WHERE provider='google-tasks' AND subject IS NOT NULL AND retry=0
                    AND (last_sync IS NULL OR CAST(strftime('%s', last_sync) AS INTEGER) <= ?)
                    ORDER BY last_sync, account""", (cutoff,))]
            for account in accounts:
                try:
                    await self.sync_google_tasks(account)
                except Exception:  # one account or hostile payload must not stop the loop
                    # Do not log account identifiers, credentials or provider data.
                    continue
            await asyncio.sleep(60)

    def disconnect(self, account, provider):
        self.require_provider(provider, account)
        if provider == "google-tasks":
            self.tasks_sync_errors.discard(account)
        if provider == "google-calendar":
            self.calendar_sync_errors.discard(account)
        with self.workspace.connect(write=True) as db:
            # Clear the mirror (it holds attendee names and emails) even if reading was
            # switched off after a sync: the flag must not keep personal data behind.
            if provider == "google-calendar" and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_google_calendar_sync'").fetchone():
                neuroday_calendar_projection.disconnect(db, self.workspace.actor(db, account)["space"])
            db.execute("DELETE FROM web_google_state WHERE account=? AND provider=?", (account, provider))
            db.execute("DELETE FROM web_google_connections WHERE account=? AND provider=?", (account, provider))


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
