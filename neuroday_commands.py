"""Shared workspace command execution without provider side effects."""
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import re
from zoneinfo import ZoneInfo

from demo_core import Rejected
import demo_workflows
from my_tasks import ST_IN_WORK
from neuroday_preferences import get

TASK = re.compile(r"(?:создай|добавь) задачу[ :]+(.+)", re.IGNORECASE)
MEETING = re.compile(r"(?:создай|добавь) встречу[ :]+([^;]+); *(\d{4}-\d{2}-\d{2} \d{2}:\d{2}); *(\d{2}:\d{2})",
                     re.IGNORECASE)


def _event_in_day(item, day, zone, from_utc, to_utc):
    if item.get("all_day"):
        try:
            return date.fromisoformat(item["canonical_start"]) <= day < date.fromisoformat(item["canonical_end"])
        except (KeyError, TypeError, ValueError):
            return False

    def instant(canonical, local):
        raw = item.get(canonical) or item.get(local)
        if raw is None:
            return None
        dt = datetime.fromisoformat(raw)
        if dt.utcoffset() is None:
            dt = dt.replace(tzinfo=zone)
        return dt.astimezone(timezone.utc)

    try:
        start = instant("canonical_start", "starts_at")
        end = instant("canonical_end", "ends_at")
    except (TypeError, ValueError, OverflowError):
        return False
    if start is None:
        return False
    if end is None or end <= start:
        return from_utc <= start < to_utc
    return start < to_utc and end > from_utc


def execute(workspace, account, command, request_id=None, *, now=None, guard=None,
            display_timezone=None, filter_tasks=None, workspace_reader=None):
    """Run a local command. An injected read source must already be account-scoped."""
    command = demo_workflows.text(command, maximum=200, required=True)
    task = TASK.fullmatch(command)
    meeting = MEETING.fullmatch(command)
    if task or meeting:
        if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9-]{36}", request_id):
            raise Rejected(400, "Недопустимый идентификатор команды.")
        receipt = (request_id, hashlib.sha256(command.encode()).hexdigest())
        if task:
            item_id = demo_workflows.task(workspace, account, "create", {"title": task[1]}, receipt=receipt, guard=guard)
            return {"created": item_id, "message": "Задача добавлена."}
        title, start, end = meeting.groups()
        start = start.replace(" ", "T")
        end = start[:11] + end
        item_id = demo_workflows.meeting(workspace, account,
                                         {"title": title, "starts_at": start, "ends_at": end}, receipt=receipt,
                                         guard=guard, display_timezone=display_timezone)
        return {"meeting": item_id, "message": "Встреча добавлена в Neuroday. Приглашения не отправлены."}
    def read(kind):
        if workspace_reader is not None:
            return workspace_reader(kind)
        return demo_workflows.snapshot(workspace, account, guard=guard)[kind]

    mode = command.casefold()
    if mode == "покажи задачи":
        rows = read("tasks")
        count = sum(item["status"] == ST_IN_WORK for item in (filter_tasks(rows) if filter_tasks else rows))
        return {"message": f"Задач в работе: {count}."}
    if mode in {"покажи расписание", "расписание на сегодня"}:
        zone = ZoneInfo(display_timezone or get(workspace, account)["timezone"])
        today = (now or datetime.now(zone)).astimezone(zone).date()
        start = datetime.combine(today, time.min, zone).astimezone(timezone.utc)
        end = datetime.combine(today + timedelta(days=1), time.min, zone).astimezone(timezone.utc)
        count = sum(_event_in_day(item, today, zone, start, end) for item in read("schedule"))
        return {"message": f"Встреч на {today.isoformat()}: {count}."}
    return {"message": "Команда не выполнена. Доступны «Покажи задачи», «Покажи расписание», "
                       "«Добавь задачу: название» и «Добавь встречу: название; дата время; окончание»."}
