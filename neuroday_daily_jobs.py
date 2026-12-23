"""Offline scheduling and durable claims for daily Neuroday jobs."""
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from secrets import token_urlsafe
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from demo_core import Rejected
from my_tasks import DAILY_HOUR, next_attempt_delay

# After travel, avoid running a new calendar-day slot immediately after the old
# time zone's slot. A deliberate delay is safer than duplicate notifications.
ZONE_CHANGE_COOLDOWN = 20 * 3600
LEASE_SECONDS = 10 * 60


@dataclass(frozen=True)
class Schedule:
    hour: int
    weekdays_only: bool
    retry_safe: bool


SCHEDULES = {
    "morning": Schedule(8, weekdays_only=True, retry_safe=False),
    "evening": Schedule(DAILY_HOUR, weekdays_only=False, retry_safe=False),
    "mymeet": Schedule(DAILY_HOUR, weekdays_only=False, retry_safe=True),
    "tasks": Schedule(DAILY_HOUR, weekdays_only=False, retry_safe=True),
}


@dataclass(frozen=True)
class Claim:
    account: int
    job: str
    day: str
    token: str
    attempt: int


def prepare(workspace):
    with workspace.connect(write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS web_daily_jobs (
            account INTEGER NOT NULL REFERENCES accounts(id),
            job TEXT NOT NULL,
            day TEXT NOT NULL,
            zone TEXT NOT NULL,
            first_claim INTEGER NOT NULL,
            token TEXT NOT NULL,
            attempt INTEGER NOT NULL,
            next_at INTEGER,
            status TEXT NOT NULL CHECK(status IN ('running','retry','done','consumed')),
            PRIMARY KEY(account,job,day))""")


def _instant(now):
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("An aware datetime is required.")
    return int(now.timestamp())


def _slot(schedule, now, zone):
    local = now.astimezone(zone)
    today = local.date()
    day = today if local.hour >= schedule.hour else today - timedelta(days=1)
    if (not schedule.retry_safe and day != today) or (schedule.weekdays_only and day.weekday() >= 5):
        return None  # an old schedule notification would describe the wrong day
    return day


def claim(workspace, account, job, now, timezone_name, *, deliver_local=None):
    """Claim the newest due slot, returning None if already worked or leased.

    Morning claims are consumed before dispatch and are never automatically
    retried after an unacknowledged result. Sync workers may recover expired
    leases, so their provider writes must themselves be idempotent.
    """
    dt = _instant(now)
    try:
        schedule, zone = SCHEDULES[job], ZoneInfo(timezone_name)
    except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
        raise Rejected(400, "Недопустимое расписание.") from None
    if deliver_local is not None and (schedule.retry_safe or not callable(deliver_local)):
        raise ValueError("Local delivery requires a notification job and a callback")
    day = _slot(schedule, now, zone)
    if day is None:
        return None
    first_due = datetime.combine(day, time(schedule.hour), zone).astimezone(timezone.utc)
    if now.astimezone(timezone.utc) < first_due:
        return None
    key = day.isoformat()
    with workspace.connect(write=True) as db:
        workspace.actor(db, account)
        last = db.execute("""SELECT * FROM web_daily_jobs
                            WHERE account=? AND job=? ORDER BY day DESC LIMIT 1""",
                          (account, job)).fetchone()
        token = token_urlsafe(24)
        deadline = dt + LEASE_SECONDS if schedule.retry_safe else None
        status = "running" if schedule.retry_safe else "consumed"
        if last is None or key > last["day"]:
            if last is None and (now.astimezone(zone).date() != day):
                return None  # avoid catching up before the first local evening
            if last is not None:
                if last["zone"] != timezone_name and dt - last["first_claim"] < ZONE_CHANGE_COOLDOWN:
                    return None
                if last["status"] in ("running", "retry") and last["next_at"] > dt:
                    return None
            db.execute("""INSERT INTO web_daily_jobs
                          (account,job,day,zone,first_claim,token,attempt,next_at,status)
                          VALUES (?,?,?,?,?,?,1,?,?)""",
                       (account, job, key, timezone_name, dt, token, deadline, status))
            ticket = Claim(account, job, key, token, 1)
            if deliver_local is not None:
                deliver_local(db, ticket)
                db.execute("UPDATE web_daily_jobs SET status='done' WHERE account=? AND job=? AND day=?",
                           (account, job, key))
            return ticket
        if key < last["day"] or last["status"] not in ("running", "retry") or last["next_at"] > dt:
            return None
        attempt = last["attempt"] + 1
        db.execute("""UPDATE web_daily_jobs SET token=?,attempt=?,next_at=?,status=?
                      WHERE account=? AND job=? AND day=?""",
                   (token, attempt, deadline, status, account, job, key))
        return Claim(account, job, key, token, attempt)


def assert_current(db, ticket, now):
    row = db.execute("""SELECT 1 FROM web_daily_jobs
        WHERE account=? AND job=? AND day=? AND token=? AND attempt=?
        AND status='running' AND next_at>?""",
        (ticket.account, ticket.job, ticket.day, ticket.token, ticket.attempt, _instant(now))).fetchone()
    if row is None:
        raise Rejected(409, "Срок обработки фонового запуска истёк.")


def finish(workspace, ticket, now, *, success):
    """Apply a result only to the current claim. False means it is stale."""
    dt = _instant(now)
    if SCHEDULES[ticket.job].retry_safe:
        expected = "running"
        next_at = None if success else dt + next_attempt_delay(ticket.attempt)
        status = "done" if success else "retry"
    else:
        expected, next_at = "consumed", None
        if not success:
            return False  # outcome may be ambiguous; don't release the claim
        status = "done"
    with workspace.connect(write=True) as db:
        return bool(db.execute("""UPDATE web_daily_jobs SET status=?,next_at=?
                                  WHERE account=? AND job=? AND day=? AND token=? AND status=?
                                    AND (next_at IS NULL OR next_at>?)
                                    AND NOT EXISTS (
                                        SELECT 1 FROM web_daily_jobs newer
                                        WHERE newer.account=? AND newer.job=? AND newer.day>?)""",
                               (status, next_at, ticket.account, ticket.job, ticket.day, ticket.token,
                                expected, dt, ticket.account, ticket.job, ticket.day)).rowcount)
