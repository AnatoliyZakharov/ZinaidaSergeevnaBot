"""Rehearse legacy Telegram and protocol task migration using explicit fixture provenance."""

from collections import Counter
from contextlib import closing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from demo_core import FIXTURE_SCHEMA_ID, Rejected
from my_tasks import KEY_PROTOCOL, KEY_TELEGRAM, SRC_PROTOCOL, SRC_TELEGRAM, STATUS_VALUES, display_values
from neuroday_imports import _external_key
from staging.migrate_legacy_google_tasks import FIXTURE_VERSION, LEGACY_TASK_FIXTURE_ID
from staging.migration_dry_run import InvalidBundle, local_file, source_digest

COLUMNS = {"telegram_id", "source", "source_key", "title", "origin", "assignee", "deadline", "status"}
SOURCES = {SRC_PROTOCOL: ("MYmeet", "work"), SRC_TELEGRAM: ("Telegram", "personal")}


def _id(value):
    return type(value) is int and 0 < value < 2**63


def _stable_key(value, source):
    if not isinstance(value, str) or not 1 <= len(value) <= 4096:
        return False
    if source == SRC_TELEGRAM:
        return re.fullmatch(KEY_TELEGRAM + r"[0-9a-f]{32}", value) is not None
    return value.startswith(KEY_PROTOCOL) and len(value) > len(KEY_PROTOCOL) and value.isprintable()


def _mappings(bindings, protocol_targets):
    if (any(not _id(owner) or not _id(account) for owner, account in bindings.items())
            or len(set(bindings.values())) != len(bindings)):
        raise InvalidBundle("Ambiguous synthetic identity mapping.")
    for key, protocol in protocol_targets.items():
        if (not isinstance(key, tuple) or len(key) != 2 or not _id(key[0])
                or not _stable_key(key[1], SRC_PROTOCOL) or not _id(protocol)):
            raise InvalidBundle("Invalid synthetic protocol evidence.")


def _values(row):
    if any(isinstance(value, str) and value.startswith("enc:") for value in row.values()):
        raise ValueError("Encrypted source rows are unsupported.")
    if row.get("overrides") and not isinstance(json.loads(row["overrides"]), dict):
        raise ValueError("Invalid manual edits.")
    fields = display_values(dict(row, link=""))
    title, assignee, origin = (fields[key] for key in ("title", "assignee", "origin"))
    if not isinstance(title, str) or not title.strip() or len(title) > 160 or not title.isprintable():
        raise ValueError("Invalid legacy title.")
    if not isinstance(assignee, str) or (assignee and not assignee.isprintable()) or len(assignee) > 160:
        raise ValueError("Invalid legacy assignee.")
    assigner = ""
    if row["source"] == SRC_TELEGRAM and isinstance(origin, str) and origin.startswith("Telegram — "):
        assigner = origin.removeprefix("Telegram — ")
        if len(assigner) > 160 or (assigner and not assigner.isprintable()):
            raise ValueError("Invalid legacy assigner.")
    due = fields["deadline"]
    if due:
        date_value = datetime.strptime(due, "%d.%m.%Y")
        if date_value.strftime("%d.%m.%Y") != due:
            raise ValueError("Invalid legacy deadline.")
        due = date_value.date().isoformat()
    elif due != "":
        raise ValueError("Invalid legacy deadline.")
    if row["status"] not in STATUS_VALUES:
        raise ValueError("Invalid legacy status.")
    return title, assignee, assigner, due, row["status"]


def _read(source, bindings, protocol_targets):
    _mappings(bindings, protocol_targets)
    path = local_file(source)
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise InvalidBundle("Use a standalone legacy SQLite fixture copy.")
    file_hash = source_digest(path)
    rows, seen = [], set()
    issues = Counter()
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
        if not COLUMNS <= columns or "telegram_id" not in user_columns:
            raise InvalidBundle("Expected the legacy tasks and users schema.")
        owners = {row["telegram_id"] for row in db.execute("SELECT telegram_id FROM users")}
        for source_row in db.execute("SELECT * FROM my_tasks ORDER BY telegram_id, source_key"):
            row = dict(source_row)
            origin, key, legacy_owner = row["source"], row["source_key"], row["telegram_id"]
            if origin not in SOURCES:
                issues["other_sources"] += 1
                continue
            account = bindings.get(legacy_owner)
            if legacy_owner not in owners or account is None:
                issues["missing_identity"] += 1
                continue
            if (account, key) in seen or not _stable_key(key, origin):
                issues["invalid_or_duplicate_key"] += 1
                continue
            seen.add((account, key))
            protocol = protocol_targets.get((legacy_owner, key)) if origin == SRC_PROTOCOL else None
            if origin == SRC_PROTOCOL and protocol is None:
                issues["unverified_protocol"] += 1
                continue
            try:
                payload = json.dumps(row, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
                rows.append((legacy_owner, account, key, protocol, origin, _values(row), payload))
            except (TypeError, ValueError):
                issues["invalid_task_values"] += 1
    if file_hash != source_digest(path):
        raise InvalidBundle("Legacy SQLite fixture changed during reading.")
    digest = hashlib.sha256(json.dumps(
        [file_hash, sorted(bindings.items()), sorted(protocol_targets.items())],
        separators=(",", ":"), ensure_ascii=True).encode())
    return rows, dict(issues), file_hash, digest.hexdigest()


def plan(source, bindings, protocol_targets):
    rows, issues, source_sha, fingerprint = _read(source, bindings, protocol_targets)
    return {"source_sha256": source_sha, "fingerprint": fingerprint, "planned": len(rows), "issues": issues}


def apply_fixture(workspace, source, bindings, protocol_targets, expected_fingerprint):
    workspace.require_fixture_writes()
    rows, issues, source_sha, fingerprint = _read(source, bindings, protocol_targets)
    if fingerprint != expected_fingerprint:
        raise Rejected(409, "Исходная копия или сопоставление изменились.")
    if issues.keys() - {"other_sources"}:
        raise Rejected(409, "Требуется ручная сверка задач, аккаунтов или протоколов.")

    created = 0
    with workspace.connect(write=True) as db:
        if db.execute("PRAGMA application_id").fetchone()[0] != FIXTURE_SCHEMA_ID:
            raise Rejected(403, "Требуется база фикстур.")
        db.execute("""CREATE TABLE IF NOT EXISTS web_legacy_incoming_task_archive (
            space INTEGER NOT NULL REFERENCES spaces(id), legacy_key TEXT NOT NULL,
            protocol INTEGER REFERENCES demo_protocols(id), task INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
            source_sha256 TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(space, legacy_key))""")
        db.execute("""CREATE TABLE IF NOT EXISTS web_legacy_incoming_owner (
            owner INTEGER PRIMARY KEY, space INTEGER NOT NULL UNIQUE REFERENCES spaces(id))""")
        for owner, account, legacy_key, protocol, origin, values, payload in rows:
            space = workspace.actor(db, account)["space"]
            db.execute("INSERT OR IGNORE INTO web_legacy_incoming_owner VALUES (?,?)", (owner, space))
            bound = db.execute("SELECT space FROM web_legacy_incoming_owner WHERE owner=?", (owner,)).fetchone()
            if bound is None or bound["space"] != space:
                raise Rejected(409, "Пространство исторического владельца изменилось.")
            if protocol is not None and not db.execute("SELECT 1 FROM demo_protocols WHERE id=? AND space=?",
                                                       (protocol, space)).fetchone():
                raise Rejected(409, "Протокол не подтверждён в пространстве владельца.")
            existing = db.execute("""SELECT protocol,payload FROM web_legacy_incoming_task_archive
                WHERE space=? AND legacy_key=?""", (space, legacy_key)).fetchone()
            if existing is not None:
                if existing["protocol"] != protocol or existing["payload"] != payload:
                    raise Rejected(409, "Ранее импортированная исходная запись изменилась.")
                continue
            title, assignee, assigner, due, status = values
            external = _external_key("legacy-incoming", legacy_key)
            source_name, visibility = SOURCES[origin]
            inserted = db.execute("""INSERT INTO tasks(space,title,status,external_id) VALUES (?,?,?,?)
                ON CONFLICT(space,external_id) DO NOTHING RETURNING id""", (space, title, status, external)).fetchone()
            if inserted is None:
                raise Rejected(409, "Задача уже существует без подтверждённой миграционной записи.")
            task = inserted["id"]
            db.execute("""INSERT INTO demo_task_details(task,due,assigner,source,visibility,protocol)
                VALUES (?,?,?,?,?,?)""", (task, due, assigner, source_name, visibility, protocol))
            if assignee:
                db.execute("INSERT INTO demo_task_assignees(task,assignee) VALUES (?,?)", (task, assignee))
            db.execute("INSERT INTO web_legacy_incoming_task_archive VALUES (?,?,?,?,?,?)",
                       (space, legacy_key, protocol, task, source_sha, payload))
            created += 1
    return {"created": created, "skipped_other_sources": issues.get("other_sources", 0)}
