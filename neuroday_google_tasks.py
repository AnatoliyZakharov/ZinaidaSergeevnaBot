"""Read-only Google Tasks projection for an isolated, authenticated workspace adapter."""
from datetime import date, datetime, timezone
from urllib.parse import urlsplit

from demo_core import Rejected
from my_tasks import GT_DONE, GT_OPEN, ST_DONE, ST_IN_WORK, gt_raw_status
from neuroday_imports import _external_key


def prepare(workspace):
    with workspace.connect(write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS web_google_task_owner (
            space INTEGER PRIMARY KEY REFERENCES spaces(id), subject_key TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS web_google_task_source (
            space INTEGER NOT NULL REFERENCES spaces(id), external_id TEXT NOT NULL,
            task INTEGER UNIQUE REFERENCES tasks(id) ON DELETE SET NULL,
            list_id TEXT NOT NULL, provider_id TEXT NOT NULL, parent_id TEXT,
            position TEXT, email_link TEXT, updated TEXT NOT NULL,
            title TEXT NOT NULL, due TEXT NOT NULL, status TEXT NOT NULL,
            PRIMARY KEY (space, external_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS web_google_task_tombstone (
            space INTEGER NOT NULL REFERENCES spaces(id), external_id TEXT NOT NULL,
            updated TEXT NOT NULL, PRIMARY KEY (space, external_id))""")


def identifier(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 255 or not value.isprintable():
        raise Rejected(502, "Google Tasks вернул недопустимый идентификатор.")
    return value


def email_link(item):
    links = item.get("links") or []
    for link in links if isinstance(links, list) else []:
        if not isinstance(link, dict) or link.get("type") != "email":
            continue
        target = link.get("link")
        if not isinstance(target, str) or len(target) > 2048 or any(ord(char) <= 32 for char in target):
            continue
        try:
            url = urlsplit(target)
            if (url.scheme == "https" and url.netloc == "mail.google.com"
                    and url.path.startswith("/mail/")):
                return target
        except ValueError:
            continue
    return None


def normalize(item):
    if not isinstance(item, dict):
        raise Rejected(502, "Google Tasks вернул недопустимую задачу.")
    lid, tid = identifier(item.get("_listId")), identifier(item.get("id"))
    try:
        updated = datetime.fromisoformat(item["updated"])
        if updated.utcoffset() is None:
            raise ValueError
        updated = updated.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (KeyError, TypeError, ValueError, OverflowError):
        raise Rejected(502, "Google Tasks вернул недопустимую дату обновления.") from None
    if item.get("deleted") is True:
        return lid, tid, None, None, None, updated, None, None, None
    title = item.get("title")
    if (not isinstance(title, str) or not title.strip() or not title.strip().isprintable()
            or item.get("status") not in (GT_OPEN, GT_DONE)):
        raise Rejected(502, "Google Tasks вернул неполную задачу.")
    due = item.get("due")
    try:
        if due is None:
            due = ""
        else:
            if len(due) != 10 and datetime.fromisoformat(due).utcoffset() is None:
                raise ValueError
            due = date.fromisoformat(due[:10]).isoformat()
    except (KeyError, TypeError, ValueError, OverflowError):
        raise Rejected(502, "Google Tasks вернул недопустимую дату.") from None
    parent = identifier(item["parent"]) if item.get("parent") else None
    position = identifier(item["position"]) if item.get("position") else None
    status = ST_DONE if gt_raw_status(item) == GT_DONE else ST_IN_WORK
    return (lid, tid, parent, position, email_link(item), updated, title.strip()[:160], due, status)


def project(workspace, account, verified_subject, items):
    """Project a provider page; absence/deletion never removes existing workspace tasks.

    The caller must bind the supplied Google subject to the Web account using
    verified server-side credentials. Currently exercised with synthetic fixtures.
    """
    owner = _external_key("google-sub", identifier(verified_subject))
    received = {}
    for item in items:
        values = normalize(item)
        key = _external_key("gtasks", *values[:2])
        previous = received.get(key)
        if previous is not None and previous[5] == values[5] and previous != values:
            raise Rejected(502, "Google Tasks вернул разные версии одной задачи.")
        if previous is None or previous[5] < values[5]:
            received[key] = values
    if not received:
        return {"created": 0, "updated": 0}

    result = {"created": 0, "updated": 0}
    with workspace.connect(write=True) as db:
        space = workspace.actor(db, account)["space"]
        db.execute("INSERT OR IGNORE INTO web_google_task_owner VALUES (?,?)", (space, owner))
        if db.execute("SELECT subject_key FROM web_google_task_owner WHERE space=?", (space,)).fetchone()[0] != owner:
            raise Rejected(409, "Импорт этого пространства привязан к другому Google-аккаунту.")
        for key, values in received.items():
            if values[6] is None:
                db.execute("""INSERT INTO web_google_task_tombstone VALUES (?,?,?)
                    ON CONFLICT(space,external_id) DO UPDATE SET updated=excluded.updated
                    WHERE excluded.updated > web_google_task_tombstone.updated""", (space, key, values[5]))
                continue
            tombstone = db.execute("SELECT updated FROM web_google_task_tombstone WHERE space=? AND external_id=?",
                                   (space, key)).fetchone()
            if tombstone is not None and tombstone["updated"] >= values[5]:
                continue
            previous = db.execute("SELECT * FROM web_google_task_source WHERE space=? AND external_id=?",
                                  (space, key)).fetchone()
            status = apply_task(db, space, key, values, previous)
            if status:
                result[status] += 1
    return result


def apply_task(db, space, key, values, previous):
    updated, title, due, status = values[5:]
    if previous is None:
        if db.execute("""SELECT 1 FROM web_google_task_source
            WHERE space=? AND provider_id=? AND list_id<>?""", (space, values[1], values[0])).fetchone():
            raise Rejected(409, "Задача появилась в другом списке. Требуется полная сверка Google Tasks.")
        task_id = db.execute("INSERT INTO tasks(space,title,status,external_id) VALUES (?,?,?,?) RETURNING id",
                             (space, title, status, key)).fetchone()[0]
        db.execute("""INSERT INTO demo_task_details(task,due,assigner,source,visibility,protocol)
            VALUES (?,?,'','Google Tasks','personal',NULL)""", (task_id, due))
        db.execute("""INSERT INTO web_google_task_source VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (space, key, task_id, *values))
        return "created"

    if previous["task"] is None or updated <= previous["updated"]:
        return None
    task_id = previous["task"]
    local = db.execute("""SELECT t.title,d.due,t.status FROM tasks t JOIN demo_task_details d ON d.task=t.id
        WHERE t.id=? AND t.space=?""", (task_id, space)).fetchone()
    remote = (title, due, status)
    merged = tuple(value if local[field] == previous[field] else local[field]
                   for field, value in zip(("title", "due", "status"), remote))
    if merged != tuple(local):
        db.execute("UPDATE tasks SET title=?,status=?,version=version+1 WHERE id=? AND space=?",
                   (merged[0], merged[2], task_id, space))
        db.execute("UPDATE demo_task_details SET due=? WHERE task=?", (merged[1], task_id))
    db.execute("""UPDATE web_google_task_source SET list_id=?,provider_id=?,parent_id=?,position=?,email_link=?,
        updated=?,title=?,due=?,status=? WHERE space=? AND external_id=?""", (*values, space, key))
    return "updated"
