"""Workspace preferences, independent of production settings and event timestamps."""
import re
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from demo_core import Rejected, digest

DEVICE_LEASE = 120
DEFAULTS = {
    "workStart": "09:00",
    "workEnd": "18:00",
    "timezoneMode": "auto",
    "timezone": "Europe/Moscow",
    "navCollapsed": False,
    "revision": 0,
}


def prepare(workspace):
    with workspace.connect(write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS web_preferences (
            account INTEGER PRIMARY KEY REFERENCES accounts(id),
            work_start TEXT NOT NULL, work_end TEXT NOT NULL, mode TEXT NOT NULL,
            timezone TEXT NOT NULL, collapsed INTEGER NOT NULL,
            revision INTEGER NOT NULL, device TEXT, device_until INTEGER NOT NULL DEFAULT 0)""")


def snapshot(db, account):
    row = db.execute("SELECT * FROM web_preferences WHERE account=?", (account,)).fetchone()
    name = db.execute("SELECT name FROM accounts WHERE id=?", (account,)).fetchone()
    if name is None:
        raise Rejected(401, "Войдите в пространство.")
    if row is None:
        return {**DEFAULTS, "name": name[0]}, row
    return {
        "name": name[0], "workStart": row["work_start"], "workEnd": row["work_end"],
        "timezoneMode": row["mode"], "timezone": row["timezone"],
        "navCollapsed": bool(row["collapsed"]), "revision": row["revision"],
    }, row


def get(workspace, account):
    with workspace.connect() as db:
        return snapshot(db, account)[0]


def timezone(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_+.-]+(?:/[A-Za-z0-9_+.-]+)*", value) or len(value) > 80:
        raise Rejected(400, "Укажите часовой пояс IANA.")
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise Rejected(400, "Укажите часовой пояс IANA.") from None
    return value


def effective(value, browser_timezone=None):
    """Resolve the current device in auto mode without changing the saved profile."""
    if value["timezoneMode"] == "manual":
        return {**value, "effectiveTimezone": value["timezone"], "timezoneFallback": False}
    try:
        zone = timezone(browser_timezone)
    except Rejected:
        return {**value, "effectiveTimezone": "UTC", "timezoneFallback": True}
    return {**value, "effectiveTimezone": zone, "timezoneFallback": False}


def business_hours(start, end):
    if any(not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value, re.ASCII)
           for value in (start, end)) or start >= end:
        raise Rejected(400, "Укажите окончание рабочего дня позже начала.")
    return start, end


def save(workspace, account, payload, session, *, now=None):
    now = int(time.time()) if now is None else now
    device = digest(session)
    fields = set(payload)
    with workspace.connect(write=True) as db:
        value, row = snapshot(db, account)
        holder, expires = (row["device"], row["device_until"]) if row else (None, 0)
        if fields == {"browserTimezone"}:
            candidate = timezone(payload["browserTimezone"])
            if value["timezoneMode"] != "auto" or (holder != device and expires > now):
                return value
            changed = value["timezone"] != candidate
            value["timezone"] = candidate
            value["revision"] += changed
            holder, expires = device, now + DEVICE_LEASE
        else:
            if type(payload.get("revision")) is not int or payload["revision"] != value["revision"]:
                raise Rejected(409, "Настройки изменились. Обновите их перед сохранением.")
            if fields == {"navCollapsed", "revision"} and type(payload["navCollapsed"]) is bool:
                value["navCollapsed"] = payload["navCollapsed"]
            elif fields == {"timezoneMode", "timezone", "revision"} and payload["timezoneMode"] == "manual":
                value.update(timezoneMode="manual", timezone=timezone(payload["timezone"]))
                holder, expires = None, 0
            elif (fields in ({"timezoneMode", "revision"}, {"timezoneMode", "browserTimezone", "revision"})
                  and payload["timezoneMode"] == "auto"):
                browser = payload.get("browserTimezone")
                value.update(timezoneMode="auto", timezone=timezone(browser) if browser is not None else "UTC")
                holder, expires = None, 0
            elif fields == {"name", "workStart", "workEnd", "timezoneMode", "timezone", "revision"}:
                name = payload["name"]
                if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60 or not name.isprintable():
                    raise Rejected(400, "Введите имя длиной до 60 символов.")
                start, end = business_hours(payload["workStart"], payload["workEnd"])
                mode = payload["timezoneMode"]
                if mode not in ("auto", "manual"):
                    raise Rejected(400, "Укажите режим часового пояса.")
                zone = timezone(payload["timezone"]) if mode == "manual" else value["timezone"]
                value.update(name=name.strip(), workStart=start, workEnd=end, timezoneMode=mode, timezone=zone)
                db.execute("UPDATE accounts SET name=? WHERE id=?", (value["name"], account))
                if mode == "auto":
                    holder, expires = device, now + DEVICE_LEASE
                else:
                    holder, expires = None, 0
            else:
                raise Rejected(400, "Недопустимые настройки.")
            value["revision"] += 1
        db.execute("""INSERT INTO web_preferences VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(account) DO UPDATE SET work_start=excluded.work_start, work_end=excluded.work_end,
            mode=excluded.mode, timezone=excluded.timezone, collapsed=excluded.collapsed,
            revision=excluded.revision, device=excluded.device, device_until=excluded.device_until""",
                   (account, value["workStart"], value["workEnd"], value["timezoneMode"], value["timezone"],
                    value["navCollapsed"], value["revision"], holder, expires))
        return value
