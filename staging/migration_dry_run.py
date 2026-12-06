"""Inventory an offline synthetic migration bundle without applying changes.

The inputs remain the authoritative archives. The report contains counts and
file digests only; it must not contain source records, credentials or identifiers.
"""
import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

from my_tasks import HEADER_V2, KEY_GTASKS, KEY_MYMEET_ASSIGNED, KEY_PROTOCOL, KEY_TELEGRAM

FORMAT = "neuroday-migration-sheet-export-v1"
LEGACY_HEADER = ("№", "Дата", "Совещание", "Задача", "Ответственный", "Срок", "Статус", "mtg_id")
PROTOCOL_HEADER = ("№", "Дата", "Задача", "Ответственный", "Срок", "Статус", "mtg_id")
REQUIRED = {
    "users": {"telegram_id"},
    "contacts": {"telegram_id", "name_lower"},
    "my_tasks": {"telegram_id", "source_key", "status"},
}
KNOWN_TABLES = set(REQUIRED) | {
    "analytics_events", "analytics_meta", "analytics_users", "events", "my_tasks_sync",
    "mymeet_imported", "mymeet_sync_state", "oauth_states",
}


class InvalidBundle(ValueError):
    """The inputs are unsuitable for a migration rehearsal."""


def local_file(path):
    path = Path(path).absolute()
    if path.is_symlink() or not path.is_file():
        raise InvalidBundle("Expected a regular offline file.")
    return path


def source_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def sqlite_inventory(path):
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise InvalidBundle("Use a clean standalone SQLite backup without sidecar files.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA trusted_schema = OFF")
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise InvalidBundle("SQLite quick_check failed.")
        tables = {name for schema, name, kind, *_ in db.execute("PRAGMA table_list")
                  if schema == "main" and kind == "table" and not name.startswith("sqlite_")}
        for name, required in REQUIRED.items():
            if name not in tables or not required <= {row[1] for row in db.execute(f"PRAGMA table_info({name})")}:
                raise InvalidBundle("Expected the legacy bot SQLite schema.")

        members = {owner for (owner,) in db.execute("SELECT telegram_id FROM users")}
        tasks = {}
        conflicts = Counter()
        for owner, key, status in db.execute("SELECT telegram_id, source_key, status FROM my_tasks"):
            if owner not in members:
                conflicts["sqlite_tasks_without_owner"] += 1
            if not isinstance(key, str) or not key.strip():
                conflicts["sqlite_tasks_without_key"] += 1
                continue
            qualified = (owner, key)
            if qualified in tasks:
                conflicts["sqlite_duplicate_task_keys"] += 1
                continue
            tasks[qualified] = status
        conflicts["sqlite_contacts_without_owner"] = db.execute(
            "SELECT COUNT(*) FROM contacts AS c LEFT JOIN users AS u USING(telegram_id) "
            "WHERE u.telegram_id IS NULL"
        ).fetchone()[0]
        rows = {name: db.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                for name in KNOWN_TABLES & tables}
    return members, tasks, rows, len(tables - KNOWN_TABLES), conflicts


def grid_rows(sheet):
    """Reassemble Sheets API GridData, including sparse ranges and extra columns."""
    rows = {}
    for grid in sheet.get("data", []):
        row_offset, column_offset = grid.get("startRow", 0), grid.get("startColumn", 0)
        if type(row_offset) is not int or type(column_offset) is not int or min(row_offset, column_offset) < 0:
            raise InvalidBundle("Invalid Sheets grid offsets.")
        for row_number, row in enumerate(grid.get("rowData", []), row_offset):
            cells = rows.setdefault(row_number, {})
            for column, cell in enumerate(row.get("values", []), column_offset):
                if column in cells and cells[column] != cell:
                    raise InvalidBundle("Overlapping Sheets grids disagree.")
                cells[column] = cell
    return [rows[number] for number in sorted(rows)]


def displayed_text(cell):
    value = cell.get("formattedValue")
    if not isinstance(value, str):
        value = cell.get("userEnteredValue", {}).get("stringValue", "")
    return value.strip()


def stable_key(cell):
    # A calculated or merely formatted display value is not an identity.
    value = cell.get("userEnteredValue", {}).get("stringValue")
    return value.strip() if isinstance(value, str) else ""


def sheet_inventory(document, members, db_tasks, conflicts):
    if document["format"] != FORMAT or document["data_class"] != "synthetic":
        raise InvalidBundle("Only an explicitly synthetic offline export is supported.")
    captured = Counter()
    rows_by_key = {}
    workbook_ids = set()
    for workbook in document["workbooks"]:
        owner = workbook["owner_telegram_id"]
        if type(owner) is not int or owner <= 0 or owner not in members:
            raise InvalidBundle("Every workbook needs an explicit valid owner in the SQLite snapshot.")
        export = workbook["spreadsheet"]
        book_id = export["spreadsheetId"]
        if not isinstance(book_id, str) or not book_id or book_id in workbook_ids:
            raise InvalidBundle("Workbook IDs must be unique and non-empty.")
        workbook_ids.add(book_id)
        comments = workbook.get("drive_comments")
        if workbook.get("grid_complete") is not True:
            conflicts["incomplete_grids"] += 1
        if comments is None or workbook.get("comments_complete") is not True:
            conflicts["incomplete_comment_exports"] += 1
        if comments is not None and not isinstance(comments, list):
            raise InvalidBundle("Drive comments must be a list.")
        captured["comments"] += len(comments or [])
        for sheet in export["sheets"]:
            captured["sheets"] += 1
            kind = None
            for row in grid_rows(sheet):
                cells = {column: displayed_text(cell) for column, cell in row.items()}
                cells_read = tuple(cells.get(column, "") for column in range(8))
                captured["formula_cells"] += sum(
                    "formulaValue" in cell.get("userEnteredValue", {}) for cell in row.values()
                )
                captured["cell_notes"] += sum(bool(cell.get("note")) for cell in row.values())
                if cells_read == tuple(HEADER_V2):
                    kind = "tasks_v2"
                elif cells_read == LEGACY_HEADER:
                    kind = "tasks_legacy"
                elif cells_read[:7] == PROTOCOL_HEADER:
                    kind = "protocol"
                else:
                    task_index = 2 if kind == "protocol" else 3
                    if cells.get(task_index) and kind:
                        captured[kind + "_rows"] += 1
                        if kind == "tasks_v2":
                            index_task_row(owner, row, cells_read[6], rows_by_key, conflicts)
                        else:
                            conflicts["legacy_or_protocol_rows_need_mapping"] += 1
                    elif any(cells.values()):
                        captured["other_rows"] += 1

                known_width = 7 if kind == "protocol" else 8 if kind else 0
                captured["nonstandard_cells"] += sum(
                    column >= known_width and bool(cell.get("userEnteredValue") or cell.get("note"))
                    for column, cell in row.items()
                )
    common = db_tasks.keys() & rows_by_key.keys()
    captured["workbooks"] = len(workbook_ids)
    captured["matching_stable_task_keys"] = len(common)
    captured["sqlite_only_stable_task_keys"] = len(db_tasks.keys() - rows_by_key.keys())
    captured["sheets_only_stable_task_keys"] = len(rows_by_key.keys() - db_tasks.keys())
    conflicts["status_differences"] = sum(db_tasks[key] != rows_by_key[key] for key in common)
    return captured


def index_task_row(owner, row, status, indexed, conflicts):
    key = stable_key(row.get(7, {}))
    if key.startswith(KEY_MYMEET_ASSIGNED):
        conflicts["deferred_mymeet_rows"] += 1
    elif not any(key.startswith(prefix) and len(key) > len(prefix)
                 for prefix in (KEY_PROTOCOL, KEY_GTASKS, KEY_TELEGRAM)):
        conflicts["sheets_rows_without_stable_key"] += 1
    elif (owner, key) in indexed:
        conflicts["sheets_duplicate_task_keys"] += 1
    else:
        indexed[owner, key] = status


def inventory(database, sheet_export):
    database, sheet_export = local_file(database), local_file(sheet_export)
    baseline = {"sqlite_sha256": source_digest(database), "sheets_export_sha256": source_digest(sheet_export)}
    try:
        members, tasks, rows, unknown, conflicts = sqlite_inventory(database)
        with sheet_export.open(encoding="utf-8") as stream:
            captured = sheet_inventory(json.load(stream), members, tasks, conflicts)
    except (AttributeError, KeyError, TypeError, ValueError, sqlite3.Error) as exc:
        if isinstance(exc, InvalidBundle):
            raise
        raise InvalidBundle("Input is not a supported offline bundle.") from None
    if baseline != {"sqlite_sha256": source_digest(database), "sheets_export_sha256": source_digest(sheet_export)}:
        raise InvalidBundle("An input changed during the run.")
    return {
        "mode": "offline_dry_run",
        "source_digests": baseline,
        "sqlite_table_rows": rows,
        "sqlite_unknown_tables_preserved_in_source": unknown,
        "sheet_inventory": dict(captured),
        "issues": {key: value for key, value in conflicts.items() if value},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sqlite_snapshot", help="standalone synthetic legacy SQLite snapshot")
    parser.add_argument("sheet_export", help="offline synthetic Sheets and Drive JSON bundle")
    args = parser.parse_args()
    try:
        report = inventory(args.sqlite_snapshot, args.sheet_export)
    except (InvalidBundle, OSError, RecursionError):
        parser.exit(2, "Dry run refused: malformed, unsupported or changing input. Source files were not written.\n")
    print(json.dumps(report, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
