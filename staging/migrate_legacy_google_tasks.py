"""Rehearse a stable-key legacy Google Tasks migration on synthetic offline SQLite copies."""

from collections import Counter
from contextlib import closing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3

from demo_core import FIXTURE_SCHEMA_ID, Rejected
from my_tasks import GT_DELETED, GT_DONE, GT_OPEN, SRC_GTASKS, ST_CANCELLED, ST_DONE, ST_IN_WORK, ST_OVERDUE, display_values, gt_key
from neuroday_google_tasks import email_link, identifier
from neuroday_imports import _external_key
from staging.migration_dry_run import InvalidBundle, local_file, source_digest

LEGACY_TASK_FIXTURE_ID = 1514753603
FIXTURE_VERSION = 1
# Legacy row updated_at is local bookkeeping, not a Google revision.
UNOBSERVED_GOOGLE_REVISION = "0001-01-01T00:00:00.000000+00:00"
REQUIRED = {"telegram_id", "source", "source_key", "title", "origin", "assignee",
            "deadline", "status", "ext_status", "gtasks_list_id", "gtasks_task_id"}
EXTERNAL_STATUS = {GT_OPEN: ST_IN_WORK, GT_DONE: ST_DONE, GT_DELETED: ST_CANCELLED}


def _mapping(bindings):
    normalized = {}
    accounts, subjects = set(), set()
    for owner, pair in bindings.items():
        if type(owner) is not int or not 1 <= owner < 2**63 or not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise InvalidBundle("Invalid synthetic identity mapping.")
        account, subject = pair
        if type(account) is not int or not 1 <= account < 2**63:
            raise InvalidBundle("Invalid synthetic identity mapping.")
        try:
            identifier(subject)
        except Rejected:
            raise InvalidBundle("Invalid synthetic identity mapping.") from None
        if account in accounts or subject in subjects:
            raise InvalidBundle("Ambiguous synthetic identity mapping.")
        accounts.add(account)
        subjects.add(subject)
        normalized[owner] = (account, _external_key("google-sub", subject))
    return normalized


def _read(source, bindings):
    path = local_file(source)
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise InvalidBundle("Use a standalone legacy SQLite fixture copy.")
    file_hash = source_digest(path)
    migration = []
    issues = Counter()
    seen = set()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if (db.execute("PRAGMA application_id").fetchone()[0],
                db.execute("PRAGMA user_version").fetchone()[0]) != (LEGACY_TASK_FIXTURE_ID, FIXTURE_VERSION):
            raise InvalidBundle("Expected an explicitly marked synthetic legacy SQLite fixture.")
        if [tuple(row) for row in db.execute("PRAGMA quick_check")] != [("ok",)]:
            raise InvalidBundle("Legacy SQLite quick_check failed.")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(my_tasks)")}
        user_columns = {row["name"] for row in db.execute("PRAGMA table_info(users)")}
        if not REQUIRED <= columns or "telegram_id" not in user_columns:
            raise InvalidBundle("Expected the legacy Google Tasks schema.")
        owners = {row["telegram_id"] for row in db.execute("SELECT telegram_id FROM users")}
        for row in db.execute("SELECT * FROM my_tasks ORDER BY telegram_id, source_key"):
            record = dict(row)
            if record["source"] != SRC_GTASKS:
                issues["other_sources"] += 1
                continue
            owner = record["telegram_id"]
            pair = bindings.get(owner)
            if owner not in owners or pair is None:
                issues["missing_identity"] += 1
                continue
            try:
                migration.append(_task(record, pair, seen))
            except (TypeError, ValueError, Rejected):
                issues["invalid_google_task"] += 1
    if file_hash != source_digest(path):
        raise InvalidBundle("Legacy SQLite fixture changed during reading.")
    digest = hashlib.sha256(json.dumps([file_hash, sorted(bindings.items())], separators=(",", ":")).encode())
    return migration, dict(issues), file_hash, digest.hexdigest()


def _task(record, binding, seen):
    if any(isinstance(value, str) and value.startswith("enc:") for value in record.values()):
        raise ValueError("Encrypted source rows are unsupported.")
    list_id, task_id = identifier(record["gtasks_list_id"]), identifier(record["gtasks_task_id"])
    if record["source_key"] != gt_key(list_id, task_id):
        raise ValueError("Unverified legacy key.")
    account, owner = binding
    identity = (account, task_id)
    if identity in seen:
        raise ValueError("Duplicate provider task.")
    raw_overrides = record.get("overrides")
    if raw_overrides and not isinstance(json.loads(raw_overrides), dict):
        raise ValueError("Invalid legacy overrides.")
    fields = display_values(dict(record, link=""))
    title = fields["title"]
    assignee = fields["assignee"]
    if not isinstance(title, str) or not title.strip() or len(title) > 160 or not title.isprintable():
        raise ValueError("Invalid title.")
    if not isinstance(assignee, str) or len(assignee) > 160 or (assignee and not assignee.isprintable()):
        raise ValueError("Invalid assignee.")
    status = record["status"]
    remote_status = EXTERNAL_STATUS.get(record["ext_status"])
    if status not in (ST_IN_WORK, ST_DONE, ST_CANCELLED, ST_OVERDUE) or remote_status is None:
        raise ValueError("Unverified source status.")
    deadline = fields["deadline"] or ""
    if deadline:
        parsed = datetime.strptime(deadline, "%d.%m.%Y")
        if parsed.strftime("%d.%m.%Y") != deadline:
            raise ValueError("Invalid legacy deadline.")
        deadline = parsed.date().isoformat()
    raw_archive = json.dumps(record, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    parent = identifier(record["gtasks_parent_id"]) if record.get("gtasks_parent_id") else None
    position = identifier(record["gtasks_position"]) if record.get("gtasks_position") else None
    link = email_link({"links": [{"type": "email", "link": record.get("link")}]})
    seen.add(identity)
    return (account, owner, _external_key("gtasks", list_id, task_id), list_id, task_id, parent, position,
            link, title, deadline, assignee, status, remote_status, raw_archive, record["source_key"])


def plan(source, bindings):
    rows, issues, source_sha, fingerprint = _read(source, _mapping(bindings))
    return {"source_sha256": source_sha, "fingerprint": fingerprint, "planned": len(rows), "issues": issues}


def apply_fixture(workspace, source, bindings, expected_fingerprint):
    """Apply one verified synthetic snapshot atomically. Replays never overwrite local edits."""
    workspace.require_fixture_writes()
    rows, issues, source_sha, fingerprint = _read(source, _mapping(bindings))
    if fingerprint != expected_fingerprint:
        raise Rejected(409, "Исходная копия или сопоставление аккаунтов изменились.")
    if issues.keys() - {"other_sources"}:
        raise Rejected(409, "Требуется ручная сверка задач или аккаунтов.")
    migrated = 0
    with workspace.connect(write=True) as db:
        if db.execute("PRAGMA application_id").fetchone()[0] != FIXTURE_SCHEMA_ID:
            raise Rejected(403, "Требуется база фикстур.")
        db.execute("""CREATE TABLE IF NOT EXISTS web_legacy_gtask_archive (
            space INTEGER NOT NULL REFERENCES spaces(id), legacy_key TEXT NOT NULL,
            task INTEGER REFERENCES tasks(id) ON DELETE SET NULL, source_sha256 TEXT NOT NULL,
            payload TEXT NOT NULL, PRIMARY KEY(space, legacy_key))""")
        for (account, owner, external_id, lid, tid, parent, position, link, title, due, assignee, status,
             remote_status, archive, legacy_key) in rows:
            space = workspace.actor(db, account)["space"]
            db.execute("INSERT OR IGNORE INTO web_google_task_owner VALUES (?,?)", (space, owner))
            if db.execute("SELECT subject_key FROM web_google_task_owner WHERE space=?", (space,)).fetchone()[0] != owner:
                raise Rejected(409, "Пространство привязано к другому Google-аккаунту.")
            existing = db.execute("""SELECT payload FROM web_legacy_gtask_archive
                WHERE space=? AND legacy_key=?""", (space, legacy_key)).fetchone()
            if existing is not None:
                if existing["payload"] != archive:
                    raise Rejected(409, "Содержимое ранее импортированной исходной задачи изменилось.")
                continue
            if db.execute("""SELECT 1 FROM web_google_task_source WHERE space=? AND provider_id=?
                UNION ALL SELECT 1 FROM tasks WHERE space=? AND external_id=?""",
                (space, tid, space, external_id)).fetchone():
                raise Rejected(409, "Задача уже существует без подтверждённой миграционной записи.")
            task = db.execute("INSERT INTO tasks(space,title,status,external_id) VALUES (?,?,?,?) RETURNING id",
                              (space, title, status, external_id)).fetchone()[0]
            db.execute("""INSERT INTO demo_task_details(task,due,assigner,source,visibility,protocol)
                VALUES (?,?,'','Google Tasks','personal',NULL)""", (task, due))
            if assignee:
                db.execute("INSERT INTO demo_task_assignees(task,assignee) VALUES (?,?)", (task, assignee))
            db.execute("""INSERT INTO web_google_task_source
                (space,external_id,task,list_id,provider_id,parent_id,position,email_link,updated,title,due,status,
                 manual_title,manual_due) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,1)""",
                (space, external_id, task, lid, tid, parent, position, link, UNOBSERVED_GOOGLE_REVISION,
                 title, due, remote_status))
            db.execute("INSERT INTO web_legacy_gtask_archive VALUES (?,?,?,?,?)",
                       (space, legacy_key, task, source_sha, archive))
            migrated += 1
    return {"created": migrated, "skipped_other_sources": issues.get("other_sources", 0)}
