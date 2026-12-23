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


SLOTS = re.compile(r"свободные слоты(?: на (сегодня|завтра|\d{4}-\d{2}-\d{2}))?", re.IGNORECASE)


def _event_interval(item, zone):
    def instant(canonical, local):
        raw = item.get(canonical) or item.get(local)
        if raw is None:
            return None
        dt = datetime.fromisoformat(raw)
        if dt.utcoffset() is None:
            dt = dt.replace(tzinfo=zone)
        return dt.astimezone(timezone.utc)

    try:
        if item.get("all_day"):
            return tuple(datetime.combine(date.fromisoformat(item[key]), time.min, zone).astimezone(timezone.utc)
                         for key in ("canonical_start", "canonical_end"))
        return instant("canonical_start", "starts_at"), instant("canonical_end", "ends_at")
    except (KeyError, TypeError, ValueError, OverflowError):
        return None, None


def _event_in_day(item, zone, from_utc, to_utc):
    start, end = _event_interval(item, zone)
    if start is None:
        return False
    if end is None or end <= start:
        return from_utc <= start < to_utc
    return start < to_utc and end > from_utc


def free_slots(rows, day, zone, work_start, work_end):
    start, end = (datetime.combine(day, time.fromisoformat(value), zone).astimezone(timezone.utc)
                  for value in (work_start, work_end))
    start_day = datetime.combine(day, time.min, zone).astimezone(timezone.utc)
    busy = []
    for row in rows:
        first, last = _event_interval(row, zone)
        if first is None or first >= end:
            continue
        if last is None or last <= first:
            if first >= start_day:
                return None
            continue
        if last > start:
            busy.append((max(first, start), min(last, end)))
    cursor, slots = start, []
    for first, last in sorted(busy + [(end, end)]):
        if first - cursor >= timedelta(minutes=30):
            slots.append((cursor.astimezone(zone), first.astimezone(zone)))
        cursor = max(cursor, last)
    return slots


def execute(workspace, account, command, request_id=None, *, now=None, guard=None,
            display_timezone=None, filter_tasks=None, workspace_reader=None, slot_reader=None, business_hours=None):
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
        count = sum(_event_in_day(item, zone, start, end) for item in read("schedule"))
        return {"message": f"Встреч на {today.isoformat()}: {count}."}
    slots_command = SLOTS.fullmatch(mode)
    if slot_reader is not None and slots_command:
        zone = ZoneInfo(display_timezone or get(workspace, account)["timezone"])
        day = (now or datetime.now(zone)).astimezone(zone).date()
        requested = slots_command[1]
        if requested == "завтра":
            day += timedelta(days=1)
        elif requested and requested != "сегодня":
            try:
                day = date.fromisoformat(requested)
            except ValueError:
                raise Rejected(400, "Укажите дату в формате ГГГГ-ММ-ДД.") from None
        if not 1900 <= day.year <= 2200:
            raise Rejected(400, "Дата вне поддерживаемого диапазона.")
        slots = free_slots(slot_reader(day), day, zone, *business_hours)
        if slots is None:
            return {"message": "В расписании есть встреча без окончания. Уточните её время."}
        if not slots:
            return {"message": f"Свободных слотов от 30 минут на {day.isoformat()} нет."}
        times = ", ".join(f"{start:%H:%M}–{end:%H:%M}" for start, end in slots)
        return {"message": f"Свободные слоты по последнему расписанию на {day.isoformat()}: {times}."}
    suffix = " Для подбора времени: «Свободные слоты на завтра»." if slot_reader is not None else ""
    return {"message": "Команда не выполнена. Доступны «Покажи задачи», «Покажи расписание», "
                       "«Добавь задачу: название» и «Добавь встречу: название; дата время; окончание»." + suffix}
