"""Owned-primary Calendar operations for an injected, synthetic transport.

The caller supplies a server-verified binding. This module has no network
client, credentials, or Web routes. The transport must apply If-Match, disable
mutation retries, and expose list/get/insert/patch/delete on the given calendar.
"""
from copy import deepcopy
import hashlib
import html
import json
import re
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from threading import RLock
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from demo_core import Rejected

PRIMARY = "primary"
MAX_PAGES = 100
MAX_EVENTS = 25000
_ID = re.compile(r"[A-Za-z0-9._~-]{1,1024}\Z")
_ETAG = re.compile(r'"[!#-~]{1,253}"\Z')
_OPERATION = re.compile(r"[A-Za-z0-9_-]{16,128}\Z")
_FIXTURE_EMAIL = re.compile(r"[a-zA-Z0-9._+%-]+@[a-zA-Z0-9.-]+\.test")
_TELEMOST = (
    "telemost.yandex.ru", "telemost.yandex.com", "telemost.yandex.net",
    "telemost.360.yandex.ru", "telemost.360.yandex.com",
)
_MEETING_URL = re.compile(
    r"https?://(?:" + "|".join(map(re.escape, _TELEMOST)) + r")/j/[0-9]+",
    re.IGNORECASE,
)


class ProviderError(Exception):
    """Transport failure with an HTTP-like status and no provider body."""

    def __init__(self, status):
        super().__init__(status)
        self.status = status


class SyntheticCalendarTransport:
    """Process-local provider for explicitly isolated fixture accounts."""

    fixture_notifications = True
    MAX_RECORDS = 250

    def __init__(self, *, subject, calendar_id):
        self._identity = (subject, calendar_id, True)
        self._lock = RLock()
        self._revision = 0
        self._epoch = secrets.token_hex(8)
        self._events = {}
        self._notification_count = 0

    @property
    def notification_count(self):
        with self._lock:
            return self._notification_count

    def primary_identity(self):
        return self._identity

    @staticmethod
    def _primary(calendar):
        if calendar != PRIMARY:
            raise ProviderError(403)

    def list_events(self, calendar, *, sync_token, page_token, single_events, show_deleted):
        self._primary(calendar)
        if page_token is not None or not single_events or not show_deleted:
            raise ProviderError(400)
        with self._lock:
            if sync_token is None:
                since = 0
            else:
                match = (re.fullmatch(rf"{self._epoch}:[0-9]{{1,16}}", sync_token)
                         if isinstance(sync_token, str) else None)
                if match is None:
                    raise ProviderError(410)
                since = int(sync_token.split(":")[1])
                if since > self._revision:
                    raise ProviderError(410)
            return {"items": [deepcopy(row) for revision, row in self._events.values() if revision > since],
                    "nextSyncToken": f"{self._epoch}:{self._revision}"}

    def get_event(self, calendar, event_id):
        self._primary(calendar)
        with self._lock:
            current = self._events.get(event_id)
            if current is None:
                raise ProviderError(404)
            return deepcopy(current[1])

    def _store(self, event_id, row):
        self._revision += 1
        updated = {**deepcopy(row), "etag": f'"v{self._revision}"'}
        self._events[event_id] = (self._revision, updated)
        return deepcopy(updated)

    def insert_event(self, calendar, data, *, send_updates):
        self._primary(calendar)
        if send_updates != "none" or set(data) != {"id", "summary", "start", "end", "extendedProperties"}:
            raise ProviderError(403)
        with self._lock:
            event_id = data["id"]
            if event_id in self._events:
                raise ProviderError(409)
            if len(self._events) >= self.MAX_RECORDS:
                raise ProviderError(429)
            return self._store(event_id, {**data, "organizer": {"self": True}, "status": "confirmed"})

    def _current(self, event_id, if_match):
        row = self.get_event(PRIMARY, event_id)
        if row["status"] == "cancelled":
            raise ProviderError(404)
        if row["etag"] != if_match:
            raise ProviderError(412)
        return row

    def patch_event(self, calendar, event_id, data, *, if_match, send_updates):
        self._primary(calendar)
        if send_updates == "all":
            attendees = data.get("attendees")
            if set(data) != {"attendees"} or not isinstance(attendees, list) or not attendees or any(
                not isinstance(item, dict) or not isinstance(item.get("email"), str)
                or not _FIXTURE_EMAIL.fullmatch(item["email"]) for item in attendees
            ):
                raise ProviderError(403)
        elif send_updates != "none" or set(data) not in ({"summary", "start", "end"}, {"description"}):
            raise ProviderError(403)
        with self._lock:
            row = self._current(event_id, if_match)
            updated = self._store(event_id, {**row, **data})
            if send_updates == "all":
                self._notification_count += 1
            return updated

    def delete_event(self, calendar, event_id, *, if_match, send_updates):
        self._primary(calendar)
        if send_updates != "none":
            raise ProviderError(403)
        with self._lock:
            self._current(event_id, if_match)
            self._store(event_id, {"id": event_id, "status": "cancelled"})


@dataclass(frozen=True)
class MeetingDetails:
    organizer: str
    attendees: tuple[str, ...]
    join_url: str | None


@dataclass(frozen=True)
class Event:
    id: str
    version: str
    title: str
    start: str
    end: str
    all_day: bool
    time_zone: str | None
    recurring_id: str | None
    original_start: str | None
    details: MeetingDetails | None = None


@dataclass(frozen=True)
class SyncState:
    subject: str
    calendar_id: str
    cursor: str
    events: tuple[Event, ...]


def _provider_value(value, maximum=2048):
    if not isinstance(value, str) or not 1 <= len(value) <= maximum or not value.isprintable():
        raise Rejected(502, "Календарь вернул недопустимое значение.")
    return value


def _event_id(value, *, status=502):
    if not isinstance(value, str) or not _ID.fullmatch(value) or value in {".", ".."}:
        raise Rejected(status, "Недопустимый идентификатор события.")
    return value


def _bound(point):
    if not isinstance(point, dict) or ("date" in point) == ("dateTime" in point):
        raise ValueError
    zone = point.get("timeZone")
    if zone is not None:
        if not isinstance(zone, str) or not 1 <= len(zone) <= 128:
            raise ValueError
        ZoneInfo(zone)
    if "date" in point:
        day = date.fromisoformat(point["date"])
        if day.isoformat() != point["date"]:
            raise ValueError
        return day, True, zone
    instant = datetime.fromisoformat(point["dateTime"])
    if instant.utcoffset() is None:
        raise ValueError
    return instant.astimezone(timezone.utc), False, zone


def _bounds(start, end):
    first, all_day, start_zone = _bound(start)
    last, end_all_day, end_zone = _bound(end)
    if all_day != end_all_day or last <= first:
        raise ValueError
    return first.isoformat(), last.isoformat(), all_day, start_zone or end_zone


def normalize(item, *, include_received=False):
    """Project an occurrence and preserve exclusive all-day end dates."""
    if not isinstance(item, dict):
        raise Rejected(502, "Календарь вернул недопустимое событие.")
    event_id = _event_id(item.get("id"))
    if item.get("status") == "cancelled":
        return None
    organizer = item.get("organizer")
    owns = organizer.get("self") if isinstance(organizer, dict) else None
    if owns is False and not include_received:
        return None
    if owns is not True and not include_received:
        raise Rejected(502, "Календарь не подтвердил организатора события.")
    if item.get("status") not in ("confirmed", "tentative"):
        raise Rejected(502, "Календарь вернул недопустимый статус.")
    version = _provider_value(item.get("etag"), 255)
    if not _ETAG.fullmatch(version):
        raise Rejected(502, "Календарь вернул недопустимую версию события.")
    title = item.get("summary", "Без названия")
    if not isinstance(title, str):
        raise Rejected(502, "Календарь вернул недопустимое название.")
    try:
        start, end, all_day, zone = _bounds(item["start"], item["end"])
        recurring = item.get("recurringEventId")
        anchor = item.get("originalStartTime")
        if (recurring is None) != (anchor is None):
            raise ValueError
        if recurring is not None:
            _event_id(recurring)
            previous, original_all_day, _ = _bound(anchor)
            if original_all_day != all_day:
                raise ValueError
            anchor = previous.isoformat()
    except (KeyError, TypeError, ValueError, OverflowError, ZoneInfoNotFoundError):
        raise Rejected(502, "Календарь вернул недопустимые границы события.") from None
    return Event(event_id, version, title.strip()[:160] or "Без названия",
                 start, end, all_day, zone, recurring, anchor,
                 _meeting_details(item) if include_received else None)


def _write_fields(title, start, end):
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 160 or not title.strip().isprintable():
        raise Rejected(400, "Введите название до 160 символов.")
    try:
        first, last, all_day, _ = _bounds(start, end)
    except (TypeError, ValueError, OverflowError, ZoneInfoNotFoundError):
        raise Rejected(400, "Проверьте начало и конец события.") from None
    key = "date" if all_day else "dateTime"
    fields = {"summary": title.strip(), "start": {key: first}, "end": {key: last}}
    for field, original in (("start", start), ("end", end)):
        if original.get("timeZone") is not None:
            fields[field]["timeZone"] = original["timeZone"]
    return fields


def _telemost_url(link):
    if not isinstance(link, str):
        raise Rejected(400, "Проверьте ссылку Телемоста.")
    try:
        parsed = urlsplit(link)
    except ValueError:
        raise Rejected(400, "Проверьте ссылку Телемоста.") from None
    if (parsed.netloc not in _TELEMOST or not re.fullmatch(r"/j/[0-9]{1,40}", parsed.path)
            or link != f"https://{parsed.netloc}{parsed.path}"):
        raise Rejected(400, "Проверьте ссылку Телемоста.")
    return link


def _participant(value):
    if not isinstance(value, dict):
        return ""
    for key in ("displayName", "email"):
        text = value.get(key)
        if isinstance(text, str) and text.strip() and text.strip().isprintable():
            return text.strip()[:254]
    return ""


def _video_url(url):
    if (not isinstance(url, str) or not 1 <= len(url) <= 1024
            or any(not 33 <= ord(char) <= 126 for char in url) or "\\" in url):
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.fragment or not parts.netloc:
            return None
        if parts.netloc in _TELEMOST:
            return _telemost_url(url)
        if (parts.netloc == "meet.google.com" and not parts.query
                and re.fullmatch(r"/[a-z]{3}-[a-z]{4}-[a-z]{3}", parts.path)):
            return url
        if (re.fullmatch(r"(?:[a-z0-9-]+[.])*zoom[.]us", parts.netloc)
                and re.fullmatch(r"/j/[0-9]{1,20}", parts.path)
                and (not parts.query or re.fullmatch(r"pwd=[a-zA-Z0-9._~-]{1,256}", parts.query))):
            return url
    except (ValueError, Rejected):
        pass
    return None


class _DescriptionLinks(HTMLParser):
    """Conference candidates only from what a reader sees: visible text and <a href>.

    Comments, <script>/<style> bodies, elements marked ``hidden`` or styled
    ``display:none``/``visibility:hidden`` (fail closed, see _VISIBLE), and all other attributes are ignored, so
    hidden markup cannot substitute the displayed conference link.

    Fail closed: the HTML tree-building algorithm (implied end tags, adoption agency) is
    not emulated. Once any hidden element starts, the rest of the description counts as
    hidden, whatever closing tags follow.
    """

    _RAW_TEXT = {"script", "style"}
    # Elements whose content a browser does not render by default.
    _HIDDEN_TAGS = {"script", "style", "template", "noscript", "head", "title", "dialog",
                    "details", "select", "datalist", "iframe", "object", "audio", "video",
                    "canvas", "noembed", "noframes", "textarea", "frameset", "math", "svg"}
    _VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
             "param", "source", "track", "wbr"}
    # Fail closed: an element counts as hidden unless every declaration of a property that
    # can hide it carries a value from this strict list of plainly visible values. The CSS
    # cascade is not emulated, so "display:none;display:block" is treated as hidden too (a
    # visible link is then merely not picked up; a hidden one can never be).
    _GLOBAL = {"inherit", "initial", "unset", "revert", "revert-layer"}
    _VISIBLE = {
        "display": {"block", "inline", "inline-block", "flex", "inline-flex", "grid", "inline-grid",
                    "table", "table-row", "table-cell", "list-item", "contents", "flow-root"} | _GLOBAL,
        "visibility": {"visible"} | _GLOBAL,
        "font-size": {"xx-small", "x-small", "small", "medium", "large", "x-large", "xx-large",
                      "xxx-large", "larger"} | _GLOBAL,
        "opacity": _GLOBAL,
    }
    _NUMBER = re.compile(r"([0-9]{1,6}(?:\.[0-9]{1,6})?|\.[0-9]{1,6})(px|pt|em|rem|%|)")
    @classmethod
    def _visible_value(cls, key, value):
        if value in cls._VISIBLE[key]:
            return True
        number = cls._NUMBER.fullmatch(value)
        if not number:
            return False
        amount, unit = float(number.group(1)), number.group(2)
        # Nested elements compound opacity and relative sizes, so only values that cannot
        # shrink anything count as visible: opacity 1/100%, em/% of at least 1.
        if key == "opacity":
            return (unit, amount) in (("", 1.0), ("%", 100.0))
        if key == "font-size":
            return unit != "" and amount >= {"px": 6, "pt": 5, "rem": 0.4, "em": 1, "%": 100}[unit]
        return False

    @classmethod
    def _style_hides(cls, style):
        # Deliberately naive and linear. Any escape or comment hides. Without them a real
        # declaration starts right after a top-level ';' (plus whitespace), so splitting on
        # every ';' never misses one; quotes and brackets only add candidates.
        # Over-hiding is accepted, under-hiding is not.
        if "\\" in style or "/*" in style or "*/" in style:
            return True
        for part in style.split(";"):
            name, colon, value = part.partition(":")
            if not colon:
                continue
            key = name.strip().lower()
            if key == "font":
                return True                     # shorthand can set font-size:0 (font:0/0 a)
            if key not in cls._VISIBLE:
                continue
            value = value.strip().lower()
            if value.endswith("important"):
                head = value[:-len("important")].rstrip()
                if head.endswith("!"):
                    value = head[:-1].rstrip()
            if not cls._visible_value(key, value):
                return True
        return False

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = False      # latched: never cleared once a hidden element starts
        self.raw = None          # inside <script>/<style>: raw text up to the exact end tag
        self.links = []

    def _hidden(self):
        return self.hidden or self.raw is not None

    def handle_starttag(self, tag, attrs):
        values = {}
        for name, value in attrs:
            values.setdefault(name, value)      # HTML keeps the first of duplicate attributes
        # Valueless attributes (<span aria-hidden>) arrive as None. Every duplicate of
        # aria-hidden/style is checked as well (fail closed).
        hides = ("hidden" in values
                 or any(name == "aria-hidden" and (value or "").strip().lower() != "false"
                        for name, value in attrs)
                 or any(name == "style" and self._style_hides(value or "")
                        for name, value in attrs))
        if tag in self._RAW_TEXT:
            # The stdlib parser treats these bodies as raw text up to the exact end tag, as a
            # browser does, so their end can be trusted: hidden while open, no latch.
            self.raw = tag
        elif tag in self._HIDDEN_TAGS:
            hides = True
        if hides:
            self.hidden = True
        if tag == "a" and not self._hidden():
            href = values.get("href")
            if isinstance(href, str):
                self.links.append(href.strip())

    def handle_startendtag(self, tag, attrs):
        # HTML ignores the slash on non-void elements: <span style="display:none"/> stays
        # open, so treat it exactly as a start tag. Void elements close at once anyway.
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == self.raw:
            self.raw = None

    def handle_data(self, data):
        if not self._hidden():
            self.links.extend(re.findall(r'https://[^\s<>"\']+', data))

    # CPython's HTMLParser is quadratic on many unterminated tags (CVE-2025-6069, fixed
    # only in recent patch releases). Real descriptions have far fewer tags; above the
    # limit no link is taken from the description at all (fail closed).
    MAX_TAGS = 1000

    @classmethod
    def extract(cls, value):
        if value.count("<") > cls.MAX_TAGS:
            return []
        parser = cls()
        try:
            parser.feed(value)
            parser.close()
        except Exception:
            # The stdlib parser can raise on hostile markup (e.g. "<![x") with the input
            # quoted in the message. Fail closed and never let that text escape.
            return []
        return parser.links


def _meeting_details(item):
    attendees = item.get("attendees")
    names = tuple(dict.fromkeys(filter(None, map(_participant, attendees[:50])))) if isinstance(attendees, list) else ()
    conference = item.get("conferenceData")
    entries = conference.get("entryPoints") if isinstance(conference, dict) else None
    options = [item.get("hangoutLink")]
    if isinstance(entries, list):
        options.extend(entry.get("uri") for entry in entries[:12]
                       if isinstance(entry, dict) and entry.get("entryPointType") == "video")
    description = item.get("description")
    if isinstance(description, str):
        options.extend(_DescriptionLinks.extract(description[:32768]))
    link = next((safe for value in options if (safe := _video_url(value)) is not None), None)
    return MeetingDetails(_participant(item.get("organizer")), names, link)


class OwnedCalendar:
    def __init__(self, transport, *, subject, calendar_id, include_received=False):
        self.transport = transport
        self.subject = _provider_value(subject, 255)
        self.calendar_id = _provider_value(calendar_id, 255)
        self.include_received = include_received is True

    def _authorize(self):
        # The transport verifies the credential subject and owns the mapping
        # of its primary alias to the exact bound Calendar resource.
        if self.transport.primary_identity() != (self.subject, self.calendar_id, True):
            raise Rejected(403, "Основной календарь не соответствует подключённому аккаунту.")

    def _pages(self, cursor, existing):
        next_page = None
        visited = set()
        events = dict(existing)
        received = {}
        total_rows = 0
        for _ in range(MAX_PAGES):
            response = self.transport.list_events(
                PRIMARY, sync_token=cursor, page_token=next_page,
                single_events=True, show_deleted=True,
            )
            if not isinstance(response, dict) or not isinstance(response.get("items", []), list):
                raise Rejected(502, "Календарь вернул неполную страницу.")
            rows = response.get("items", [])
            total_rows += len(rows)
            if total_rows > MAX_EVENTS:
                raise Rejected(502, "Календарь превысил лимит событий.")
            for item in rows:
                if not isinstance(item, dict):
                    raise Rejected(502, "Календарь вернул недопустимое событие.")
                key = _event_id(item.get("id"))
                event = normalize(item, include_received=self.include_received)
                if key in received and received[key] != event:
                    raise Rejected(502, "Календарь вернул разные версии события.")
                received[key] = event
                if event is None:
                    events.pop(key, None)
                else:
                    events[key] = event
            next_page = response.get("nextPageToken")
            next_cursor = response.get("nextSyncToken")
            if next_page is None:
                if len(events) > MAX_EVENTS:
                    raise Rejected(502, "Календарь превысил лимит событий.")
                return SyncState(self.subject, self.calendar_id, _provider_value(next_cursor),
                                 tuple(events[key] for key in sorted(events)))
            if next_cursor is not None or _provider_value(next_page) in visited:
                raise Rejected(502, "Календарь вернул неверную последовательность страниц.")
            visited.add(next_page)
        raise Rejected(502, "Календарь превысил лимит страниц.")

    def sync(self, previous=None):
        """Return a complete next mirror. A failed page never changes previous."""
        self._authorize()
        if previous is not None and (previous.subject, previous.calendar_id) != (
            self.subject, self.calendar_id,
        ):
            raise Rejected(403, "Курсор принадлежит другому календарю.")
        try:
            result = self._pages(previous.cursor if previous else None,
                                 {event.id: event for event in previous.events} if previous else {})
        except ProviderError as error:
            if previous is None or error.status != 410:
                raise
            result = self._pages(None, {})
        self._authorize()
        return result

    @staticmethod
    def _confirm(confirmed):
        if confirmed is not True:
            raise Rejected(400, "Подтвердите изменение календаря.")

    @staticmethod
    def _owned_result(raw, event_id):
        event = normalize(raw)
        if event is None or event.id != event_id:
            raise Rejected(409, "Событие отсутствует в собственном основном календаре.")
        return event

    def owned_event(self, event_id):
        """Read an exact active owned event from the authenticated primary calendar."""
        self._authorize()
        _event_id(event_id, status=400)
        raw = self.transport.get_event(PRIMARY, event_id)
        self._owned_result(raw, event_id)
        self._authorize()
        return raw

    def _fresh(self, event_id, version):
        self._authorize()
        _event_id(event_id, status=400)
        raw = self.transport.get_event(PRIMARY, event_id)
        event = self._owned_result(raw, event_id)
        if event.version != version:
            raise Rejected(409, "Событие уже изменилось. Обновите календарь.")
        if raw.get("recurrence") or raw.get("recurringEventId") or raw.get("attendees") or raw.get("attendeesOmitted"):
            raise Rejected(409, "Для серии или события с участниками нужен отдельный сценарий.")
        return raw, event

    def create(self, operation_id, *, title, start, end, confirmed=False):
        self._confirm(confirmed)
        if not isinstance(operation_id, str) or not _OPERATION.fullmatch(operation_id):
            raise Rejected(400, "Недопустимый идентификатор операции.")
        fields = _write_fields(title, start, end)
        self._authorize()
        scope = json.dumps([self.subject, self.calendar_id, operation_id], ensure_ascii=True)
        event_id = hashlib.sha256(scope.encode()).hexdigest()
        fingerprint = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
        body = {**fields, "id": event_id,
                "extendedProperties": {"private": {"neurodayCreate": fingerprint}}}
        try:
            raw = self.transport.get_event(PRIMARY, event_id)
        except ProviderError as error:
            if error.status != 404:
                raise
            try:
                raw = self.transport.insert_event(PRIMARY, body, send_updates="none")
            except ProviderError as conflict:
                if conflict.status != 409:
                    raise
                raw = self.transport.get_event(PRIMARY, event_id)
        event = self._owned_result(raw, event_id)
        if (raw.get("extendedProperties") or {}).get("private", {}).get("neurodayCreate") != fingerprint:
            raise Rejected(409, "Идентификатор операции уже использован для другого события.")
        return event

    def update(self, event_id, version, *, title, start, end, confirmed=False):
        self._confirm(confirmed)
        body = _write_fields(title, start, end)
        self._fresh(event_id, version)
        raw = self.transport.patch_event(PRIMARY, event_id, body,
                                         if_match=version, send_updates="none")
        return self._owned_result(raw, event_id)

    def cancel(self, event_id, version, *, confirmed=False):
        self._confirm(confirmed)
        self._fresh(event_id, version)
        self.transport.delete_event(PRIMARY, event_id, if_match=version, send_updates="none")

    def invite_fixture(self, event_id, version, addresses, *, confirmed=False, before_send=None):
        """Exercise attendee notification semantics only with a synthetic transport."""
        self._confirm(confirmed)
        if getattr(self.transport, "fixture_notifications", False) is not True:
            raise Rejected(403, "Отправка приглашений выключена.")
        if (not isinstance(addresses, list) or not 1 <= len(addresses) <= 10
                or any(not isinstance(value, str) or len(value) > 254
                       or not _FIXTURE_EMAIL.fullmatch(value)
                       for value in addresses)):
            raise Rejected(400, "Допустимы только синтетические адреса в зоне .test.")
        self._authorize()
        _event_id(event_id, status=400)
        raw = self.transport.get_event(PRIMARY, event_id)
        event = self._owned_result(raw, event_id)
        if raw.get("recurrence") or raw.get("recurringEventId") or raw.get("attendeesOmitted"):
            raise Rejected(409, "Нужен отдельный сценарий для серии или неполного списка участников.")
        attendees = raw.get("attendees", [])
        if not isinstance(attendees, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("email"), str) for item in attendees
        ):
            raise Rejected(502, "Календарь вернул недопустимый список участников.")
        known = {item["email"].casefold() for item in attendees}
        # Even existing guests must be synthetic when asking a provider to notify all.
        if any(not email.endswith(".test") for email in known):
            raise Rejected(403, "В событии есть адреса вне тестового контура.")
        requested = dict.fromkeys(address.casefold() for address in addresses)
        additions = [{"email": email} for email in requested if email not in known]
        if not additions:
            return event
        if event.version != version:
            raise Rejected(409, "Событие уже изменилось. Обновите календарь.")
        if before_send is not None:
            before_send(event, tuple(item["email"] for item in additions))
        updated = self.transport.patch_event(PRIMARY, event_id, {"attendees": [*attendees, *additions]},
                                             if_match=version, send_updates="all")
        result = self._owned_result(updated, event_id)
        returned = updated.get("attendees")
        if (result.version == version or updated.get("attendeesOmitted")
                or not isinstance(returned, list) or any(
                    not isinstance(item, dict) or not isinstance(item.get("email"), str)
                    for item in returned
                ) or not (known | requested.keys()) <= {item["email"].casefold() for item in returned}):
            raise Rejected(502, "Тестовый календарь не подтвердил список участников.")
        return result

    def attach_telemost(self, event_id, version, link, *, confirmed=False):
        self._confirm(confirmed)
        safe = _telemost_url(link)
        raw, event = self._fresh(event_id, version)
        if raw.get("conferenceData") or raw.get("hangoutLink"):
            raise Rejected(409, "У события уже настроена конференция.")
        description = raw.get("description", "")
        if not isinstance(description, str):
            raise Rejected(502, "Календарь вернул недопустимое описание.")
        previous = set(_MEETING_URL.findall(html.unescape(description)))
        if previous == {safe}:
            return event
        if previous:
            raise Rejected(409, "В событии уже есть другая ссылка Телемоста.")
        addition = f'🔗 Яндекс Телемост: <a href="{safe}">{safe}</a>'
        body = {"description": description + ("\n\n" if description else "") + addition}
        updated = self.transport.patch_event(PRIMARY, event_id, body,
                                             if_match=version, send_updates="none")
        return self._owned_result(updated, event_id)
