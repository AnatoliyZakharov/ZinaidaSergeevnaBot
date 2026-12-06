"""Plan conversion of legacy Neuroday wall-clock schedule data without writes."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from demo_core import FIXTURE_SCHEMA_ID, SCHEMA_ID, Rejected, Workspace


def _utc(value, zone):
    try:
        wall_time = datetime.fromisoformat(value)
        if wall_time.tzinfo is not None or wall_time.isoformat(timespec="minutes") != value:
            raise ValueError
    except (TypeError, ValueError):
        return None, "invalid_wall_time"

    candidates = set()
    for fold in (0, 1):
        try:
            candidate = wall_time.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
            if candidate.astimezone(zone).replace(tzinfo=None) == wall_time:
                candidates.add(candidate)
        except (OverflowError, ValueError):
            return None, "invalid_wall_time"
    if not candidates:
        return None, "dst_gap"
    if len(candidates) != 1:
        return None, "dst_ambiguous"
    return candidates.pop(), None


def _iso_instant(instant):
    return instant.isoformat(timespec="seconds" if instant.second else "minutes")


def _historical(zones):
    """Return a structured migration plan using explicitly supplied per-space IANA zones.

    Historical zones must describe when legacy data was entered. Using the
    current browser setting would silently shift historical meeting instants.
    """
    historical = {}
    for space, key in zones.items():
        if type(space) is not int or space <= 0 or not isinstance(key, str):
            raise ValueError("Invalid historical timezone mapping.")
        try:
            historical[space] = ZoneInfo(key)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Invalid historical IANA timezone.") from None

    return historical


def plan(path, zones):
    historical = _historical(zones)
    source = Path(path).absolute()
    if source.is_symlink():
        raise ValueError("Symlinks are unsupported for the demo database.")
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only = ON")
        db.execute("BEGIN")
        marker = db.execute("PRAGMA application_id").fetchone()[0]
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if marker not in {SCHEMA_ID, FIXTURE_SCHEMA_ID} or version != 1:
            raise ValueError("Only a ZINA-SAAS-002 demo database is supported.")
        return _collect(db, historical)


def _collect(db, historical):
    digest = hashlib.sha256()
    planned, blocked = [], []
    rows = db.execute("""SELECT s.id,s.space,s.version,s.external_id,s.starts_at,d.ends_at
        FROM schedule s LEFT JOIN demo_meeting_details d ON d.event=s.id ORDER BY s.space,s.id""")
    digest.update(b"neuroday-schedule-utc-source-v1\n")
    digest.update(json.dumps(sorted((space, zone.key) for space, zone in historical.items())).encode())
    digest.update(b"\n")
    for row in rows:
        item_id, space, item_version, _, starts_at, ends_at = row
        digest.update(json.dumps(tuple(row), ensure_ascii=True, separators=(",", ":")).encode())
        digest.update(b"\n")
        zone = historical.get(space)
        if zone is None:
            issue = "historical_zone_missing"
        elif ends_at is None:
            issue = "end_missing"
        else:
            start, issue = _utc(starts_at, zone)
            if issue is None:
                end, issue = _utc(ends_at, zone)
            if issue is None:
                if end <= start:
                    issue = "nonpositive_duration"
                else:
                    planned.append({"id": item_id, "space": space, "version": item_version,
                                    "zone": zone.key,
                                    "starts_at_utc": _iso_instant(start),
                                    "ends_at_utc": _iso_instant(end)})
        if issue is not None:
            blocked.append({"id": item_id, "space": space, "reason": issue})
    return {"source_fingerprint": digest.hexdigest(), "planned": planned, "blocked": blocked}


def apply_fixture(workspace: Workspace, zones, expected_fingerprint):
    """Populate canonical bounds atomically on a marked fixture copy only."""
    workspace.require_fixture_writes()
    historical = _historical(zones)
    with workspace.connect(write=True) as db:
        if db.execute("PRAGMA application_id").fetchone()[0] != FIXTURE_SCHEMA_ID:
            raise Rejected(403, "Требуется база фикстур.")
        result = _collect(db, historical)
        if result["source_fingerprint"] != expected_fingerprint:
            raise Rejected(409, "Исходное расписание изменилось после проверки.")
        if result["blocked"]:
            raise Rejected(409, "Есть встречи, которым требуется ручное сопоставление.")
        db.execute("""CREATE TABLE IF NOT EXISTS demo_schedule_utc (
            event INTEGER PRIMARY KEY REFERENCES schedule(id) ON DELETE CASCADE,
            source_version INTEGER NOT NULL, zone TEXT NOT NULL,
            starts_at TEXT NOT NULL, ends_at TEXT NOT NULL)""")
        existing = {row[0]: tuple(row[1:]) for row in db.execute(
            "SELECT event,source_version,zone,starts_at,ends_at FROM demo_schedule_utc"
        )}
        rows = [(row["id"], row["version"], row["zone"], row["starts_at_utc"], row["ends_at_utc"])
                for row in result["planned"]]
        for event, version, zone, start, end in rows:
            previous = existing.get(event)
            if previous is not None and previous[0] == version and previous != (version, zone, start, end):
                raise Rejected(409, "Для этой версии встречи уже подтверждено другое время UTC.")
        db.executemany("""INSERT INTO demo_schedule_utc VALUES (?,?,?,?,?)
            ON CONFLICT(event) DO UPDATE SET source_version=excluded.source_version,
            zone=excluded.zone,starts_at=excluded.starts_at,ends_at=excluded.ends_at""",
            rows)
        return len(result["planned"])
