"""Aggregate analytics for the isolated Web fixture, without content or identifiers in reports."""
from datetime import datetime, timedelta, timezone

from demo_core import Rejected

EVENTS = {"user_active", "tasks_used", "calendar_used", "first_value"}


def prepare(workspace):
    with workspace.connect(write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS web_fixture_activity (
            account INTEGER NOT NULL REFERENCES accounts(id), day TEXT NOT NULL,
            event TEXT NOT NULL, PRIMARY KEY (account, day, event))""")


def record(workspace, account, event, *, now=None):
    if event not in EVENTS:
        raise ValueError("Unsupported fixture analytics event")
    with workspace.connect(write=True) as db:
        _record(db, account, event, now=now)


def _record(db, account, event, *, now):
    day = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date().isoformat()
    db.execute("""INSERT OR IGNORE INTO web_fixture_activity
        SELECT ?,?,? WHERE ? <> 'first_value' OR NOT EXISTS (
            SELECT 1 FROM web_fixture_activity WHERE account=? AND event='first_value'
        )""", (account, day, event, event, account))


def record_value(workspace, account, feature, *, now=None):
    if feature not in {"tasks_used", "calendar_used"}:
        raise ValueError("Unsupported fixture analytics feature")
    now = now or datetime.now(timezone.utc)
    with workspace.connect(write=True) as db:
        _record(db, account, "user_active", now=now)
        _record(db, account, feature, now=now)
        _record(db, account, "first_value", now=now)


def report(workspace, days, *, now=None, accounts=None):
    if type(days) is not int or days not in (1, 7, 30):
        raise Rejected(400, "Выберите период: 1, 7 или 30 дней.")
    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
    since = (today - timedelta(days=days - 1)).isoformat()
    filters = tuple(sorted(accounts)) if accounts is not None else ()
    if accounts is not None and not filters:
        raise Rejected(403, "Не настроена область отчёта.")
    clause = " AND account IN (" + ",".join("?" for _ in filters) + ")" if filters else ""
    with workspace.connect() as db:
        db.execute("BEGIN")
        registered = "SELECT account FROM demo_otp_accounts"
        # Password sign-in is gone, but an older fixture database still holds the accounts it registered.
        if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='demo_email_credentials'").fetchone():
            registered += " UNION SELECT account FROM demo_email_credentials"
        total = db.execute(f"SELECT COUNT(*) FROM ({registered}) WHERE 1=1" + clause, filters).fetchone()[0]
        counts = dict(db.execute("""SELECT event,COUNT(DISTINCT account) FROM web_fixture_activity
            WHERE day BETWEEN ? AND ?""" + clause + " GROUP BY event", (since, today.isoformat(), *filters)))
        activity = [dict(row) for row in db.execute("""SELECT day,COUNT(*) AS accounts
            FROM web_fixture_activity WHERE event='user_active' AND day BETWEEN ? AND ?""" + clause +
            " GROUP BY day ORDER BY day", (since, today.isoformat(), *filters))]
    return {"days": days, "registeredAccounts": total, "activity": activity,
            "activeAccounts": counts.get("user_active", 0), "firstValue": counts.get("first_value", 0),
            "features": {key: counts.get(key, 0) for key in ("tasks_used", "calendar_used")}}
