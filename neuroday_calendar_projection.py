"""Transactional owned Calendar mirror, independent of local Web meetings.

Callers must resolve the Google subject and primary Calendar server-side.
Projected items are read-only and never enter the local schedule table.
"""
from dataclasses import astuple
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from demo_core import Rejected
from neuroday_google_calendar import Event, SyncState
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


def _events(db, space):
    return tuple(Event(
        row["provider_id"], row["etag"], row["title"], row["starts_at"], row["ends_at"],
        bool(row["all_day"]), row["time_zone"], row["recurring_id"], row["original_start"],
    ) for row in db.execute("""SELECT * FROM web_google_calendar_events
        WHERE space=? ORDER BY provider_id""", (space,)))


def _checkpoint(db, space):
    return db.execute("""SELECT binding,cursor,revision FROM web_google_calendar_sync
        WHERE space=?""", (space,)).fetchone()


def refresh(workspace, account, calendar, *, guard=None):
    """Read all pages outside the DB transaction and commit by checkpoint CAS."""
    subject, calendar_id = calendar.subject, calendar.calendar_id
    binding = _external_key("google-calendar-binding", subject, calendar_id)
    with workspace.connect() as db:
        db.execute("BEGIN")
        space = workspace.actor(db, account)["space"]
        current = _checkpoint(db, space)
        if current is not None and current["binding"] != binding:
            raise Rejected(409, "Пространство привязано к другому основному календарю.")
        previous = (SyncState(subject, calendar_id, current["cursor"], _events(db, space))
                    if current is not None else None)

    result = calendar.sync(previous)
    if not isinstance(result, SyncState) or (result.subject, result.calendar_id) != (subject, calendar_id):
        raise Rejected(502, "Календарь вернул снимок для другой привязки.")

    with workspace.connect(write=True) as db:
        if guard is not None:
            guard(db)
        if workspace.actor(db, account)["space"] != space or _checkpoint(db, space) != current:
            raise Rejected(409, "Данные календаря уже обновились. Повторите синхронизацию.")
        if current is None:
            db.execute("INSERT INTO web_google_calendar_sync VALUES (?,?,?,1)",
                       (space, binding, result.cursor))
        elif result.cursor == previous.cursor and result.events == previous.events:
            return {"events": len(result.events)}
        else:
            db.execute("""UPDATE web_google_calendar_sync SET cursor=?, revision=revision+1
                WHERE space=?""", (result.cursor, space))
        db.execute("DELETE FROM web_google_calendar_events WHERE space=?", (space,))
        db.executemany("""INSERT INTO web_google_calendar_events
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
                       ((space, *astuple(event)) for event in result.events))
    return {"events": len(result.events)}


def items(workspace, account, *, subject, calendar_id, display_timezone):
    """Return display and canonical bounds for the caller's verified binding."""
    try:
        display_zone = ZoneInfo(display_timezone)
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        raise Rejected(400, "Проверьте часовой пояс календаря.") from None
    binding = _external_key("google-calendar-binding", subject, calendar_id)
    with workspace.connect() as db:
        db.execute("BEGIN")
        space = workspace.actor(db, account)["space"]
        current = _checkpoint(db, space)
        events = _events(db, space) if current is not None and current["binding"] == binding else ()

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
        "visibility": "personal",
        "read_only": True,
    } for event in events]
    return sorted(projected, key=lambda row: (row["starts_at"], row["id"]))
