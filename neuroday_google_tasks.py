"""Read-only Google Tasks projection for an isolated, authenticated workspace adapter."""
from datetime import date, datetime, timezone
from urllib.parse import urlsplit

from demo_core import Rejected
from my_tasks import GT_DONE, GT_OPEN, ST_CANCELLED, ST_DONE, ST_IN_WORK, gt_class, gt_raw_status
from neuroday_imports import _external_key

MAX_CANCELLATIONS = 20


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
        columns = {row["name"] for row in db.execute("PRAGMA table_info(web_google_task_source)")}
        for column in ("manual_title", "manual_due"):
            if column not in columns:
                db.execute(f"ALTER TABLE web_google_task_source ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
        db.execute("""CREATE INDEX IF NOT EXISTS web_google_task_source_provider
            ON web_google_task_source(space, provider_id)""")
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


def project(workspace, account, verified_subject, items, *, complete=False, guard=None):
    """Project trusted provider rows; only a complete feed may apply explicit cancellation.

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
    result = {"created": 0, "updated": 0}
    if not isinstance(complete, bool):
        raise Rejected(400, "Недопустимый режим импорта Google Tasks.")
    if complete:
        result.update(moved=0, cancelled=0)
        live_ids = [values[1] for values in received.values() if values[6] is not None]
        if len(live_ids) != len(set(live_ids)):
            raise Rejected(409, "Google Tasks вернул задачу в нескольких списках.")
    with workspace.connect(write=True) as db:
        if guard is not None:
            guard(db)
        space = workspace.actor(db, account)["space"]
        binding = db.execute("SELECT subject_key FROM web_google_task_owner WHERE space=?", (space,)).fetchone()
        if binding is not None and binding["subject_key"] != owner:
            raise Rejected(409, "Импорт этого пространства привязан к другому Google-аккаунту.")
        if not received:
            return result
        if binding is None:
            db.execute("INSERT INTO web_google_task_owner VALUES (?,?)", (space, owner))
        # Process live moves first, before an explicit tombstone for the old list.
        for key, values in received.items():
            if values[6] is None or tombstoned(db, space, key, values[5]):
                continue
            previous = task_source(db, space, key)
            moved_from = None
            if previous is None:
                rows = db.execute("""SELECT * FROM web_google_task_source
                    WHERE space=? AND provider_id=?""", (space, values[1])).fetchall()
                if rows:
                    if not complete or len(rows) != 1:
                        raise Rejected(409, "Задача появилась в другом списке. Требуется полная сверка Google Tasks.")
                    previous = rows[0]
                    if previous["task"] is None or values[5] <= previous["updated"]:
                        continue
                    moved_from = previous["external_id"]
                    db.execute("UPDATE web_google_task_source SET external_id=? WHERE space=? AND external_id=?",
                               (key, space, moved_from))
                    db.execute("UPDATE tasks SET external_id=? WHERE id=? AND space=?",
                               (key, previous["task"], space))
                    record_tombstone(db, space, moved_from, values[5])
            outcome = apply_task(db, space, key, values, previous)
            if outcome:
                result["moved" if moved_from else outcome] += 1
        for key, values in received.items():
            if values[6] is not None:
                continue
            updated = values[5]
            record_tombstone(db, space, key, updated)
            if complete and cancel_task(db, space, key, updated):
                result["cancelled"] += 1
                if result["cancelled"] > MAX_CANCELLATIONS:
                    raise Rejected(409, "Слишком много удалений Google Tasks. Требуется ручная сверка.")
    return result


def task_source(db, space, key):
    return db.execute("SELECT * FROM web_google_task_source WHERE space=? AND external_id=?",
                      (space, key)).fetchone()


def tombstoned(db, space, key, updated):
    return db.execute("""SELECT 1 FROM web_google_task_tombstone
        WHERE space=? AND external_id=? AND updated>=?""", (space, key, updated)).fetchone() is not None


def record_tombstone(db, space, key, updated):
    db.execute("""INSERT INTO web_google_task_tombstone VALUES (?,?,?)
        ON CONFLICT(space,external_id) DO UPDATE SET updated=excluded.updated
        WHERE excluded.updated > web_google_task_tombstone.updated""", (space, key, updated))


def cancel_task(db, space, key, updated):
    previous = task_source(db, space, key)
    if previous is None or previous["task"] is None or updated <= previous["updated"]:
        return False
    db.execute("""UPDATE tasks SET status=?,version=version+1
        WHERE space=? AND id=? AND status<>?""", (ST_CANCELLED, space, previous["task"], ST_CANCELLED))
    db.execute("""UPDATE web_google_task_source SET updated=?,status=?
        WHERE space=? AND external_id=?""", (updated, ST_CANCELLED, space, key))
    return True


def plan_status_changes(workspace, account, verified_subject):
    """Return optimistic completion/reopen candidates without writing Google Tasks."""
    owner = _external_key("google-sub", identifier(verified_subject))
    with workspace.connect() as db:
        space = workspace.actor(db, account)["space"]
        binding = db.execute("SELECT subject_key FROM web_google_task_owner WHERE space=?", (space,)).fetchone()
        if binding is None:
            return []
        if binding["subject_key"] != owner:
            raise Rejected(409, "Импорт этого пространства привязан к другому Google-аккаунту.")
        rows = db.execute("""SELECT t.id,t.version,t.status,s.status AS baseline,s.list_id,s.provider_id,s.updated
            FROM tasks t JOIN web_google_task_source s ON s.task=t.id AND s.space=t.space
            WHERE t.space=? AND t.status IN (?,?) AND s.status IN (?,?) AND t.status<>s.status
            AND NOT EXISTS (SELECT 1 FROM web_google_task_tombstone d
                WHERE d.space=s.space AND d.external_id=s.external_id AND d.updated>=s.updated)
            ORDER BY t.id""", (space, ST_IN_WORK, ST_DONE, ST_IN_WORK, ST_DONE))
        return [{"id": row["id"], "version": row["version"], "list_id": row["list_id"],
                 "provider_id": row["provider_id"], "updated": row["updated"],
                 "status": gt_class(row["status"]), "expected": gt_class(row["baseline"])}
                for row in rows]


def apply_task(db, space, key, values, previous):
    updated, title, due, status = values[5:]
    if previous is None:
        task_id = db.execute("INSERT INTO tasks(space,title,status,external_id) VALUES (?,?,?,?) RETURNING id",
                             (space, title, status, key)).fetchone()[0]
        db.execute("""INSERT INTO demo_task_details(task,due,assigner,source,visibility,protocol)
            VALUES (?,?,'','Google Tasks','personal',NULL)""", (task_id, due))
        db.execute("""INSERT INTO web_google_task_source
            (space,external_id,task,list_id,provider_id,parent_id,position,email_link,updated,title,due,status)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", (space, key, task_id, *values))
        return "created"

    if previous["task"] is None or updated <= previous["updated"]:
        return None
    task_id = previous["task"]
    local = db.execute("""SELECT t.title,d.due,t.status FROM tasks t JOIN demo_task_details d ON d.task=t.id
        WHERE t.id=? AND t.space=?""", (task_id, space)).fetchone()
    manual_title = bool(previous["manual_title"]) or local["title"] != previous["title"]
    manual_due = bool(previous["manual_due"]) or local["due"] != previous["due"]
    merged = (local["title"] if manual_title else title,
              local["due"] if manual_due else due,
              status if local["status"] == previous["status"] else local["status"])
    if merged != tuple(local):
        db.execute("UPDATE tasks SET title=?,status=?,version=version+1 WHERE id=? AND space=?",
                   (merged[0], merged[2], task_id, space))
        db.execute("UPDATE demo_task_details SET due=? WHERE task=?", (merged[1], task_id))
    db.execute("""UPDATE web_google_task_source SET list_id=?,provider_id=?,parent_id=?,position=?,email_link=?,
        updated=?,title=?,due=?,status=?,manual_title=?,manual_due=? WHERE space=? AND external_id=?""",
        (*values, manual_title, manual_due, space, key))
    return "updated"
