"""Transactional projection of authorized MYmeet protocols into the Web workspace."""
from dataclasses import dataclass

from neuroday_imports import explicit_google_event_id
from demo_core import Rejected, next_id
from neuroday_imports import _external_key, mymeet_protocol
from my_tasks import reject_deferred_mymeet_mode


def prepare(workspace):
    with workspace.connect(write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS web_mymeet_owner (
            space INTEGER PRIMARY KEY REFERENCES spaces(id), subject_key TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS web_mymeet_protocol_source (
            space INTEGER NOT NULL REFERENCES spaces(id), external_id TEXT NOT NULL,
            event_id TEXT NOT NULL, protocol INTEGER UNIQUE REFERENCES demo_protocols(id) ON DELETE SET NULL,
            PRIMARY KEY(space, external_id), UNIQUE(space, event_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS web_mymeet_task_source (
            space INTEGER NOT NULL, protocol_external_id TEXT NOT NULL, external_id TEXT NOT NULL,
            task INTEGER UNIQUE REFERENCES tasks(id) ON DELETE SET NULL,
            PRIMARY KEY(space, external_id),
            FOREIGN KEY (space, protocol_external_id)
                REFERENCES web_mymeet_protocol_source(space, external_id))""")


def _assert_owner(db, space, subject_key):
    previous = db.execute("SELECT subject_key FROM web_mymeet_owner WHERE space=?", (space,)).fetchone()
    if previous is not None and previous["subject_key"] != subject_key:
        raise Rejected(409, "Протоколы пространства привязаны к другому Google-аккаунту.")


def project(workspace, account, verified_subject, meeting, owned_event, fetch_protocol, *,
            guard=None, assigned_only=False):
    """Project one protocol from trusted adapters. Preserve edited or deleted records on replay.

    The caller must obtain owned_event from the verified subject's primary Calendar
    connection, authenticate the corresponding MYmeet workspace and supply the
    trusted fetch function. This module never accepts user- or browser-supplied proof.
    """
    reject_deferred_mymeet_mode(assigned_only)
    if not isinstance(verified_subject, str) or not 1 <= len(verified_subject) <= 255 or not verified_subject.isprintable():
        raise Rejected(403, "Не подтверждён Google-аккаунт организатора.")
    subject_key = _external_key("google-sub", verified_subject)
    with workspace.connect() as db:
        space = workspace.actor(db, account)["space"]
        _assert_owner(db, space, subject_key)
    protocol = mymeet_protocol(meeting, owned_event, fetch_protocol)
    empty = {"id": None, "created": False, "tasks_created": 0}
    if protocol is None:
        return empty

    key = protocol["external_id"]
    event_key = _external_key("mymeet-calendar-event", protocol["calendar_event_id"])
    with workspace.connect(write=True) as db:
        if guard is not None:
            guard(db)
        space = workspace.actor(db, account)["space"]
        _assert_owner(db, space, subject_key)
        db.execute("INSERT OR IGNORE INTO web_mymeet_owner(space,subject_key) VALUES (?,?)", (space, subject_key))
        match = db.execute("""SELECT protocol,external_id,event_id FROM web_mymeet_protocol_source
            WHERE space=? AND (external_id=? OR event_id=?)""", (space, key, event_key)).fetchall()
        if match and (len(match) != 1 or match[0]["external_id"] != key or match[0]["event_id"] != event_key):
            raise Rejected(409, "Источник протокола изменился. Требуется сверка MYmeet.")
        created = not match
        if created:
            item = db.execute("""INSERT INTO demo_protocols(space,series,title,organizer,meeting_date)
                VALUES (?,?,?,?,?) ON CONFLICT(space,title,meeting_date) DO NOTHING RETURNING id""",
                (space, protocol["series_id"], protocol["title"], protocol["organizer"], protocol["meeting_date"])
            ).fetchone()
            if item is None:
                raise Rejected(409, "Найден протокол с таким названием и датой. Требуется сверка MYmeet.")
            protocol_id = item["id"]
            db.execute("INSERT INTO web_mymeet_protocol_source VALUES (?,?,?,?)",
                       (space, key, event_key, protocol_id))
        else:
            protocol_id = match[0]["protocol"]
            if protocol_id is None:
                return empty

        imported = 0
        for task in protocol["tasks"]:
            task_key = task["external_id"]
            receipt = db.execute("""SELECT protocol_external_id FROM web_mymeet_task_source
                WHERE space=? AND external_id=?""", (space, task_key)).fetchone()
            if receipt is not None:
                if receipt["protocol_external_id"] != key:
                    raise Rejected(409, "Поручение связано с другим протоколом.")
                continue
            row = db.execute("""INSERT INTO tasks(id,space,title,status,external_id) VALUES (?,?,?,?,?)
                ON CONFLICT(space,external_id) DO NOTHING RETURNING id""",
                (next_id(db, "tasks"), space, task["title"], task["status"], task_key)).fetchone()
            if row is None:
                raise Rejected(409, "Найдено поручение без подтверждённой привязки к протоколу.")
            item_id = row["id"]
            db.execute("""INSERT INTO demo_task_details(task,due,assigner,source,visibility,protocol)
                VALUES (?,?,?,'MYmeet','work',?)""", (item_id, task["due"], task["assigner"], protocol_id))
            if task["assignee"]:
                db.execute("INSERT INTO demo_task_assignees(task,assignee) VALUES (?,?)", (item_id, task["assignee"]))
            db.execute("INSERT INTO web_mymeet_task_source VALUES (?,?,?,?)", (space, key, task_key, item_id))
            imported += 1
        return {"id": protocol_id, "created": created, "tasks_created": imported}


@dataclass(frozen=True)
class MymeetFixture:
    subject: str
    meetings: dict
    fetch_protocol: object

    def import_protocol(self, workspace, account, calendar, meeting_id, *, guard):
        workspace.require_fixture_writes()
        if calendar.subject != self.subject:
            raise Rejected(403, "Тестовые подключения принадлежат разным аккаунтам.")
        meeting = self.meetings.get(meeting_id)
        if not isinstance(meeting, dict) or meeting.get("id") != meeting_id:
            raise Rejected(404, "Встреча не найдена в тестовом пространстве MYmeet.")
        event_id = explicit_google_event_id(meeting)
        if event_id is None:
            raise Rejected(409, "Не найдена точная привязка к событию календаря.")
        owned = calendar.owned_event(event_id)
        return project(workspace, account, self.subject, meeting, owned, self.fetch_protocol, guard=guard)
