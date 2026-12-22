"""Normalize trusted provider responses before importing them into Neuroday.

These functions accept data from server-side adapters only. They do not authenticate
a webhook, resolve an account binding, read deployment credentials, or persist data.
"""
import hashlib
import json
from datetime import date, datetime, timezone

from demo_core import Rejected
from mymeet_payload import _extract_tasks, _meeting_ts_ms
from my_tasks import ST_IN_WORK, ST_UNVERIFIED, reject_deferred_mymeet_mode


def explicit_google_event_id(meeting):
    """Treat only unambiguous fields explicitly identifying a Calendar event as proof.

    Web-only helper: kept out of the shared bot module ``mymeet_payload`` so the
    Telegram bot image does not change.
    """
    ids = {value for key in ("googleEventId", "gcalEventId", "google_event_id",
                            "calendarEventId", "calendar_event_id")
           if isinstance(value := meeting.get(key), str) and value}
    return next(iter(ids)) if len(ids) == 1 else None


def _external_key(source, *parts):
    encoded = json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode()
    return f"{source}:{hashlib.sha256(encoded).hexdigest()}"


def _clean(value, limit=160):
    return value.strip()[:limit] if isinstance(value, str) else ""


def _date_only(value):
    try:
        if len(value) == 10:
            return date.fromisoformat(value).isoformat()
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
    except (TypeError, ValueError, AttributeError):
        return ""


def telegram_task(*, bot_id, bound_actor, private_chat, sender, update_id, title):
    """Build a task from a verified private update and a server-resolved binding."""
    if (type(bound_actor) is not int or bound_actor <= 0
            or type(private_chat) is not int or type(sender) is not int
            or private_chat != bound_actor or sender != bound_actor):
        raise Rejected(403, "Привязка Telegram не подтверждена.")
    if type(bot_id) is not int or bot_id <= 0 or type(update_id) is not int or update_id < 0:
        raise Rejected(400, "Недопустимое событие Telegram.")
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > 160:
        raise Rejected(400, "Недопустимое название задачи.")
    return {"external_id": _external_key("telegram", bot_id, sender, update_id),
            "title": title.strip(), "source": "Telegram", "status": ST_IN_WORK}



def _complete_protocol_tasks(protocol):
    """Parse every task item or reject the whole protocol.

    The shared bot parser ``mymeet_payload._extract_tasks`` swallows any error and
    returns the tasks gathered so far. A malformed item in the middle would then be
    committed as a silently incomplete import, so Web validates the exact shape the
    parser walks and checks that nothing was dropped. The bot module is unchanged.
    """
    bad = Rejected(502, "MYmeet вернул протокол в неожиданном формате.")
    followup = protocol.get("followup_v2", {})
    templates = followup.get("templates", []) if isinstance(followup, dict) else None
    if not isinstance(templates, list):
        raise bad
    expected = 0
    for template in templates:
        entities = template.get("entities", []) if isinstance(template, dict) else None
        if not isinstance(entities, list):
            raise bad
        for entity in entities:
            if not isinstance(entity, dict):
                raise bad
            if entity.get("name") != "tasks":
                continue
            raw = entity.get("html_text", [])
            if isinstance(raw, list):
                items = raw
            elif isinstance(raw, str) or raw is None:
                try:
                    items = json.loads(raw or "[]")
                except (ValueError, RecursionError):
                    raise bad from None
            else:
                raise bad
            if not isinstance(items, list):
                raise bad
            for item in items:
                if not isinstance(item, dict):
                    raise bad
                assignee = item.get("assignee") or item.get("responsible") or {}
                if isinstance(assignee, dict) and not isinstance(assignee.get("speaker", ""), str):
                    raise bad
                for fields in (("task", "name", "text"), ("deadline", "due_date")):
                    value = next((item.get(field) for field in fields if item.get(field)), "")
                    if not isinstance(value, str):
                        raise bad
            expected += len(items)
    parsed = _extract_tasks(protocol)
    if len(parsed) != expected:
        raise bad
    return parsed

def mymeet_protocol(meeting, owned_event, fetch_protocol, *, assigned_only=False):
    """Fetch and normalize one owned meeting with an exact primary-calendar match.

    The meeting, Calendar event and fetch function come from the authenticated
    user's server-side connections. Missing or ambiguous ownership fails closed.
    """
    reject_deferred_mymeet_mode(assigned_only)

    if not isinstance(meeting, dict):
        raise Rejected(502, "MYmeet вернул встречу в неожиданном формате.")
    event_id = explicit_google_event_id(meeting)
    if (not event_id or not isinstance(owned_event, dict)
            or owned_event.get("id") != event_id or owned_event.get("status") == "cancelled"):
        return None
    organizer = owned_event.get("organizer")
    if not isinstance(organizer, dict) or organizer.get("self") is not True:
        return None

    meeting_id = meeting.get("id") or meeting.get("meetingId") or meeting.get("meeting_id")
    title = _clean(meeting.get("name") or meeting.get("title") or meeting.get("meetingName"))
    if not isinstance(meeting_id, str) or not 1 <= len(meeting_id) <= 256 or not title:
        return None
    try:
        timestamp = _meeting_ts_ms(meeting)
        if timestamp is None:
            return None
        meeting_date = datetime.fromtimestamp(timestamp / 1000, timezone.utc).date().isoformat()
    except (ValueError, OverflowError, OSError):
        return None

    protocol = fetch_protocol(meeting_id)
    if protocol is None:
        return None
    if not isinstance(protocol, dict):
        raise Rejected(502, "MYmeet вернул протокол в неожиданном формате.")

    tasks = {}
    for task in _complete_protocol_tasks(protocol):
        task_id = task["id"]
        task_title = _clean(task["name"])
        if not task_title or type(task_id) not in (str, int) or not 1 <= len(str(task_id)) <= 256:
            continue
        key = _external_key("mymeet", meeting_id, str(task_id))
        normalized = {
            "external_id": key, "title": task_title, "source": "MYmeet",
            "status": ST_UNVERIFIED, "assignee": _clean(task["assignee"]),
            "assigner": _clean(task["assigner"]), "due": _date_only(task["deadline"]),
        }
        if key in tasks and tasks[key] != normalized:
            raise Rejected(502, "MYmeet вернул разные поручения с одним идентификатором.")
        tasks[key] = normalized

    return {
        "external_id": _external_key("mymeet", meeting_id),
        "title": title, "meeting_date": meeting_date, "calendar_event_id": event_id,
        "series_id": _clean(owned_event.get("recurringEventId"), 256),
        "organizer": _clean(organizer.get("displayName") or organizer.get("email")),
        "tasks": list(tasks.values()),
    }
