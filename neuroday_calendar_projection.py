"""Transactional owned Calendar mirror, independent of local Web meetings.

Callers must resolve the Google subject and primary Calendar server-side.
Projected items are read-only and never enter the local schedule table.
"""
import json
from dataclasses import asdict, astuple
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from demo_core import Rejected
from neuroday_google_calendar import Event, MeetingDetails, SyncState
from neuroday_imports import _external_key


def prepare(workspace):
    with workspace.connect(write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS web_google_calendar_sync (
            space INTEGER PRIMARY KEY REFERENCES spaces(id) ON DELETE CASCADE,
            binding TEXT NOT NULL, cursor TEXT NOT NULL, revision INTEGER NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS web_google_calendar_events (
            space INTEGER NOT NULL REFERENCES web_google_calendar_sync(space) ON DELETE CASCADE,
            provider_id TEXT NOT NULL, etag TEXT NOT NULL, title TEXT NOT NULL,
            starts_at TEXT NOT NULL, ends_at TEXT NOT NULL, all_day INTEGER NOT NULL,
            time_zone TEXT, recurring_id TEXT, original_start TEXT,
            PRIMARY KEY (space, provider_id)
        )""")

        db.execute("""CREATE TABLE IF NOT EXISTS web_google_calendar_real_sync (
            space INTEGER PRIMARY KEY REFERENCES spaces(id) ON DELETE CASCADE,
            binding TEXT NOT NULL, cursor TEXT NOT NULL, revision INTEGER NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS web_google_calendar_real_events (
            space INTEGER NOT NULL REFERENCES web_google_calendar_real_sync(space) ON DELETE CASCADE,
            provider_id TEXT NOT NULL, payload TEXT NOT NULL,
            PRIMARY KEY (space, provider_id)
        )""")


def disconnect(db, space):
    """Clear both mirrors after the owning account disconnects Calendar."""
    for checkpoint in ("web_google_calendar_real_sync", "web_google_calendar_sync"):
        db.execute(f"DELETE FROM {checkpoint} WHERE space=?", (space,))


def _events(db, space, include_received, *, where="1", params=(), order="provider_id"):
    # SQL fragments are internal, with external values passed as parameters.
    query = "WHERE space=? AND (" + where + ") ORDER BY " + order
    arguments = (space, *params)
    if include_received:
        events = []
        for row in db.execute("SELECT payload FROM web_google_calendar_real_events " + query, arguments):
            fields = json.loads(row["payload"])
            details = fields.pop("details")
            if details is not None:
                details["attendees"] = tuple(details["attendees"])
                details = MeetingDetails(**details)
            events.append(Event(**fields, details=details))
        return tuple(events)
    return tuple(Event(
        row["provider_id"], row["etag"], row["title"], row["starts_at"], row["ends_at"],
        bool(row["all_day"]), row["time_zone"], row["recurring_id"], row["original_start"],
    ) for row in db.execute("SELECT * FROM web_google_calendar_events " + query, arguments))


def _checkpoint_table(include_received):
    return "web_google_calendar_real_sync" if include_received else "web_google_calendar_sync"


def _checkpoint(db, space, include_received):
    return db.execute(f"SELECT binding,cursor,revision FROM {_checkpoint_table(include_received)} "
                      "WHERE space=?", (space,)).fetchone()


def refresh(workspace, account, calendar, *, guard=None):
    """Read all pages outside the DB transaction and commit by checkpoint CAS."""
    subject, calendar_id = calendar.subject, calendar.calendar_id
    include_received = getattr(calendar, "include_received", False) is True
    binding = _external_key("google-calendar-binding", subject, calendar_id)
    with workspace.connect() as db:
        db.execute("BEGIN")
        space = workspace.actor(db, account)["space"]
        current = _checkpoint(db, space, include_received)
        if current is not None and current["binding"] != binding:
            raise Rejected(409, "Пространство привязано к другому основному календарю.")
        previous = (SyncState(subject, calendar_id, current["cursor"], _events(db, space, include_received))
                    if current is not None else None)

    result = calendar.sync(previous)
    if not isinstance(result, SyncState) or (result.subject, result.calendar_id) != (subject, calendar_id):
        raise Rejected(502, "Календарь вернул снимок для другой привязки.")

    with workspace.connect(write=True) as db:
        if guard is not None:
            guard(db)
        if workspace.actor(db, account)["space"] != space or _checkpoint(db, space, include_received) != current:
            raise Rejected(409, "Данные календаря уже обновились. Повторите синхронизацию.")
        checkpoint = _checkpoint_table(include_received)
        if current is None:
            db.execute(f"INSERT INTO {checkpoint} VALUES (?,?,?,1)",
                       (space, binding, result.cursor))
        elif result.cursor == previous.cursor and result.events == previous.events:
            return {"events": len(result.events)}
        else:
            db.execute(f"UPDATE {checkpoint} SET cursor=?, revision=revision+1 WHERE space=?",
                       (result.cursor, space))
        if include_received:
            db.execute("DELETE FROM web_google_calendar_real_events WHERE space=?", (space,))
            db.executemany("INSERT INTO web_google_calendar_real_events VALUES (?,?,?)",
                           ((space, event.id, json.dumps(asdict(event), ensure_ascii=False))
                            for event in result.events))
        else:
            db.execute("DELETE FROM web_google_calendar_events WHERE space=?", (space,))
            db.executemany("INSERT INTO web_google_calendar_events VALUES (?,?,?,?,?,?,?,?,?,?)",
                           ((space, *astuple(event)[:-1]) for event in result.events))
    return {"events": len(result.events)}


def _window_events(db, space, include_received, view, week_start, now, zone):
    if view is None:
        return _events(db, space, include_received)
    local_start = week_start if view == "week" else now.astimezone(zone).date()
    local_end = local_start + timedelta(days=7 if view == "week" else 1)
    utc_start = datetime.combine(local_start, time.min, zone).astimezone(timezone.utc)
    utc_end = datetime.combine(local_end, time.min, zone).astimezone(timezone.utc)
    # Event instants are normalized to UTC ISO elsewhere. Use date margins for
    # a cheap superset in SQLite, then compare exact bounds in the chosen zone.
    broad_start = (utc_start.date() - timedelta(days=1)).isoformat()
    broad_end = (utc_end.date() + timedelta(days=1)).isoformat()
    all_day, starts, ends = (("json_extract(payload,'$.all_day')",
                              "json_extract(payload,'$.start')",
                              "json_extract(payload,'$.end')") if include_received else
                            ("all_day", "starts_at", "ends_at"))
    candidates = _events(
        db, space, include_received,
        where=f"({all_day}=1 AND {starts}<? AND {ends}>?) OR ({all_day}=0 AND {starts}<? AND {ends}>?)",
        params=(local_end.isoformat(), local_start.isoformat(), broad_end, broad_start),
    )
    selected = {
        event.id: event for event in candidates
        if event.all_day or (datetime.fromisoformat(event.start) < utc_end
                             and datetime.fromisoformat(event.end) > utc_start)
    }
    if view == "day":
        upcoming = _events(
            db, space, include_received,
            where=f"{all_day}=0 AND {starts}>=?",
            params=(now.astimezone(timezone.utc).isoformat(),),
            order=f"{starts}, provider_id LIMIT 1",
        )
        for event in upcoming:
            selected[event.id] = event
    return selected.values()


def provider_event_id(db, space, subject, calendar_id, public_id):
    binding = _external_key("google-calendar-binding", subject, calendar_id)
    checkpoint = _checkpoint(db, space, True)
    if checkpoint is None or checkpoint["binding"] != binding:
        return None
    return next((row[0] for row in db.execute(
        "SELECT provider_id FROM web_google_calendar_real_events WHERE space=?", (space,)
    ) if _external_key("google-calendar", binding, row[0]) == public_id), None)


def items(workspace, account, *, subject, calendar_id, display_timezone,
          include_received=False, guard=None, view=None, week_start=None, now=None, fixture_refs=False):
    """Return scoped events, optionally limited to a displayed day or week."""
    if fixture_refs:
        workspace.require_fixture_writes()
    if view not in (None, "none", "day", "week") or (
        view == "week" and (type(week_start) is not date or not 1900 <= week_start.year <= 2200)
    ):
        raise Rejected(400, "Недопустимый диапазон календаря.")
    if view == "none":
        return []
    if view == "day":
        now = now if now is not None else datetime.now(timezone.utc)
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise ValueError("An aware datetime is required.")
    try:
        display_zone = ZoneInfo(display_timezone)
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        raise Rejected(400, "Проверьте часовой пояс календаря.") from None
    binding = _external_key("google-calendar-binding", subject, calendar_id)
    with workspace.connect() as db:
        db.execute("BEGIN")
        if guard is not None and not guard(db):
            return []
        space = workspace.actor(db, account)["space"]
        current = _checkpoint(db, space, include_received)
        events = (_window_events(db, space, include_received, view, week_start, now, display_zone)
                  if current is not None and current["binding"] == binding else ())

    def display(value, all_day):
        if all_day:
            return value + "T00:00"
        return datetime.fromisoformat(value).astimezone(display_zone).isoformat(timespec="minutes")[:16]

    projected = [{
        "id": _external_key("google-calendar", binding, event.id),
        "title": event.title,
        "starts_at": display(event.start, event.all_day),
        "ends_at": display(event.end, event.all_day),
        "canonical_start": event.start,
        "canonical_end": event.end,
        "all_day": event.all_day,
        "time_zone": event.time_zone,
        "source": "Google Calendar",
        "visibility": "work" if include_received else "personal",
        "read_only": True,
        **({"fixtureEventId": event.id, "fixtureRevision": event.version} if fixture_refs else {}),
        **({
            "organizer": event.details.organizer,
            "attendees": ", ".join(event.details.attendees),
            "join_url": event.details.join_url,
        } if event.details is not None else {}),
    } for event in events]
    return sorted(projected, key=lambda row: (row["starts_at"], row["id"]))
