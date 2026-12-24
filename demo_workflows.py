"""Scoped calendar, tasks and protocol commands for the synthetic Neuroday database."""
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from demo_core import Rejected, STATUSES, ensure_id_floor, next_id, require_fixture
from my_tasks import ST_DONE, ST_IN_WORK, ST_UNVERIFIED


def prepare(workspace):
    with workspace.connect(write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS demo_meeting_details (
            event INTEGER PRIMARY KEY REFERENCES schedule(id) ON DELETE CASCADE,
            ends_at TEXT NOT NULL, attendees TEXT NOT NULL, venue TEXT NOT NULL,
            description TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS demo_meeting_spaces (
            event INTEGER PRIMARY KEY REFERENCES schedule(id) ON DELETE CASCADE,
            visibility TEXT NOT NULL CHECK(visibility IN ('personal','work')))""")
        db.execute("""CREATE TABLE IF NOT EXISTS demo_meeting_cancellations (
            event INTEGER PRIMARY KEY REFERENCES schedule(id) ON DELETE CASCADE,
            cancelled_at TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS demo_task_details (
            task INTEGER PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
            due TEXT NOT NULL, assigner TEXT NOT NULL, source TEXT NOT NULL,
            visibility TEXT NOT NULL, protocol INTEGER REFERENCES demo_protocols(id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS demo_task_assignees (
            task INTEGER PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
            assignee TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS demo_protocols (
            id INTEGER PRIMARY KEY, space INTEGER NOT NULL REFERENCES spaces(id),
            series TEXT NOT NULL, title TEXT NOT NULL, organizer TEXT NOT NULL, meeting_date TEXT NOT NULL,
            UNIQUE(space, title, meeting_date))""")
        db.execute("""CREATE TABLE IF NOT EXISTS demo_assistant_requests (
            space INTEGER NOT NULL REFERENCES spaces(id), request_id TEXT NOT NULL,
            command_hash TEXT NOT NULL, task INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
            PRIMARY KEY(space,request_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS demo_assistant_meeting_requests (
            space INTEGER NOT NULL REFERENCES spaces(id), request_id TEXT NOT NULL,
            command_hash TEXT NOT NULL, meeting INTEGER REFERENCES schedule(id) ON DELETE SET NULL,
            PRIMARY KEY(space,request_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS demo_fixtures_seeded (
            account INTEGER PRIMARY KEY REFERENCES accounts(id))""")
        ensure_id_floor(db)


def text(value, *, maximum=160, required=False):
    if not isinstance(value, str) or len(value.strip()) > maximum or required and not value.strip():
        raise Rejected(400, "Проверьте заполнение полей.")
    return value.strip()


def parsed_date(value, *, timestamp=False):
    try:
        if timestamp:
            result = datetime.fromisoformat(value)
            if result.isoformat(timespec="minutes") == value and result.tzinfo is None:
                return result
        else:
            result = date.fromisoformat(value)
            if result.isoformat() == value:
                return result
    except (TypeError, ValueError):
        pass
    raise Rejected(400, "Введите корректную дату и время." if timestamp else "Введите корректную дату.")


def snapshot(workspace, account, *, guard=None, display_timezone=None):
    zone = ZoneInfo(display_timezone) if display_timezone is not None else None
    with workspace.connect() as db:
        db.execute("BEGIN")
        if guard is not None:
            guard(db)
        space = workspace.actor(db, account)["space"]
        schedule = [dict(row) for row in db.execute("""
            SELECT s.id,s.title,s.starts_at,s.version,d.ends_at,d.attendees,d.venue,d.description,
                   COALESCE(ms.visibility,'personal') AS visibility,c.cancelled_at
            FROM schedule s LEFT JOIN demo_meeting_details d ON d.event=s.id
            LEFT JOIN demo_meeting_spaces ms ON ms.event=s.id
            LEFT JOIN demo_meeting_cancellations c ON c.event=s.id
            WHERE s.space=? ORDER BY s.starts_at,s.id""", (space,))]
        if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='demo_schedule_utc'").fetchone():
            canonical = {row["event"]: row for row in db.execute("""SELECT u.event,u.starts_at,u.ends_at
                FROM demo_schedule_utc u JOIN schedule s ON s.id=u.event AND s.version=u.source_version
                WHERE s.space=?""", (space,))}
            for event in schedule:
                bounds = canonical.get(event["id"])
                if bounds is not None:
                    event.update(canonical_start=bounds["starts_at"], canonical_end=bounds["ends_at"])
                    if zone is not None:
                        event.update(starts_at=_display_utc(bounds["starts_at"], zone),
                                     ends_at=_display_utc(bounds["ends_at"], zone))
            if zone is not None:
                schedule.sort(key=lambda event: (event["starts_at"], event["id"]))
        tasks = [dict(row) for row in db.execute("""
            SELECT t.id,t.title,t.status,t.version,COALESCE(d.due,'') AS due,
                   COALESCE(d.assigner,'') AS assigner,COALESCE(a.assignee,'') AS assignee,
                   COALESCE(d.source,'Neuroday') AS source,
                   COALESCE(d.visibility,'personal') AS visibility,p.id AS protocol
            FROM tasks t LEFT JOIN demo_task_details d ON d.task=t.id
            LEFT JOIN demo_task_assignees a ON a.task=t.id
            LEFT JOIN demo_protocols p ON p.id=d.protocol AND p.space=t.space
            WHERE t.space=? ORDER BY t.id""", (space,))]
        protocols = [dict(row) for row in db.execute("""
            SELECT id,series,title,organizer,meeting_date FROM demo_protocols
            WHERE space=? ORDER BY meeting_date DESC,id""", (space,))]
        cancelled = []
        active = []
        for event in schedule:
            cancelled_at = event.pop("cancelled_at")
            if cancelled_at:
                event.update(cancelled_at=cancelled_at, read_only=True)
                cancelled.append(event)
            else:
                active.append(event)
        return {"schedule": active, "cancelledSchedule": cancelled, "tasks": tasks, "protocols": protocols}


def row_for_update(db, table, space, item_id, version):
    if type(item_id) is not int or not 1 <= item_id < 2**63 or type(version) is not int or not 1 <= version < 2**63-1:
        raise Rejected(400, "Укажите допустимую запись и её версию.")
    row = db.execute(f"SELECT * FROM {table} WHERE space=? AND id=?", (space, item_id)).fetchone()
    if row is None:
        raise Rejected(404, "Запись не найдена.")
    if row["version"] != version:
        raise Rejected(409, "Запись изменилась. Обновите список.")
    return row


def _display_utc(value, zone):
    return datetime.fromisoformat(value).astimezone(zone).isoformat(timespec="minutes")[:16]


def _utc_for_meeting(bound, zone, previous=None):
    if previous is not None and _display_utc(previous, zone) == bound.isoformat(timespec="minutes"):
        return datetime.fromisoformat(previous).astimezone(timezone.utc)
    candidates = set()
    for fold in (0, 1):
        try:
            instant = bound.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
            if instant.astimezone(zone).replace(tzinfo=None) == bound:
                candidates.add(instant)
        except (OverflowError, ValueError):
            continue
    if len(candidates) != 1:
        raise Rejected(400, "Выберите однозначное местное время вне перехода часового пояса.")
    return candidates.pop()


def meeting_end(start, display_timezone):
    zone = ZoneInfo(display_timezone)
    end = _utc_for_meeting(parsed_date(start, timestamp=True), zone) + timedelta(hours=1)
    canonical = end.isoformat()
    return {"end": _display_utc(canonical, zone), "canonicalEnd": canonical}


def meeting(workspace, account, data, *, receipt=None, guard=None, display_timezone=None):
    title = text(data.get("title"), required=True)
    start, end = data.get("starts_at"), data.get("ends_at")
    start_local, end_local = parsed_date(start, timestamp=True), parsed_date(end, timestamp=True)
    zone = ZoneInfo(display_timezone) if display_timezone is not None else None
    if zone is None and end_local <= start_local:
        raise Rejected(400, "Укажите окончание после начала встречи.")
    fields = [text(data.get(k, ""), maximum=1000) for k in ("attendees", "venue", "description")]
    item_id = data.get("id")
    with workspace.connect(write=True) as db:
        if guard is not None:
            guard(db)
        space = workspace.actor(db, account)["space"]
        if receipt is not None:
            request_id, command_hash = receipt
            previous = db.execute("""SELECT meeting,command_hash FROM demo_assistant_meeting_requests
                WHERE space=? AND request_id=?""", (space, request_id)).fetchone()
            if previous is not None:
                if previous["command_hash"] != command_hash or previous["meeting"] is None:
                    raise Rejected(409, "Запрос уже обработан.")
                return previous["meeting"]
        bounds = None
        canonicalize = zone is not None
        if zone is not None:
            db.execute("""CREATE TABLE IF NOT EXISTS demo_schedule_utc (
                event INTEGER PRIMARY KEY REFERENCES schedule(id) ON DELETE CASCADE,
                source_version INTEGER NOT NULL, zone TEXT NOT NULL,
                starts_at TEXT NOT NULL, ends_at TEXT NOT NULL)""")
        if item_id is None:
            visibility = data.get("visibility", "personal")
            if visibility not in ("personal", "work"):
                raise Rejected(400, "Недопустимый контекст.")
            item_id = db.execute("""
                INSERT INTO schedule(id,space,title,starts_at,external_id) VALUES(?,?,?,?,?) RETURNING id""",
                (next_id(db, "schedule"), space, title, start, "neuroday:" + uuid4().hex)).fetchone()[0]
            db.execute("INSERT INTO demo_meeting_spaces(event,visibility) VALUES(?,?)",
                       (item_id, visibility))
        else:
            existing = _active_meeting(db, space, item_id, data.get("version"))
            detail = db.execute("SELECT ends_at FROM demo_meeting_details WHERE event=?", (item_id,)).fetchone()
            end_existing = detail["ends_at"] if detail else existing["starts_at"]
            if zone is not None:
                bounds = db.execute("""SELECT starts_at,ends_at FROM demo_schedule_utc
                    WHERE event=? AND source_version=?""", (item_id, existing["version"])).fetchone()
            if bounds is not None:
                ended = datetime.fromisoformat(bounds["ends_at"]) <= datetime.now(timezone.utc)
            else:
                ended = parsed_date(end_existing, timestamp=True) <= datetime.now(zone).replace(tzinfo=None)
            if ended:
                raise Rejected(409, "Прошедшая встреча доступна только для просмотра.")
            if bounds is None and (start, end) == (existing["starts_at"], end_existing):
                canonicalize = False
            db.execute("UPDATE schedule SET title=?, starts_at=?, version=version+1 WHERE id=? AND space=?",
                       (title, start, item_id, space))
        db.execute("""INSERT INTO demo_meeting_details VALUES(?,?,?,?,?)
            ON CONFLICT(event) DO UPDATE SET ends_at=excluded.ends_at,attendees=excluded.attendees,
            venue=excluded.venue,description=excluded.description""", (item_id, end, *fields))
        if canonicalize:
            utc_start = _utc_for_meeting(start_local, zone, bounds["starts_at"] if bounds else None)
            if data.get("defaultEnd") is True:
                utc_end = utc_start + timedelta(hours=1)
                if _display_utc(utc_end.isoformat(), zone) != end:
                    raise Rejected(400, "Окончание не совпадает с длительностью в один час.")
            else:
                utc_end = _utc_for_meeting(end_local, zone, bounds["ends_at"] if bounds else None)
            if utc_end <= utc_start:
                raise Rejected(400, "Укажите окончание после начала встречи.")
            version = 1 if data.get("id") is None else existing["version"] + 1
            db.execute("""INSERT INTO demo_schedule_utc VALUES (?,?,?,?,?)
                ON CONFLICT(event) DO UPDATE SET source_version=excluded.source_version,
                zone=excluded.zone,starts_at=excluded.starts_at,ends_at=excluded.ends_at""",
                       (item_id, version, zone.key, utc_start.isoformat(), utc_end.isoformat()))
        if receipt is not None:
            db.execute("INSERT INTO demo_assistant_meeting_requests VALUES (?,?,?,?)",
                       (space, request_id, command_hash, item_id))
    return item_id


def _active_meeting(db, space, item_id, version):
    row = row_for_update(db, "schedule", space, item_id, version)
    if db.execute("SELECT 1 FROM demo_meeting_cancellations WHERE event=?", (item_id,)).fetchone():
        raise Rejected(409, "Встреча уже отменена.")
    return row


def active_schedule(workspace, account, rows):
    with workspace.connect() as db:
        space = workspace.actor(db, account)["space"]
        excluded = {row[0] for row in db.execute("""SELECT s.id FROM schedule s
            JOIN demo_meeting_cancellations c ON c.event=s.id WHERE s.space=?""", (space,))}
    return [row for row in rows if row["id"] not in excluded]


def cancel_meeting(workspace, account, data, *, guard=None):
    if set(data) != {"id", "version", "confirmed"} or data["confirmed"] is not True:
        raise Rejected(400, "Подтвердите отмену встречи.")
    item_id = data["id"]
    with workspace.connect(write=True) as db:
        if guard is not None:
            guard(db)
        space = workspace.actor(db, account)["space"]
        row = _active_meeting(db, space, item_id, data["version"])
        db.execute("INSERT INTO demo_meeting_cancellations VALUES (?,?)",
                   (item_id, datetime.now(timezone.utc).isoformat()))
        db.execute("UPDATE schedule SET version=version+1 WHERE id=? AND space=?", (item_id, space))
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='demo_schedule_utc' AND type='table'").fetchone():
            db.execute("UPDATE demo_schedule_utc SET source_version=source_version+1 WHERE event=? AND source_version=?",
                       (item_id, row["version"]))
    return item_id


def move_meeting(workspace, account, data, *, display_timezone, guard=None):
    if not {"id", "version", "starts_at"} <= data.keys() <= {"id", "version", "starts_at", "displayTimezone"}:
        raise Rejected(400, "Укажите встречу, версию и новое время.")
    item_id, zone = data["id"], ZoneInfo(display_timezone)
    new_start = _utc_for_meeting(parsed_date(data["starts_at"], timestamp=True), zone)
    with workspace.connect(write=True) as db:
        if guard is not None:
            guard(db)
        space = workspace.actor(db, account)["space"]
        row = _active_meeting(db, space, item_id, data["version"])
        bounds = None
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='demo_schedule_utc' AND type='table'").fetchone():
            bounds = db.execute("SELECT starts_at,ends_at FROM demo_schedule_utc WHERE event=? AND source_version=?",
                                (item_id, row["version"])).fetchone()
        if bounds is None:
            detail = db.execute("SELECT ends_at FROM demo_meeting_details WHERE event=?", (item_id,)).fetchone()
            if detail is None:
                raise Rejected(409, "Сначала уточните время начала и окончания встречи.")
            try:
                start = _utc_for_meeting(parsed_date(row["starts_at"], timestamp=True), zone)
                end = _utc_for_meeting(parsed_date(detail["ends_at"], timestamp=True), zone)
            except Rejected:
                raise Rejected(409, "Сначала уточните время начала и окончания встречи.") from None
        else:
            start = datetime.fromisoformat(bounds["starts_at"])
            end = datetime.fromisoformat(bounds["ends_at"])
        if end <= datetime.now(timezone.utc) or end <= start:
            raise Rejected(409, "Эту встречу нельзя перенести.")
        new_end = new_start + (end - start)
        db.execute("UPDATE schedule SET starts_at=?, version=version+1 WHERE id=? AND space=?",
                   (data["starts_at"], item_id, space))
        db.execute("UPDATE demo_meeting_details SET ends_at=? WHERE event=?",
                   (_display_utc(new_end.isoformat(), zone), item_id))
        db.execute("""CREATE TABLE IF NOT EXISTS demo_schedule_utc (
            event INTEGER PRIMARY KEY REFERENCES schedule(id) ON DELETE CASCADE,
            source_version INTEGER NOT NULL, zone TEXT NOT NULL,
            starts_at TEXT NOT NULL, ends_at TEXT NOT NULL)""")
        db.execute("""INSERT INTO demo_schedule_utc VALUES (?,?,?,?,?)
            ON CONFLICT(event) DO UPDATE SET source_version=excluded.source_version,
            zone=excluded.zone,starts_at=excluded.starts_at,ends_at=excluded.ends_at""",
                   (item_id, row["version"] + 1, zone.key, new_start.isoformat(), new_end.isoformat()))
    return item_id


def task(workspace, account, action, data, *, receipt=None, guard=None):
    item_id = data.get("id")
    with workspace.connect(write=True) as db:
        if guard is not None:
            guard(db)
        space = workspace.actor(db, account)["space"]
        if receipt is not None:
            request_id, command_hash = receipt
            previous = db.execute("""SELECT task,command_hash FROM demo_assistant_requests
                WHERE space=? AND request_id=?""", (space, request_id)).fetchone()
            if previous is not None:
                if previous["command_hash"] != command_hash or previous["task"] is None:
                    raise Rejected(409, "Запрос уже обработан.")
                return previous["task"]
        row = None
        if action != "create":
            row = row_for_update(db, "tasks", space, item_id, data.get("version"))
        detail = db.execute("SELECT * FROM demo_task_details WHERE task=?", (item_id,)).fetchone() if row else None
        if action == "delete":
            db.execute("DELETE FROM tasks WHERE space=? AND id=?", (space, item_id))
            return item_id
        if action == "status":
            if row["status"] == ST_UNVERIFIED or data.get("status") not in STATUSES:
                raise Rejected(400, "Сначала подтвердите импортированную задачу.")
            db.execute("UPDATE tasks SET status=?,version=version+1 WHERE space=? AND id=?",
                       (data["status"], space, item_id))
            return item_id
        title = text(data.get("title"), required=True)
        assigner = text(data.get("assigner", detail["assigner"] if detail else ""), required=action == "verify")
        assignee = text(data["assignee"]) if "assignee" in data else None
        # Without the field the stored date stays; only an explicit "" (or no_due) clears it.
        kept = "" if detail is None or action == "verify" and data.get("no_due") is True else detail["due"]
        due = data.get("due", kept)
        if due:
            parsed_date(due)
        elif action == "verify" and data.get("no_due") is not True:
            raise Rejected(400, "Укажите срок или подтвердите его отсутствие.")
        elif due != "":
            raise Rejected(400, "Недопустимый срок.")
        if action == "verify" and (row["status"] != ST_UNVERIFIED or detail is None or detail["source"] != "MYmeet"):
            raise Rejected(409, "Эту задачу нельзя подтвердить как импорт MYmeet.")
        if row is None:
            item_id = db.execute("""
                INSERT INTO tasks(id,space,title,status,external_id) VALUES(?,?,?,?,?) RETURNING id""",
                (next_id(db, "tasks"), space, title, ST_IN_WORK, "neuroday:" + uuid4().hex)).fetchone()[0]
        else:
            db.execute("UPDATE tasks SET title=?,status=?,version=version+1 WHERE space=? AND id=?",
                       (title, ST_IN_WORK if action == "verify" else row["status"], space, item_id))
        visibility = data.get("visibility", detail["visibility"] if detail else "personal")
        if visibility not in ("personal", "work"):
            raise Rejected(400, "Недопустимый контекст.")
        db.execute("""INSERT INTO demo_task_details(task,due,assigner,source,visibility,protocol) VALUES(?,?,?,?,?,?)
            ON CONFLICT(task) DO UPDATE SET due=excluded.due,assigner=excluded.assigner,
            visibility=excluded.visibility""",
                   (item_id, due, assigner, detail["source"] if detail else "Neuroday",
                    visibility, detail["protocol"] if detail else None))
        if assignee is not None:
            db.execute("""INSERT INTO demo_task_assignees(task,assignee) VALUES(?,?)
                ON CONFLICT(task) DO UPDATE SET assignee=excluded.assignee""", (item_id, assignee))
        if receipt is not None:
            db.execute("INSERT INTO demo_assistant_requests VALUES (?,?,?,?)",
                       (space, request_id, command_hash, item_id))
    return item_id


def seed(workspace, account, *, now=None):
    """Populate only the opt-in synthetic workspace, once per immutable fixture key."""
    now = now or datetime.now()
    with workspace.connect(write=True) as db:
        require_fixture(db)
        space = workspace.actor(db, account)["space"]
        created = db.execute("INSERT OR IGNORE INTO demo_fixtures_seeded VALUES (?)", (account,))
        if created.rowcount != 1:
            return
        meeting_date = now.date().isoformat()
        for series, title, task_title in (
            ("Еженедельная планёрка", "Планёрка команды", "Подготовить отчёт по продажам"),
            ("Совет директоров", "Совет директоров", "Уточнить финансовый прогноз"),
            ("", "Встреча с партнёрами", "Согласовать условия договора"),
        ):
            protocol = db.execute("""
                INSERT OR IGNORE INTO demo_protocols(space,series,title,organizer,meeting_date)
                VALUES(?,?,?,?,?) RETURNING id""", (space, series, title, "Организатор демо", meeting_date)).fetchone()
            if protocol is None:
                continue
            task_id = db.execute("""
                INSERT INTO tasks(id,space,title,status,external_id) VALUES(?,?,?,?,?) RETURNING id""",
                (next_id(db, "tasks"), space, task_title, ST_UNVERIFIED, f"fixture:protocol:{protocol[0]}")).fetchone()[0]
            db.execute("INSERT INTO demo_task_details(task,due,assigner,source,visibility,protocol) VALUES(?,?,?,?,?,?)",
                       (task_id, "", "", "MYmeet", "work", protocol[0]))
