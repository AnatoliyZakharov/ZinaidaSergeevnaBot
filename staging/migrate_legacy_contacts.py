"""Plan and apply an address-book transfer on explicitly marked synthetic copies."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

from demo_core import Rejected, Workspace
from neuroday_contacts import _contact_fields, insert_contact, prepare
from staging.migrate_legacy_google_tasks import FIXTURE_VERSION, LEGACY_TASK_FIXTURE_ID
from staging.migration_dry_run import InvalidBundle, local_file, source_digest


def _read(source, bindings):
    if (not isinstance(bindings, dict) or any(type(owner) is not int or type(account) is not int
            or not 1 <= owner < 2**63 or not 1 <= account < 2**63 for owner, account in bindings.items())
            or len(set(bindings.values())) != len(bindings)):
        raise InvalidBundle("Expected one-to-one contact ownership mapping.")
    path = local_file(source)
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise InvalidBundle("Use a standalone legacy SQLite fixture copy.")
    source_hash = source_digest(path)
    plan_rows, issues = [], 0
    seen = set()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if (db.execute("PRAGMA application_id").fetchone()[0],
                db.execute("PRAGMA user_version").fetchone()[0]) != (LEGACY_TASK_FIXTURE_ID, FIXTURE_VERSION):
            raise InvalidBundle("Expected an explicitly marked legacy fixture.")
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise InvalidBundle("Legacy SQLite quick_check failed.")
        db.row_factory = sqlite3.Row
        if not {"telegram_id", "name_lower", "display_name", "email"} <= {
            row["name"] for row in db.execute("PRAGMA table_info(contacts)")
        }:
            raise InvalidBundle("Expected legacy contacts schema.")
        owners = {row[0] for row in db.execute("SELECT telegram_id FROM users")}
        for row in db.execute("SELECT * FROM contacts ORDER BY telegram_id,name_lower"):
            owner, key = row["telegram_id"], row["name_lower"]
            try:
                if (owner not in owners or owner not in bindings or not isinstance(key, str)
                        or not 1 <= len(key) <= 120 or not key.isprintable() or (owner, key) in seen):
                    raise ValueError
                seen.add((owner, key))
                fields = _contact_fields({"first_name": row["display_name"], "email": row["email"]})
                archive = json.dumps(dict(row), ensure_ascii=True, sort_keys=True)
            except (TypeError, ValueError, Rejected):
                issues += 1
                continue
            plan_rows.append((owner, bindings[owner], key, fields, archive))
    if source_digest(path) != source_hash:
        raise InvalidBundle("Legacy SQLite fixture changed while reading.")
    manifest = json.dumps([source_hash, sorted(bindings.items())], separators=(",", ":"))
    return plan_rows, issues, source_hash, hashlib.sha256(manifest.encode()).hexdigest()


def plan(source, bindings):
    rows, issues, source_hash, fingerprint = _read(source, bindings)
    return {"planned": len(rows), "issues": issues, "source_sha256": source_hash, "fingerprint": fingerprint}


def apply_fixture(workspace: Workspace, source, bindings, expected_fingerprint):
    workspace.require_fixture_writes()
    if Path(source).resolve() == workspace.path.resolve():
        raise Rejected(400, "Источник и копия назначения должны отличаться.")
    rows, issues, _, fingerprint = _read(source, bindings)
    if fingerprint != expected_fingerprint or issues:
        raise Rejected(409, "План устарел или содержит неподтверждённые контакты.")
    prepare(workspace)
    created = 0
    with workspace.connect(write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS web_legacy_contact_owner (
            owner INTEGER PRIMARY KEY, space INTEGER NOT NULL UNIQUE REFERENCES spaces(id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS web_legacy_contact_archive (
            owner INTEGER NOT NULL REFERENCES web_legacy_contact_owner(owner),
            legacy_key TEXT NOT NULL, contact INTEGER REFERENCES web_contacts(id) ON DELETE SET NULL,
            payload TEXT NOT NULL, PRIMARY KEY(owner,legacy_key))""")
        for owner, account, key, fields, archive in rows:
            space = workspace.actor(db, account)["space"]
            db.execute("INSERT OR IGNORE INTO web_legacy_contact_owner VALUES (?,?)", (owner, space))
            bound = db.execute("SELECT space FROM web_legacy_contact_owner WHERE owner=?", (owner,)).fetchone()
            if bound is None or bound["space"] != space:
                raise Rejected(409, "Привязка владельца справочника изменилась.")
            previous = db.execute("SELECT payload FROM web_legacy_contact_archive WHERE owner=? AND legacy_key=?",
                                  (owner, key)).fetchone()
            if previous is not None:
                if previous["payload"] != archive:
                    raise Rejected(409, "Историческая запись контакта изменилась.")
                continue
            if db.execute("SELECT 1 FROM web_contacts WHERE space=? AND (name_key=? OR email_key=?)",
                          (space, fields[5], fields[8])).fetchone():
                raise Rejected(409, "Контакт уже существует. Требуется явное сопоставление.")
            item = insert_contact(db, space, fields)
            db.execute("INSERT INTO web_legacy_contact_archive VALUES (?,?,?,?)", (owner, key, item["id"], archive))
            created += 1
    return {"created": created}
