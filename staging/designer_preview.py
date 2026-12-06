"""Provision or revoke a dedicated synthetic design review account on Staging."""

from datetime import datetime, timedelta
import json
import re
import sys

from demo_core import Rejected, Workspace
import demo_workflows as flow
from my_tasks import ST_DONE, ST_IN_WORK
from neuroday_contacts import create_contact

ADDRESS = re.compile(r"design-review(?:-[a-z0-9]{1,24})?@example[.]test")


def _account(workspace, email):
    with workspace.connect() as db:
        return db.execute("SELECT account FROM demo_email_credentials WHERE email=?", (email,)).fetchone()


def validate(workspace, email):
    workspace.require_private_preview()
    if not isinstance(email, str) or not ADDRESS.fullmatch(email):
        raise ValueError("Expected a designated synthetic design-review address.")


def provision(workspace, email, password, *, now=None):
    validate(workspace, email)
    if not isinstance(password, str) or len(password) < 24:
        raise ValueError("A separate strong test password is required.")
    token = workspace.email_auth(email, password, register=True)
    workspace.logout(token)
    account = _account(workspace, email)["account"]
    now = now or datetime.now()
    day = now.date()
    try:
        flow.seed(workspace, account, now=now)
        for offset, hour, title, visibility in (
            (-1, 10, "Ретроспектива проекта «Маяк»", "work"),
            (0, 9, "Планёрка дизайн-команды", "work"),
            (0, 11, "Разбор макетов календаря", "work"),
            (0, 16, "Личное планирование недели", "personal"),
            (1, 10, "Подготовка демо проекта «Маяк»", "work"),
        ):
            start = (now + timedelta(days=offset)).replace(hour=hour, minute=0, second=0, microsecond=0)
            flow.meeting(workspace, account, {"title": title, "visibility": visibility,
                         "starts_at": start.isoformat(timespec="minutes"),
                         "ends_at": (start + timedelta(minutes=45)).isoformat(timespec="minutes")})
        for title, status, visibility in (
            ("Подготовить комментарии к макетам", ST_IN_WORK, "work"),
            ("Согласовать пустые состояния", ST_DONE, "work"),
            ("Собрать личные заметки", ST_IN_WORK, "personal"),
        ):
            task = flow.task(workspace, account, "create", {"title": title, "visibility": visibility,
                             "due": day.isoformat() if visibility == "work" else ""})
            if status == ST_DONE:
                flow.task(workspace, account, "status", {"id": task, "version": 1, "status": status})
        for first, last, address, category in (
            ("Вера", "Соколова", "vera@example.test", "work"),
            ("Антон", "Рябов", "anton@example.test", "personal"),
        ):
            create_contact(workspace, account, {"first_name": first, "last_name": last,
                           "email": address, "category": category, "birth_day": day.day, "birth_month": day.month})
    except Exception:
        revoke(workspace, email)
        raise
    state = flow.snapshot(workspace, account)
    return {key: len(state[key]) for key in ("schedule", "tasks", "protocols")}


def revoke(workspace, email):
    validate(workspace, email)
    with workspace.connect(write=True) as db:
        row = db.execute("SELECT account FROM demo_email_credentials WHERE email=?", (email,)).fetchone()
        if row is not None:
            db.execute("DELETE FROM sessions WHERE account=?", (row["account"],))
            db.execute("DELETE FROM demo_email_credentials WHERE email=?", (email,))


def main():
    raw = json.load(sys.stdin)
    workspace = Workspace("/data/workspace.sqlite")
    try:
        if raw["action"] == "provision":
            print(json.dumps(provision(workspace, raw["email"], raw["password"])))
        elif raw["action"] == "revoke":
            revoke(workspace, raw["email"])
            print("Design access revoked.")
        else:
            raise ValueError("Unsupported action.")
    except (Rejected, ValueError):
        sys.exit("Design preview operation refused.")


if __name__ == "__main__":
    main()
