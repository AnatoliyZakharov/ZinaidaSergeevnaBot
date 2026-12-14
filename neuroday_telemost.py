"""One automatic Telemost pass with durable creation receipts."""
from datetime import datetime, timedelta, timezone
import re

from demo_core import Rejected
from neuroday_google_calendar import _telemost_url, normalize
from neuroday_imports import _external_key

# A description or venue linking to any existing conference is enough to skip.
CONFERENCE = re.compile(
    r"https?://[^\s<>'\"]*(?:meet\.google|zoom\.us|teams\.microsoft|telemost\.yandex|meet\.jitsi|webinar\.ru)",
    re.IGNORECASE,
)


def prepare(workspace):
    with workspace.connect(write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS web_telemost_receipt (
            space INTEGER NOT NULL REFERENCES spaces(id), event TEXT NOT NULL,
            link TEXT NOT NULL DEFAULT '', attached INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(space,event))""")


def reconcile(workspace, account, calendar, event_id, *, create_conference, guard):
    """Reuse a confirmed URL on retry. An uncertain create is never resent."""
    workspace.require_fixture_writes()
    if not callable(create_conference) or not callable(guard):
        raise TypeError("A confirmed transport and workspace guard are required")
    with workspace.connect() as db:
        guard(db)
    raw = calendar.owned_event(event_id)
    event = normalize(raw)
    if event.all_day or event.recurring_id or raw.get("attendees") or raw.get("attendeesOmitted"):
        return "unsupported"
    if (raw.get("conferenceData") or raw.get("hangoutLink")
            or any(CONFERENCE.search(str(raw.get(field) or "")) for field in ("description", "location"))):
        return "already_has_link"
    key = _external_key("telemost-event", calendar.subject, calendar.calendar_id, event_id)
    with workspace.connect(write=True) as db:
        guard(db)
        space = workspace.actor(db, account)["space"]
        record = db.execute("SELECT link,attached FROM web_telemost_receipt WHERE space=? AND event=?",
                            (space, key)).fetchone()
        if record is None:
            db.execute("INSERT INTO web_telemost_receipt(space,event) VALUES (?,?)", (space, key))
        elif record["attached"] or not record["link"]:
            return "already_attached" if record["attached"] else "uncertain_create"

    if record is None:
        # Keep the pre-send receipt even if the request times out or returns an invalid URL.
        with workspace.connect() as db:
            guard(db)
        link = _telemost_url(create_conference())
        with workspace.connect(write=True) as db:
            guard(db)
            db.execute("UPDATE web_telemost_receipt SET link=? WHERE space=? AND event=?",
                       (link, space, key))
    else:
        link = record["link"]
    with workspace.connect() as db:
        guard(db)
    calendar.attach_telemost(event_id, event.version, link, confirmed=True)
    with workspace.connect(write=True) as db:
        guard(db)
        db.execute("UPDATE web_telemost_receipt SET attached=1 WHERE space=? AND event=?", (space, key))
    return "attached"


def process_upcoming(workspace, account, calendar, *, create_conference, guard, now=None):
    """Run one bounded automatic pass over upcoming owned Calendar rows."""
    workspace.require_fixture_writes()
    if not callable(guard):
        raise TypeError("A workspace guard is required")
    with workspace.connect() as db:
        guard(db)
    clock = now or datetime.now(timezone.utc)
    horizon = clock + timedelta(days=2)
    upcoming = []
    for event in calendar.sync().events:
        if not event.all_day and not event.recurring_id:
            starts = datetime.fromisoformat(event.start)
            if clock <= starts < horizon:
                upcoming.append((starts, event.id))
    results = {}
    for _, event_id in sorted(upcoming)[:20]:
        outcome = reconcile(workspace, account, calendar, event_id,
                            create_conference=create_conference, guard=guard)
        results[outcome] = results.get(outcome, 0) + 1
    return results
