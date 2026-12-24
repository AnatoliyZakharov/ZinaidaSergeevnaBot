"""Read-only Google Tasks projection for an isolated, authenticated workspace adapter."""
import re
from datetime import date, datetime, timezone
from urllib.parse import urlsplit

from demo_core import Rejected, next_id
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
        for column in ("manual_title", "manual_due", "manual_status"):
            if column not in columns:
                db.execute(f"ALTER TABLE web_google_task_source ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
        db.execute("""CREATE INDEX IF NOT EXISTS web_google_task_source_provider
            ON web_google_task_source(space, provider_id)""")
        # Any local status change of an imported task is a manual choice at the moment it
        # happens, not only when the next sync notices a difference. Sync writes below set
        # manual_status explicitly right after their own UPDATE, overriding this marker.
        db.execute("""CREATE TRIGGER IF NOT EXISTS web_google_task_manual_status
            AFTER UPDATE OF status ON tasks WHEN NEW.status IS NOT OLD.status
            BEGIN
                UPDATE web_google_task_source SET manual_status = 1
                WHERE space = NEW.space AND task = NEW.id;
            END""")
        db.execute("""CREATE TABLE IF NOT EXISTS web_google_task_tombstone (
            space INTEGER NOT NULL REFERENCES spaces(id), external_id TEXT NOT NULL,
            updated TEXT NOT NULL, PRIMARY KEY (space, external_id))""")

        db.execute("""CREATE TABLE IF NOT EXISTS web_google_task_lists (
            space INTEGER NOT NULL REFERENCES spaces(id), list_id TEXT NOT NULL,
            title TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY(space,list_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS web_google_task_metadata (
            task INTEGER PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
            provider_etag TEXT, notes TEXT NOT NULL, completed TEXT, assigned INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS web_google_task_receipts (
            space INTEGER NOT NULL REFERENCES spaces(id), request_id TEXT NOT NULL,
            intent TEXT NOT NULL, binding TEXT NOT NULL, target TEXT NOT NULL,
            task INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
            PRIMARY KEY(space,request_id))""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS web_google_task_uncertain_intent
            ON web_google_task_receipts(space,target,binding) WHERE task IS NULL""")

        db.execute("""CREATE TABLE IF NOT EXISTS web_google_task_list_etags (
            space INTEGER NOT NULL, list_id TEXT NOT NULL, etag TEXT NOT NULL,
            PRIMARY KEY(space,list_id),
            FOREIGN KEY(space,list_id) REFERENCES web_google_task_lists(space,list_id) ON DELETE CASCADE
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS web_google_task_fixture_list_receipts (
            space INTEGER NOT NULL REFERENCES spaces(id), request_id TEXT NOT NULL,
            intent TEXT NOT NULL, binding TEXT NOT NULL, target TEXT NOT NULL, result_id TEXT,
            PRIMARY KEY(space,request_id)
        )""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS web_google_task_pending_fixture_list
            ON web_google_task_fixture_list_receipts(space,binding,target) WHERE result_id IS NULL""")


def strong_etag(value):
    return isinstance(value, str) and re.fullmatch(r'"[!#-~]{1,253}"', value) is not None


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
    return (lid, tid, parent, position, email_link(item), updated, title.strip()[:1024], due, status)


def provider_metadata(item):
    notes = item.get("notes", "")
    if not isinstance(notes, str) or len(notes) > 8192:
        raise Rejected(502, "Google Tasks вернул недопустимое описание.")
    etag = item.get("etag")
    if etag is not None and (not isinstance(etag, str) or len(etag) > 255 or not etag.isprintable()):
        raise Rejected(502, "Google Tasks вернул некорректную версию задачи.")
    completed = item.get("completed")
    if completed is not None:
        try:
            stamp = datetime.fromisoformat(completed)
            if stamp.utcoffset() is None:
                raise ValueError
            completed = stamp.astimezone(timezone.utc).isoformat()
        except (TypeError, ValueError, OverflowError):
            raise Rejected(502, "Google Tasks вернул недопустимую дату завершения.") from None
    return etag, notes, completed, item.get("assignmentInfo") is not None


def _lists(items):
    result = {}
    for item in items:
        if not isinstance(item, dict):
            raise Rejected(502, "Google Tasks вернул недопустимый список.")
        identifier_ = identifier(item.get("id"))
        title = item.get("title", "")
        if not isinstance(title, str) or len(title) > 1024:
            raise Rejected(502, "Google Tasks вернул недопустимое название списка.")
        if identifier_ in result:
            raise Rejected(502, "Google Tasks вернул список дважды.")
        etag = item.get("etag")
        result[identifier_] = title, etag if strong_etag(etag) else None
    return result


def view(workspace, account, *, verified_subject=None):
    """Expose metadata and local hierarchy without OAuth or provider requests."""
    with workspace.connect() as db:
        db.execute("BEGIN")
        space = workspace.actor(db, account)["space"]
        tables = {row[0] for row in db.execute("""SELECT name FROM sqlite_schema
            WHERE type='table' AND name IN ('web_google_task_source','web_google_task_metadata')""")}
        empty = {"lists": [], "tasks": {}, "projected_ids": []}
        if "web_google_task_source" not in tables:
            return empty
        empty["projected_ids"] = [row[0] for row in db.execute("""SELECT task FROM web_google_task_source
            WHERE space=? AND task IS NOT NULL""", (space,))]
        if "web_google_task_metadata" not in tables:
            return empty
        owner = db.execute("SELECT subject_key FROM web_google_task_owner WHERE space=?", (space,)).fetchone()
        if (verified_subject is None or owner is None
                or owner["subject_key"] != _external_key("google-sub", identifier(verified_subject))):
            return empty
        lists = [dict(row) for row in db.execute("""SELECT l.list_id AS id,l.title,e.etag AS revision
            FROM web_google_task_lists l LEFT JOIN web_google_task_list_etags e
                ON e.space=l.space AND e.list_id=l.list_id
            WHERE l.space=? AND l.active=1 ORDER BY l.title,l.list_id""", (space,))]
        rows = db.execute("""SELECT s.task,s.list_id,COALESCE(l.title,'') AS list_title,
                p.task AS parent_id,s.position,COALESCE(m.notes,'') AS notes,m.completed,
                COALESCE(m.assigned,0) AS assigned
            FROM web_google_task_source s
            LEFT JOIN web_google_task_lists l ON l.space=s.space AND l.list_id=s.list_id
            LEFT JOIN web_google_task_metadata m ON m.task=s.task
            LEFT JOIN web_google_task_source p ON p.space=s.space AND p.list_id=s.list_id
                AND p.provider_id=s.parent_id
            WHERE s.space=? AND s.task IS NOT NULL""", (space,))
        tasks = {row["task"]: {key: row[key] for key in row.keys() if key != "task"} for row in rows}
        return {"lists": lists, "tasks": tasks, "projected_ids": empty["projected_ids"]}


def _write_target(db, space, local_id, version):
    current = db.execute("""SELECT t.id,t.version,t.status AS local_status,s.list_id,s.provider_id,
               s.status AS remote_status,m.provider_etag,m.assigned
        FROM tasks t JOIN web_google_task_source s ON s.space=t.space AND s.task=t.id
        LEFT JOIN web_google_task_metadata m ON m.task=t.id
        WHERE t.space=? AND t.id=?""", (space, local_id)).fetchone()
    if current is None or current["version"] != version or current["assigned"] != 0:
        raise Rejected(409, "Задача Google Tasks изменилась или недоступна для записи.")
    etag = current["provider_etag"]
    if current["remote_status"] == ST_CANCELLED or not isinstance(etag, str) or not re.fullmatch(r'"[!#-~]{1,253}"', etag):
        raise Rejected(409, "Сначала обновите версию задачи Google Tasks.")
    return dict(current)


def _list_exists(db, space, list_id):
    return db.execute("SELECT 1 FROM web_google_task_lists WHERE space=? AND list_id=? AND active=1",
                      (space, list_id)).fetchone() is not None


def _move_details(db, space, operation, target):
    destination = operation["list_id"]
    parent = operation["parent_id"]
    if not _list_exists(db, space, target["list_id"]) or not _list_exists(db, space, destination):
        raise Rejected(404, "Список Google Tasks не найден.")
    provider_id = target["provider_id"]
    if destination != target["list_id"] and db.execute("""SELECT 1 FROM web_google_task_source
        WHERE space=? AND list_id=? AND parent_id=? AND status<>?""",
        (space, target["list_id"], provider_id, ST_CANCELLED)).fetchone() is not None:
        raise Rejected(409, "Перенос задачи с подзадачами между списками выключен.")
    if parent is None:
        return {"destination": destination, "parent": None, "parent_etag": None}
    if parent == operation["local_id"]:
        raise Rejected(409, "Задача не может быть собственным родителем.")
    row = db.execute("""SELECT s.provider_id,m.provider_etag,m.assigned FROM web_google_task_source s
        LEFT JOIN web_google_task_metadata m ON s.task=m.task
        WHERE s.space=? AND s.list_id=? AND s.task=? AND s.status<>?""",
        (space, destination, parent, ST_CANCELLED)).fetchone()
    if row is None or row["assigned"] != 0 or not strong_etag(row["provider_etag"]):
        raise Rejected(409, "Родительская задача не найдена или её версия не подтверждена.")
    parent_provider = row["provider_id"]
    if destination == target["list_id"] and db.execute("""WITH RECURSIVE ancestors(id) AS (
        SELECT ? UNION SELECT s.parent_id FROM web_google_task_source s JOIN ancestors a
            ON a.id=s.provider_id WHERE s.space=? AND s.list_id=? AND s.parent_id IS NOT NULL
        ) SELECT 1 FROM ancestors WHERE id=?""", (parent_provider, space, destination, provider_id)).fetchone():
        raise Rejected(409, "Родительская задача находится внутри перемещаемой ветки.")
    return {"destination": destination, "parent": parent_provider, "parent_etag": row["provider_etag"]}


def _check_fixture_task_delete(db, space, target):
    if db.execute("""SELECT 1 FROM web_google_task_source
        WHERE space=? AND list_id=? AND parent_id=? AND status<>?""",
        (space, target["list_id"], target["provider_id"], ST_CANCELLED)).fetchone() is not None:
        raise Rejected(409, "Удаление задачи с подзадачами выключено.")


def claim_mutation(workspace, account, subject, operation, *, guard, allowed_lists=None):
    """Persist an at-most-once send claim before any remote mutation."""
    binding = _external_key("google-sub", identifier(subject))
    with workspace.connect(write=True) as db:
        guard(db)
        space = workspace.actor(db, account)["space"]
        bound = db.execute("SELECT subject_key FROM web_google_task_owner WHERE space=?", (space,)).fetchone()
        if bound is None or bound["subject_key"] != binding:
            raise Rejected(409, "Сначала синхронизируйте подключённый Google Tasks.")
        request_id = operation["request_id"]
        intent = _external_key("google-task-intent", operation["action"], sorted(operation["fields"].items()),
                               operation.get("list_id"), operation.get("parent_id"),
                               operation.get("local_id"), operation.get("version"))
        old = db.execute("SELECT intent,binding,task FROM web_google_task_receipts WHERE space=? AND request_id=?",
                         (space, request_id)).fetchone()
        if old is not None:
            if old["intent"] != intent or old["binding"] != binding or old["task"] is None:
                raise Rejected(409, "Результат операции требует сверки. Повторная отправка заблокирована.")
            return {"id": old["task"], "replay": True}
        if operation["action"] == "create":
            list_id = operation["list_id"]
            if allowed_lists is not None and list_id not in allowed_lists:
                raise Rejected(403, "Запись в этот список Google Tasks не разрешена.")
            if not _list_exists(db, space, list_id):
                raise Rejected(404, "Список Google Tasks не найден.")
            parent_id = operation.get("parent_id")
            target = {"list_id": list_id, "parent": None}
            if parent_id is not None:
                parent = db.execute("""SELECT s.provider_id,m.assigned FROM web_google_task_source s
                    LEFT JOIN web_google_task_metadata m ON m.task=s.task
                    WHERE s.space=? AND s.task=? AND s.list_id=? AND s.status<>?""",
                                    (space, parent_id, list_id, ST_CANCELLED)).fetchone()
                if parent is None or parent["assigned"] != 0:
                    raise Rejected(409, "Родительская задача не найдена в этом списке.")
                target["parent"] = parent["provider_id"]
            send_key = _external_key("google-task-create-list", list_id)
        else:
            target = _write_target(db, space, operation["local_id"], operation["version"])
            if allowed_lists is not None and target["list_id"] not in allowed_lists:
                raise Rejected(403, "Запись в этот список Google Tasks не разрешена.")
            if operation["action"] in ("move", "delete"):
                if operation["action"] == "move":
                    target.update(_move_details(db, space, operation, target))
                else:
                    _check_fixture_task_delete(db, space, target)
                send_key = _external_key("fixture-google-task-target", target["provider_id"])
            elif operation.get("fixture_target"):
                send_key = _external_key("fixture-google-task-target", target["provider_id"])
            else:
                send_key = _external_key("google-task-target", target["list_id"], target["provider_id"])
        inserted = db.execute("""INSERT INTO web_google_task_receipts(space,request_id,intent,binding,target)
            VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING""", (space, request_id, intent, binding, send_key))
        if inserted.rowcount != 1:
            raise Rejected(409, "Результат операции требует сверки. Повторная отправка заблокирована.")
        return {**target, "space": space, "binding": binding, "intent": intent}


def recheck_mutation(db, workspace, account, operation, target, guard):
    guard(db)
    if workspace.actor(db, account)["space"] != target["space"]:
        raise Rejected(409, "Рабочее пространство изменилось.")
    if operation["action"] in ("patch", "move", "delete"):
        current = _write_target(db, target["space"], operation["local_id"], operation["version"])
        if operation["action"] == "move":
            current.update(_move_details(db, target["space"], operation, current))
        elif operation["action"] == "delete":
            _check_fixture_task_delete(db, target["space"], current)
        if current != {key: target[key] for key in current}:
            raise Rejected(409, "Задача Google Tasks уже изменилась.")
    receipt = db.execute("""SELECT intent,binding,task FROM web_google_task_receipts
        WHERE space=? AND request_id=?""", (target["space"], operation["request_id"])).fetchone()
    if receipt is None or tuple(receipt) != (target["intent"], target["binding"], None):
        raise Rejected(409, "Операция Google Tasks уже изменилась.")


def abandon_mutation(workspace, operation, target):
    """Release a claim only if no write was sent or a verified CAS refused it.

    The session may have ended meanwhile. The claim must still go: it would block the next write."""
    with workspace.system_scope(), workspace.connect(write=True) as db:
        db.execute("""DELETE FROM web_google_task_receipts WHERE space=? AND request_id=?
            AND intent=? AND binding=? AND task IS NULL""",
            (target["space"], operation["request_id"], target["intent"], target["binding"]))


def _fixture_list_current(db, workspace, account, operation, target, guard):
    guard(db)
    if workspace.actor(db, account)["space"] != target["space"]:
        raise Rejected(409, "Рабочее пространство изменилось.")
    if operation["action"] == "rename_list":
        row = db.execute("""SELECT e.etag FROM web_google_task_lists l
            JOIN web_google_task_list_etags e ON e.space=l.space AND e.list_id=l.list_id
            WHERE l.space=? AND l.list_id=? AND l.active=1""",
            (target["space"], operation["list_id"])).fetchone()
        if row is None or row["etag"] != operation["revision"]:
            raise Rejected(409, "Список Google Tasks уже изменился.")


def claim_fixture_list(workspace, account, subject, operation, *, guard):
    binding = _external_key("google-sub", identifier(subject))
    with workspace.connect(write=True) as db:
        guard(db)
        space = workspace.actor(db, account)["space"]
        bound = db.execute("SELECT subject_key FROM web_google_task_owner WHERE space=?", (space,)).fetchone()
        if bound is None or bound["subject_key"] != binding:
            raise Rejected(409, "Сначала синхронизируйте подключённый Google Tasks.")
        request_id = operation["request_id"]
        intent = _external_key("fixture-list-intent", operation["action"], operation.get("list_id"),
                               operation.get("revision"), operation["title"])
        claim = {"space": space, "binding": binding, "intent": intent}
        old = db.execute("""SELECT intent,binding,result_id FROM web_google_task_fixture_list_receipts
            WHERE space=? AND request_id=?""", (space, request_id)).fetchone()
        if old is not None:
            if old["intent"] != intent or old["binding"] != binding or old["result_id"] is None:
                raise Rejected(409, "Результат операции требует сверки. Повторная отправка заблокирована.")
            return {"id": old["result_id"], "replay": True}
        _fixture_list_current(db, workspace, account, operation, claim, guard)
        send_key = _external_key("fixture-list-target", operation.get("list_id"))
        inserted = db.execute("""INSERT INTO web_google_task_fixture_list_receipts
            (space,request_id,intent,binding,target) VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING""",
            (space, request_id, intent, binding, send_key))
        if inserted.rowcount != 1:
            raise Rejected(409, "Результат операции требует сверки. Повторная отправка заблокирована.")
        return claim


def abandon_fixture_list(workspace, operation, target):
    with workspace.system_scope(), workspace.connect(write=True) as db:
        db.execute("""DELETE FROM web_google_task_fixture_list_receipts WHERE space=? AND request_id=?
            AND intent=? AND binding=? AND result_id IS NULL""",
            (target["space"], operation["request_id"], target["intent"], target["binding"]))


def finish_fixture_list(workspace, account, operation, target, list_id, etag, *, guard):
    with workspace.connect(write=True) as db:
        _fixture_list_current(db, workspace, account, operation, target, guard)
        space = target["space"]
        if operation["action"] == "create_list":
            inserted = db.execute("""INSERT INTO web_google_task_lists VALUES (?,?,?,1)
                ON CONFLICT DO NOTHING""", (space, list_id, operation["title"]))
            if inserted.rowcount != 1:
                raise Rejected(409, "Новый список Google Tasks требует сверки.")
        else:
            db.execute("UPDATE web_google_task_lists SET title=? WHERE space=? AND list_id=?",
                       (operation["title"], space, list_id))
        db.execute("""INSERT INTO web_google_task_list_etags VALUES (?,?,?)
            ON CONFLICT(space,list_id) DO UPDATE SET etag=excluded.etag""", (space, list_id, etag))
        acknowledged = db.execute("""UPDATE web_google_task_fixture_list_receipts SET result_id=?
            WHERE space=? AND request_id=? AND intent=? AND binding=? AND result_id IS NULL""",
            (list_id, space, operation["request_id"], target["intent"], target["binding"]))
        if acknowledged.rowcount != 1:
            raise Rejected(409, "Операция Google Tasks уже изменилась.")
    return {"id": list_id, "replay": False}


def project(workspace, account, verified_subject, items, *, complete=False, guard=None,
            lists=None, receipt=None):
    """Project trusted provider rows; only a complete feed may apply explicit cancellation.

    The caller must bind the supplied Google subject to the Web account using
    verified server-side credentials. Currently exercised with synthetic fixtures.
    """
    owner = _external_key("google-sub", identifier(verified_subject))
    received, metadata = {}, {}
    catalog = _lists(lists) if lists is not None else None
    for item in items:
        values = normalize(item)
        key = _external_key("gtasks", *values[:2])
        previous = received.get(key)
        details = provider_metadata(item) if values[6] is not None else None
        if catalog is not None and values[0] not in catalog:
            raise Rejected(502, "Задача присутствует вне загруженных списков Google Tasks.")
        if previous is not None and previous[5] == values[5] and (
            previous != values or metadata[key] != details
        ):
            raise Rejected(502, "Google Tasks вернул разные версии одной задачи.")
        if previous is None or previous[5] < values[5]:
            received[key] = values
            metadata[key] = details
    result = {"created": 0, "updated": 0}
    if not isinstance(complete, bool):
        raise Rejected(400, "Недопустимый режим импорта Google Tasks.")
    if complete:
        result.update(moved=0, cancelled=0)
        live_ids = [values[1] for values in received.values() if values[6] is not None]
        if len(live_ids) != len(set(live_ids)):
            raise Rejected(409, "Google Tasks вернул задачу в нескольких списках.")
    with workspace.connect(write=True) as db:
        if receipt is not None:
            operation, target = receipt
            recheck_mutation(db, workspace, account, operation, target, guard)
        elif guard is not None:
            guard(db)
        space = workspace.actor(db, account)["space"]
        binding = db.execute("SELECT subject_key FROM web_google_task_owner WHERE space=?", (space,)).fetchone()
        if binding is not None and binding["subject_key"] != owner:
            raise Rejected(409, "Импорт этого пространства привязан к другому Google-аккаунту.")
        if not received and catalog is None:
            return result
        if binding is None:
            db.execute("INSERT INTO web_google_task_owner VALUES (?,?)", (space, owner))
        if catalog is not None:
            db.execute("UPDATE web_google_task_lists SET active=0 WHERE space=?", (space,))
            db.executemany("""INSERT INTO web_google_task_lists VALUES (?,?,?,1)
                ON CONFLICT(space,list_id) DO UPDATE SET title=excluded.title,active=1""",
                ((space, key, title) for key, (title, _) in catalog.items()))
            db.execute("DELETE FROM web_google_task_list_etags WHERE space=?", (space,))
            db.executemany("INSERT INTO web_google_task_list_etags VALUES (?,?,?)",
                           ((space, key, etag) for key, (_, etag) in catalog.items() if etag is not None))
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
            details = metadata[key]
            old_metadata, visible_version = None, None
            if previous is not None and previous["task"] is not None:
                saved = db.execute("""SELECT t.version,m.task AS metadata_task,
                       m.provider_etag,m.notes,m.completed,m.assigned
                    FROM tasks t LEFT JOIN web_google_task_metadata m ON m.task=t.id
                    WHERE t.space=? AND t.id=?""", (space, previous["task"])).fetchone()
                visible_version = saved["version"]
                if saved["metadata_task"] is not None:
                    old_metadata = tuple(saved)[2:]
                if (values[5] == previous["updated"] and old_metadata is not None
                        and old_metadata[0] is not None and details != old_metadata):
                    raise Rejected(409, "Google Tasks вернул разные данные для одного времени изменения.")
            overridden = operation["fields"].keys() if receipt is not None else ()
            outcome = apply_task(db, space, key, values, previous, overridden=overridden)
            if outcome:
                result["moved" if moved_from else outcome] += 1
            if outcome or (previous is not None and previous["updated"] == values[5]):
                hierarchy_changed = previous is not None and (
                    previous["list_id"], previous["parent_id"], previous["position"]
                ) != (values[0], values[2], values[3])
                if old_metadata != details or hierarchy_changed:
                    stored = task_source(db, space, key)
                    if stored is not None and stored["task"] is not None:
                        if visible_version is not None:
                            db.execute("""UPDATE tasks SET version=version+1
                                WHERE space=? AND id=? AND version=?""", (space, stored["task"], visible_version))
                        if old_metadata != details:
                            db.execute("""INSERT INTO web_google_task_metadata VALUES (?,?,?,?,?)
                                ON CONFLICT(task) DO UPDATE SET provider_etag=excluded.provider_etag,
                                    notes=excluded.notes,completed=excluded.completed,assigned=excluded.assigned""",
                                (stored["task"], *details))
        for key, values in received.items():
            if values[6] is not None:
                continue
            updated = values[5]
            record_tombstone(db, space, key, updated)
            if complete and cancel_task(db, space, key, updated):
                result["cancelled"] += 1
                if result["cancelled"] > MAX_CANCELLATIONS:
                    raise Rejected(409, "Слишком много удалений Google Tasks. Требуется ручная сверка.")
        if receipt is not None:
            if len(received) != 1:
                raise Rejected(502, "Не удалось сверить задачу после записи.")
            key, values = next(iter(received.items()))
            stored = task_source(db, space, key)
            if (stored is None or stored["task"] is None or stored["updated"] != values[5]
                    or (operation["action"] in ("patch", "move", "delete") and stored["task"] != operation["local_id"])):
                raise Rejected(409, "Задача изменилась после записи. Сначала выполните сверку Google Tasks.")
            db.execute("UPDATE web_google_task_receipts SET task=? WHERE space=? AND request_id=?",
                       (stored["task"], space, operation["request_id"]))
            return {"id": stored["task"], "replay": False}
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
    local = db.execute("SELECT status FROM tasks WHERE space=? AND id=?", (space, previous["task"])).fetchone()
    manual = local is not None and (bool(previous["manual_status"]) or local["status"] != previous["status"])
    if manual:
        # A status the user set in Neuroday (e.g. done) survives deletion in Google Tasks.
        db.execute("""UPDATE web_google_task_source SET updated=?,status=?,manual_status=1
            WHERE space=? AND external_id=?""", (updated, ST_CANCELLED, space, key))
        return False
    db.execute("""UPDATE tasks SET status=?,version=version+1
        WHERE space=? AND id=? AND status<>?""", (ST_CANCELLED, space, previous["task"], ST_CANCELLED))
    db.execute("""UPDATE web_google_task_source SET updated=?,status=?,manual_status=0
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


def apply_task(db, space, key, values, previous, *, overridden=()):
    updated, title, due, status = values[5:]
    if previous is None:
        task_id = db.execute("INSERT INTO tasks(id,space,title,status,external_id) VALUES (?,?,?,?,?) RETURNING id",
                             (next_id(db, "tasks"), space, title, status, key)).fetchone()[0]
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
    manual_title = "title" not in overridden and (bool(previous["manual_title"]) or local["title"] != previous["title"])
    manual_due = "due" not in overridden and (bool(previous["manual_due"]) or local["due"] != previous["due"])
    manual_status = "status" not in overridden and (
        bool(previous["manual_status"]) or local["status"] != previous["status"])
    merged = (local["title"] if manual_title else title,
              local["due"] if manual_due else due,
              local["status"] if manual_status else status)
    if merged != tuple(local):
        db.execute("UPDATE tasks SET title=?,status=?,version=version+1 WHERE id=? AND space=?",
                   (merged[0], merged[2], task_id, space))
        db.execute("UPDATE demo_task_details SET due=? WHERE task=?", (merged[1], task_id))
    db.execute("""UPDATE web_google_task_source SET list_id=?,provider_id=?,parent_id=?,position=?,email_link=?,
        updated=?,title=?,due=?,status=?,manual_title=?,manual_due=?,manual_status=?
        WHERE space=? AND external_id=?""",
        (*values, manual_title, manual_due, manual_status, space, key))
    return "updated"
