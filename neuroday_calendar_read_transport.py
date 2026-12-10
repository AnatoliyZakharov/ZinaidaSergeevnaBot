"""Read-only Google Calendar transport for one server-verified primary binding.

The resolver supplies a fresh access token whose subject and primary ownership
were verified by the caller. The transport performs no OAuth refresh and never
uses a user-selected calendar, cookie, host, or proxy.
"""
import http.client
import json
import re
from dataclasses import dataclass, field
from urllib.parse import urlencode

from demo_core import Rejected
from neuroday_google_calendar import PRIMARY, ProviderError, _event_id, _provider_value

HOST = "www.googleapis.com"
EVENTS = "/calendar/v3/calendars/primary/events"
EVENT_FIELDS = ("id,etag,summary,status,organizer(self,displayName,email),start,end,recurringEventId,"
                "originalStartTime,attendees(displayName,email),description,hangoutLink,"
                "conferenceData(entryPoints(entryPointType,uri))")
LIST_FIELDS = f"accessRole,nextPageToken,nextSyncToken,items({EVENT_FIELDS})"
TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+={0,2}\Z")
PAGE_SIZE = 250
MAX_BODY = 2 * 1024 * 1024
TIMEOUT = 10


@dataclass(frozen=True)
class VerifiedPrimary:
    subject: str
    calendar_id: str
    access_token: str = field(repr=False)
    owns_primary: bool = False


class HttpsCalendarClient:
    """Fixed-host HTTPS with bounded reads, no redirects and sanitized errors."""

    def __init__(self, *, connection_factory=None):
        self.connection_factory = connection_factory or http.client.HTTPSConnection

    def get(self, target, token):
        connection = self.connection_factory(HOST, timeout=TIMEOUT)
        try:
            connection.request("GET", target, headers={
                "Authorization": "Bearer " + token,
                "Accept": "application/json",
                "Accept-Encoding": "identity",
            })
            with connection.getresponse() as response:
                if response.status != 200:
                    status = response.status
                    raise ProviderError(status if 400 <= status <= 599 else 502)
                if response.getheader("Content-Type", "").partition(";")[0].strip().lower() != "application/json":
                    raise ProviderError(502)
                data = response.read(MAX_BODY + 1)
                if len(data) > MAX_BODY:
                    raise ProviderError(502)
                result = json.loads(data)
                if not isinstance(result, dict):
                    raise ProviderError(502)
                return result
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            raise ProviderError(502) from None
        finally:
            connection.close()


class CalendarOwnershipLost(Rejected):
    def __init__(self):
        super().__init__(403, "Google не подтвердил доступ владельца к основному календарю.")


class CalendarReadTransport:
    """OwnedCalendar transport with a credential scoped to one synchronization."""

    def __init__(self, resolver, *, subject, calendar_id, enabled=False, client=None):
        self._resolver = resolver
        self._subject = _provider_value(subject, 255)
        self._calendar_id = _provider_value(calendar_id, 255)
        self._enabled = enabled is True
        self._client = client if client is not None else HttpsCalendarClient()
        self._credential = None

    def _authorize(self):
        if not self._enabled:
            raise Rejected(503, "Чтение Google Calendar не разрешено.")
        if self._credential is None:
            credential = self._resolver()
            if (not isinstance(credential, VerifiedPrimary)
                    or credential.subject != self._subject
                    or credential.calendar_id != self._calendar_id
                    or credential.owns_primary is not True):
                raise Rejected(403, "Основной календарь не соответствует подключённому аккаунту.")
            token = credential.access_token
            if not isinstance(token, str) or not 1 <= len(token) <= 8192 or not TOKEN.fullmatch(token):
                raise Rejected(502, "Не удалось подтвердить доступ Google Calendar.")
            self._credential = credential
        return self._credential

    def primary_identity(self):
        credential = self._authorize()
        return credential.subject, credential.calendar_id, True

    def list_events(self, calendar, *, sync_token, page_token, single_events, show_deleted):
        if calendar != PRIMARY or single_events is not True or show_deleted is not True:
            raise Rejected(403, "Доступно только чтение основного календаря.")
        params = {
            "singleEvents": "true", "showDeleted": "true", "maxResults": str(PAGE_SIZE),
            "fields": LIST_FIELDS,
        }
        for key, token in (("syncToken", sync_token), ("pageToken", page_token)):
            if token is not None:
                params[key] = _provider_value(token, 4096)
        payload = self._client.get(EVENTS + "?" + urlencode(params), self._authorize().access_token)
        if not isinstance(payload, dict) or not isinstance(payload.get("accessRole"), str):
            raise Rejected(502, "Не удалось подтвердить роль основного календаря.")
        if payload["accessRole"] != "owner":
            raise CalendarOwnershipLost()
        return payload

    def get_event(self, calendar, event_id):
        if calendar != PRIMARY:
            raise Rejected(403, "Доступно только чтение основного календаря.")
        event_id = _event_id(event_id, status=400)
        return self._client.get(EVENTS + "/" + event_id + "?" + urlencode({"fields": EVENT_FIELDS}),
                                self._authorize().access_token)

    @staticmethod
    def _deny_write(*args, **kwargs):
        raise Rejected(403, "Запись в Google Calendar отключена.")

    insert_event = _deny_write
    patch_event = _deny_write
    delete_event = _deny_write
