import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from my_tasks import HEADER_V2
from staging.migration_dry_run import FORMAT, InvalidBundle, inventory


class NeurodayMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.db = root / "legacy.sqlite"
        self.sheet = root / "sheets.json"
        with sqlite3.connect(self.db) as connection:
            connection.executescript("""
                CREATE TABLE users (telegram_id INTEGER PRIMARY KEY, google_access_token TEXT);
                INSERT INTO users VALUES (101,'__SYNTHETIC_TOKEN__'),(202,NULL);
                CREATE TABLE contacts (telegram_id INTEGER, name_lower TEXT, nickname TEXT);
                INSERT INTO contacts VALUES (101,'example','private fixture nickname');
                CREATE TABLE my_tasks (telegram_id INTEGER, source_key TEXT, status TEXT, custom BLOB);
                INSERT INTO my_tasks VALUES
                    (101,'gtasks:fixture-list:fixture-task','В работе',X'00AA'),
                    (202,'gtasks:fixture-list:fixture-task','Выполнено',X'BB');
                CREATE TABLE extra (custom_text TEXT);
                INSERT INTO extra VALUES ('__CUSTOM_FIELD__');
            """)
        self.doc = {"format": FORMAT, "data_class": "synthetic", "workbooks": []}

    @staticmethod
    def row(values):
        return {"values": [{"userEnteredValue": {"stringValue": text}} for text in values]}

    def add_workbook(self, owner, rows, *, book="book-demo", complete=True):
        self.doc["workbooks"].append({
            "owner_telegram_id": owner,
            "grid_complete": complete,
            "comments_complete": complete,
            "drive_comments": [{"content": "__PRIVATE_COMMENT__", "replies": [{"content": "reply"}]}],
            "spreadsheet": {"spreadsheetId": book, "sheets": [
                {"properties": {"title": "__PRIVATE_TAB__"}, "data": [{"rowData": rows}]},
            ]},
        })

    def save_export(self):
        self.sheet.write_text(json.dumps(self.doc, ensure_ascii=False), encoding="utf-8")

    def test_stable_matching_is_owner_scoped_and_report_contains_no_records(self):
        task = self.row(("1", "", "", "__PRIVATE_TITLE__", "", "", "В работе",
                         "gtasks:fixture-list:fixture-task"))
        task["values"].append({
            "userEnteredValue": {"formulaValue": "=A8+1"}, "note": "__PRIVATE_NOTE__",
        })
        self.add_workbook(101, [self.row((*HEADER_V2, "custom")), task])
        self.add_workbook(202, [self.row(HEADER_V2), task], book="other")
        self.save_export()
        originals = (self.db.read_bytes(), self.sheet.read_bytes())
        result = inventory(self.db, self.sheet)
        self.assertEqual(result, inventory(self.db, self.sheet))
        self.assertEqual(originals, (self.db.read_bytes(), self.sheet.read_bytes()))
        self.assertEqual(result["sheet_inventory"]["matching_stable_task_keys"], 2)
        self.assertEqual(result["sheet_inventory"]["formula_cells"], 2)
        self.assertEqual(result["sheet_inventory"]["cell_notes"], 2)
        self.assertEqual(result["sheet_inventory"]["comments"], 2)
        self.assertEqual(result["sheet_inventory"]["nonstandard_cells"], 3)
        self.assertEqual(result["sqlite_unknown_tables_preserved_in_source"], 1)
        self.assertEqual(result["issues"], {"status_differences": 1})
        dumped = json.dumps(result)
        for value in ("__PRIVATE", "__SYNTHETIC_TOKEN__", "__CUSTOM_FIELD__", "=A8+1", "fixture-task"):
            self.assertNotIn(value, dumped)

    def test_reports_duplicates_untrusted_keys_and_unmapped_legacy_rows(self):
        task = self.row(("1", "", "", "Synthetic task", "", "", "В работе",
                         "gtasks:fixture-list:fixture-task"))
        derived = self.row(("2", "", "", "Formula key", "", "", "", ""))
        derived["values"][7] = {"formattedValue": "tg:derived", "userEnteredValue": {"formulaValue": "=A2"}}
        imported = self.row(("3", "", "", "Deferred task", "", "", "", "mymeet_assigned:" + "a" * 64))
        protocol_header = self.row(("№", "Дата", "Задача", "Ответственный", "Срок", "Статус", "mtg_id"))
        protocol_task = self.row(("1", "1.12.2026", "Meeting task", "", "", "В работе", "meeting-fixture"))
        self.add_workbook(101, [self.row(HEADER_V2), task, task, derived, imported,
                                protocol_header, protocol_task], complete=False)
        self.save_export()
        result = inventory(self.db, self.sheet)
        self.assertEqual(result["sheet_inventory"]["matching_stable_task_keys"], 1)
        self.assertEqual(result["sheet_inventory"]["sqlite_only_stable_task_keys"], 1)
        self.assertEqual(result["issues"], {
            "deferred_mymeet_rows": 1,
            "incomplete_comment_exports": 1,
            "incomplete_grids": 1,
            "legacy_or_protocol_rows_need_mapping": 1,
            "sheets_duplicate_task_keys": 1,
            "sheets_rows_without_stable_key": 1,
        })

    def test_refuses_unknown_owner_non_synthetic_and_sqlite_sidecars(self):
        self.add_workbook(999, [self.row(HEADER_V2)])
        self.save_export()
        with self.assertRaises(InvalidBundle):
            inventory(self.db, self.sheet)
        self.doc["workbooks"][0]["owner_telegram_id"] = 101
        self.doc["data_class"] = "production"
        self.save_export()
        with self.assertRaises(InvalidBundle):
            inventory(self.db, self.sheet)
        self.doc["data_class"] = "synthetic"
        self.save_export()
        Path(str(self.db) + "-wal").touch()
        with self.assertRaises(InvalidBundle):
            inventory(self.db, self.sheet)

    def test_preserves_sparse_grid_and_rejects_conflicting_overlaps(self):
        self.add_workbook(101, [self.row(HEADER_V2)])
        exported = self.doc["workbooks"][0]["spreadsheet"]["sheets"][0]["data"]
        exported.append({"startRow": 1, "startColumn": 3, "rowData": [
            self.row(("Offset task", "", "", "В работе", "gtasks:fixture-list:fixture-task")),
        ]})
        self.save_export()
        self.assertEqual(inventory(self.db, self.sheet)["sheet_inventory"]["matching_stable_task_keys"], 1)
        exported.append({"startRow": 1, "startColumn": 3, "rowData": [self.row(("Conflict",))]})
        self.save_export()
        with self.assertRaises(InvalidBundle):
            inventory(self.db, self.sheet)
