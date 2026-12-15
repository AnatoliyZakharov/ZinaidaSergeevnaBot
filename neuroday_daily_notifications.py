"""Plain-text daily notifications built from a scoped synthetic workspace."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from demo_core import Rejected
from demo_workflows import snapshot
from my_tasks import ST_DONE, ST_IN_WORK, ST_OVERDUE
from neuroday_daily_jobs import claim, prepare as prepare_jobs
from neuroday_daily_runner import Dispatch, run_due
from neuroday_imports import _external_key
from neuroday_preferences import get
from neuroday_telegram_link import assert_binding, resolve_binding

NOTIFICATIONS = {"morning": "План на день", "evening": "Итоги дня"}
LIST_LIMIT = 7
TITLE_LIMIT = 120


@dataclass(frozen=True)
class Notification:
    account: int
    job: str
    day: str
    timezone_name: str
    idempotency_key: str
    text: str


def _title(value):
    clean = "".join(char for char in " ".join(value.split()) if char.isprintable())
    return clean[:TITLE_LIMIT] or "Без названия"


def _event_bound(event, canonical, legacy, zone):
    value = event.get(canonical) or event.get(legacy)
    if value is None:
        return None
    bound = datetime.fromisoformat(value)
    return bound.astimezone(zone) if bound.utcoffset() is not None else bound.replace(tzinfo=zone)


def _meetings(rows, day, zone):
    start_day = datetime.combine(day, time.min, zone)
    end_day = datetime.combine(day + timedelta(days=1), time.min, zone)
    meetings = []
    for row in rows:
        try:
            if row.get("all_day"):
                start = date.fromisoformat(row["canonical_start"])
                end = date.fromisoformat(row["canonical_end"])
                if start <= day < end:
                    meetings.append((start_day, "Весь день", _title(row["title"])))
                continue
            start = _event_bound(row, "canonical_start", "starts_at", zone)
            end = _event_bound(row, "canonical_end", "ends_at", zone)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if start is None or start >= end_day or not (start >= start_day or end and end > start_day):
            continue
        if start < start_day:
            label = "До " + end.strftime("%H:%M") if end < end_day else "Продолжается"
        else:
            label = start.strftime("%H:%M")
        meetings.append((start, label, _title(row["title"])))
    return sorted(meetings, key=lambda meeting: meeting[0].astimezone(timezone.utc))


def _summary(dispatch, data):
    day = date.fromisoformat(dispatch.day)
    zone = ZoneInfo(dispatch.timezone_name)
    meetings = _meetings(data["schedule"], day, zone)
    tasks = [row for row in data["tasks"] if row["status"] in {ST_IN_WORK, ST_OVERDUE}]
    tasks.sort(key=lambda row: (not row["due"], row["due"], row["id"]))
    lines = [NOTIFICATIONS[dispatch.job] + " · " + day.strftime("%d.%m.%Y"),
             f"Встречи ({len(meetings)})"]
    lines.extend(f"• {label} · {title}" for _, label, title in meetings[:LIST_LIMIT])
    if len(meetings) > LIST_LIMIT:
        lines.append(f"Ещё встреч: {len(meetings) - LIST_LIMIT}")
    lines.append(f"Задачи в работе ({len(tasks)})")
    for row in tasks[:LIST_LIMIT]:
        due = f" · срок {row['due']}" if row["due"] else ""
        lines.append(f"• {_title(row['title'])}{due}")
    if len(tasks) > LIST_LIMIT:
        lines.append(f"Ещё задач: {len(tasks) - LIST_LIMIT}")
    if dispatch.job == "evening":
        lines.append(f"Выполнено в списке: {sum(row['status'] == ST_DONE for row in data['tasks'])}")
    return "\n".join(lines)


def run_notification(workspace, account, job, *, transport, clock, guard=None):
    """Dispatch one due morning/evening notification using the account's IANA zone."""
    workspace.require_fixture_writes()
    if not isinstance(job, str) or job not in NOTIFICATIONS:
        raise Rejected(400, "Недопустимый вид уведомления.")
    if not callable(transport):
        raise TypeError("An injected notification transport is required.")
    zone_name = get(workspace, account)["timezone"]

    def deliver(dispatch):
        data = snapshot(workspace, dispatch.account, guard=guard)
        notification = Notification(dispatch.account, dispatch.job, dispatch.day,
                                    dispatch.timezone_name, dispatch.idempotency_key,
                                    _summary(dispatch, data))
        return transport(notification)

    return run_due(workspace, account, job, zone_name, transport=deliver, clock=clock)


def run_linked_telegram_notification(workspace, job, *, bot_id, private_chat, transport, clock):
    """Prepare delivery to a verified synthetic private Telegram chat."""
    workspace.require_fixture_writes()
    if not callable(transport):
        raise TypeError("An injected Telegram transport is required.")
    account, generation = resolve_binding(workspace, bot_id=bot_id, sender=private_chat,
                                          private_chat=private_chat)

    def verify(db):
        assert_binding(db, account, bot_id=bot_id, sender=private_chat,
                       private_chat=private_chat, generation=generation)

    def deliver(notification):
        with workspace.connect() as db:
            verify(db)
        return transport(bot_id, private_chat, notification)

    return run_notification(workspace, account, job, transport=deliver, clock=clock, guard=verify)

def prepare_inbox(workspace):
    workspace.require_fixture_writes()
    prepare_jobs(workspace)
    with workspace.connect(write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS web_reminder_inbox (
            receipt TEXT PRIMARY KEY, account INTEGER NOT NULL REFERENCES accounts(id),
            day TEXT NOT NULL, job TEXT NOT NULL, text TEXT NOT NULL,
            acknowledged INTEGER NOT NULL DEFAULT 0)""")


def deliver_inbox(workspace, account, job, *, now):
    workspace.require_fixture_writes()
    if job not in NOTIFICATIONS:
        raise Rejected(400, "Недопустимый вид уведомления.")
    zone_name = get(workspace, account)["timezone"]
    data = snapshot(workspace, account)

    def store(db, ticket):
        receipt = _external_key("neuroday-inbox", account, ticket.job, ticket.day)
        dispatch = Dispatch(account, ticket.job, ticket.day, zone_name, receipt, ticket.attempt)
        db.execute("""INSERT INTO web_reminder_inbox(receipt,account,day,job,text)
                      VALUES (?,?,?,?,?) ON CONFLICT(receipt) DO NOTHING""",
                   (receipt, account, ticket.day, ticket.job, _summary(dispatch, data)))

    return claim(workspace, account, job, now, zone_name, deliver_local=store) is not None


def pending_inbox(workspace, account):
    workspace.require_fixture_writes()
    with workspace.connect() as db:
        return [dict(row) for row in db.execute("""SELECT receipt,day,job,text FROM web_reminder_inbox
            WHERE account=? AND acknowledged=0 ORDER BY day, CASE job WHEN 'morning' THEN 0 ELSE 1 END
            LIMIT 30""", (account,))]


def acknowledge_inbox(workspace, account, receipt):
    workspace.require_fixture_writes()
    with workspace.connect(write=True) as db:
        if not db.execute("UPDATE web_reminder_inbox SET acknowledged=1 WHERE account=? AND receipt=?",
                          (account, receipt)).rowcount:
            raise Rejected(404, "Напоминание не найдено.")
