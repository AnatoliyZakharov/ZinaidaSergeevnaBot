"""Import trusted Telegram events into the same task store consumed by Web."""

from datetime import datetime, timezone

from demo_core import Rejected, next_id
from demo_workflows import parsed_date, text
from neuroday_imports import _external_key, telegram_task


def prepare(workspace):
    with workspace.connect(write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS web_telegram_task_receipts (
            space INTEGER NOT NULL REFERENCES spaces(id),
            external_id TEXT NOT NULL,
            task INTEGER UNIQUE REFERENCES tasks(id) ON DELETE SET NULL,
            source_assigner TEXT NOT NULL,
            assigned_at TEXT,
            source_due TEXT NOT NULL,
            PRIMARY KEY (space, external_id))""")


def _timestamp(value):
    """Return a UTC ISO timestamp only when a trusted provider reports one."""
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) and len(value) <= 40 else value
        if isinstance(parsed, datetime) and parsed.utcoffset() is not None:
            return parsed.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        pass
    raise Rejected(400, "Недопустимое время постановки задачи.")


def _origin_reference(normalized, channel_origin, bot_id, sender):
    if channel_origin is None:
        return normalized["external_id"]
    if not isinstance(channel_origin, tuple) or len(channel_origin) != 2:
        raise Rejected(400, "Недопустимый источник сообщения Telegram.")
    channel, message = channel_origin
    if (type(channel) is not int or not -2**63 <= channel < 0
            or type(message) is not int or not 0 < message < 2**63):
        raise Rejected(400, "Недопустимый источник сообщения Telegram.")
    return _external_key("telegram", bot_id, sender, "channel", channel, message)


def ingest_telegram_task(workspace, account, *, bot_id, bound_actor, private_chat, sender,
                         update_id, title, assigner="", assigned_at=None, due="", channel_origin=None, guard=None):
    """Persist a private update from an authenticated adapter with a resolved account binding.

    The adapter must pair account with bound_actor server-side. Only a trusted
    stable Telegram channel/message identity may be used as channel_origin.
    """
    if (type(bot_id) is not int or not 0 < bot_id < 2**63
            or type(update_id) is not int or not 0 <= update_id < 2**63
            or type(sender) is int and not -2**63 <= sender < 2**63):
        raise Rejected(400, "Недопустимое событие Telegram.")
    normalized = telegram_task(bot_id=bot_id, bound_actor=bound_actor, private_chat=private_chat,
                               sender=sender, update_id=update_id, title=title)
    key = _origin_reference(normalized, channel_origin, bot_id, sender)
    assigner = text(assigner)
    assigned_at = _timestamp(assigned_at)
    if due != "":
        parsed_date(due)

    with workspace.connect(write=True) as db:
        if guard is not None:
            guard(db)
        space = workspace.actor(db, account)["space"]
        receipt = db.execute("SELECT task FROM web_telegram_task_receipts WHERE space=? AND external_id=?",
                             (space, key)).fetchone()
        if receipt is not None:
            return {"id": receipt["task"], "created": False}

        task_id = db.execute("""INSERT INTO tasks(id,space,title,status,external_id)
            VALUES (?,?,?,?,?) RETURNING id""",
            (next_id(db, "tasks"), space, normalized["title"], normalized["status"], key)).fetchone()[0]
        db.execute("""INSERT INTO demo_task_details(task,due,assigner,source,visibility,protocol)
            VALUES (?,?,?,?,?,NULL)""", (task_id, due, assigner, normalized["source"], "personal"))
        db.execute("""INSERT INTO web_telegram_task_receipts
            (space,external_id,task,source_assigner,assigned_at,source_due)
            VALUES (?,?,?,?,?,?)""", (space, key, task_id, assigner, assigned_at, due))
        return {"id": task_id, "created": True}


def get_telegram_source(workspace, account, task_id):
    """Return immutable, scoped metadata without exposing raw provider identifiers."""
    if type(task_id) is not int or not 1 <= task_id < 2**63:
        raise Rejected(400, "Укажите допустимую задачу.")
    with workspace.connect() as db:
        space = workspace.actor(db, account)["space"]
        receipt = db.execute("""SELECT external_id, source_assigner, assigned_at, source_due
            FROM web_telegram_task_receipts WHERE space=? AND task=?""", (space, task_id)).fetchone()
        return dict(receipt) if receipt else None
