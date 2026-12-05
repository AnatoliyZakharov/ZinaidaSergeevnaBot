"""Pure MYmeet payload parsing shared by the bot and the isolated Web adapter."""
import json
import logging
from datetime import datetime, timezone

logger = logging.getLogger("mymeet_sync")


def _extract_tasks(protocol: dict | None) -> list:
    if not protocol:
        return []
    tasks = []
    try:
        templates = (
            protocol.get("followup_v2", {})
                    .get("templates", [])
        )
        for tmpl in templates:
            for entity in tmpl.get("entities", []):
                if entity.get("name") != "tasks":
                    continue
                raw   = entity.get("html_text", [])
                items = raw if isinstance(raw, list) else json.loads(raw or "[]")
                for item in items:
                    # assignee is an object {"speaker": "Name", ...}
                    assignee_raw = item.get("assignee") or item.get("responsible") or {}
                    if isinstance(assignee_raw, dict):
                        assignee = assignee_raw.get("speaker", "").strip()
                    else:
                        assignee = str(assignee_raw).strip()

                    assignee_email = assignee_raw.get("email") if isinstance(assignee_raw, dict) else None
                    assigner = item.get("assigner")
                    if isinstance(assigner, dict):
                        assigner = assigner.get("speaker")
                    tasks.append({
                        "assignee_email": assignee_email,
                        "assigner": assigner.strip() if isinstance(assigner, str) else "",
                        "id":       item.get("id", ""),
                        "name":     (item.get("task") or item.get("name") or
                                     item.get("text") or "").strip(),
                        "assignee": assignee,
                        "deadline": (item.get("deadline") or
                                     item.get("due_date") or "").strip(),
                        "done":     bool(item.get("done") or item.get("is_done") or
                                         item.get("status") == "done"),
                    })
    except Exception as e:
        logger.debug("Task extraction error: %s", type(e).__name__)
    return tasks


def _meeting_ts_ms(m: dict) -> int | None:
    """Return meeting start time in UTC milliseconds.
    Priority: startTime -> date -> createdAt -> None.
    Returns None when no parseable date found (meeting excluded from sync)."""
    for field in ("startTime", "date", "createdAt"):
        v = m.get(field)
        if not v:
            continue
        if isinstance(v, (int, float)) and v > 1e10:
            return int(v)
        if isinstance(v, str):
            try:
                ts = int(v)
                if ts > 1e10:
                    return ts
            except ValueError:
                pass
            for fmt in (
                "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ",
                "%Y-%m-%dT%H:%M:%S", "%a, %d %b %Y %H:%M:%S GMT", "%Y-%m-%d",
            ):
                try:
                    dt = datetime.strptime(v.replace(" GMT", ""), fmt.replace(" GMT", ""))
                    return int(dt.replace(tzinfo=timezone.utc).timestamp() * 1000)
                except ValueError:
                    pass
    return None


def _extract_gcal_event_id(m: dict) -> str | None:
    """Try to extract a Google Calendar event ID from a MYmeet meeting object.

    Checks field paths MYmeet is known to embed based on existing API patterns
    (same paths used in _is_organizer for organizer look-ups).
    Returns None when no GCal event ID is found -- do not invent field names.
    """
    for field in ("calendarEventId", "googleEventId", "gcalEventId",
                  "calendar_event_id", "google_event_id", "eventId"):
        v = m.get(field)
        if v and isinstance(v, str):
            return v
    for path in (
        ("calendarEvent", "id"),
        ("event", "id"),
        ("calendar", "id"),
        ("meetingData", "eventId"),
        ("meetingData", "id"),
    ):
        obj = m
        for key in path:
            obj = obj.get(key) if isinstance(obj, dict) else None
        if obj and isinstance(obj, str):
            return obj
    return None


def explicit_google_event_id(meeting):
    """Treat only unambiguous fields explicitly identifying a Calendar event as proof."""
    ids = {value for key in ("googleEventId", "gcalEventId", "google_event_id",
                            "calendarEventId", "calendar_event_id")
           if isinstance(value := meeting.get(key), str) and value}
    return next(iter(ids)) if len(ids) == 1 else None
