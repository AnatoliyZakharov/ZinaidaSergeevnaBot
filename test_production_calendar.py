import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from demo_core import Rejected, Workspace
from production_calendar import Calendar, FEDERAL, iso, load_catalog, preference, prepare


class ProductionCalendarTests(unittest.TestCase):
    def test_federal_dates_and_arithmetic(self):
        calendar = Calendar()
        for raw, kind, shortened in (
            ("2026-01-07", "federal_holiday", 0),
            ("2026-04-30", "shortened", 1),
            ("2026-12-31", "transferred_off", 0),
            ("2027-01-01", "federal_holiday", 0),
            ("2027-02-20", "working_weekend", 1),
            ("2027-02-22", "transferred_off", 0),
            ("2027-04-25", "weekend", 0),
        ):
            with self.subTest(raw=raw):
                result = calendar.day(iso(raw))
                self.assertEqual((result["kind"], result["shortened_hours"]), (kind, shortened))
        for year in (2026, 2027):
            self.assertEqual(calendar.working_days(date(year, 1, 1), date(year, 12, 31)), 247)
        self.assertTrue(calendar.day(date(2027, 2, 20))["working"])
        self.assertEqual(calendar.next_working_day(date(2027, 2, 20)), date(2027, 2, 24))
        self.assertEqual(calendar.working_days(date(2027, 2, 19), date(2027, 2, 24)), 3)
        self.assertEqual([x["date"] for x in calendar.range(date(2028, 2, 28), 3, FEDERAL)["days"]],
                         ["2028-02-28", "2028-02-29", "2028-03-01"])
        self.assertTrue(calendar.range(date(2028, 1, 1), 1, FEDERAL)["coverage"])

    def test_regional_rules(self):
        calendar = Calendar()
        for raw in ("2026-04-21", "2027-05-11"):
            regional = calendar.day(iso(raw), "Саратовская область")
            self.assertEqual((regional["label"], regional["holiday"], regional["working"]),
                             ("Радоница", True, False))
            self.assertTrue(calendar.day(iso(raw))["working"])
        for day, region in (("2026-05-27", "Республика Татарстан"),
                            ("2026-10-11", "Республика Башкортостан"),
                            ("2026-05-29", "Республика Дагестан")):
            self.assertEqual(calendar.day(iso(day), region)["kind"], "regional_holiday")
        self.assertEqual(calendar.day(iso("2026-04-27"), "Республика Саха (Якутия)")["kind"],
                         "regional_note")
        self.assertIn("не проверены", calendar.range(date(2026, 4, 21), 1, "Москва")["coverage"])

    def test_controlled_updates_preserve_and_restore(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            calendar = Calendar(root)
            source = root / "candidate.json"
            data = json.loads(json.dumps(calendar.catalog()))
            original_version = data["version"]
            source.write_text('{"version": "a", "version": "b"}')
            with self.assertRaises(ValueError):
                load_catalog(source)
            data["version"] += ".1"
            row = data["overrides"][FEDERAL].pop("2026-01-09")
            source.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                calendar.install(source)
            self.assertEqual(calendar.catalog()["version"], original_version)
            data["overrides"][FEDERAL]["2026-01-09"] = row
            source.write_text(json.dumps(data))
            calendar.install(source)
            self.assertEqual(calendar.catalog()["version"], data["version"])
            calendar.path.write_text("corrupt")
            self.assertEqual(calendar.catalog()["version"], data["version"])
            self.assertEqual(Calendar(root).catalog()["version"], original_version)
            calendar.rollback()
            self.assertEqual(calendar.catalog()["version"], original_version)

    def test_region_preference_is_isolated(self):
        with tempfile.TemporaryDirectory() as path:
            workspace = Workspace(Path(path) / "workspace.sqlite")
            workspace.initialize(allow_fixtures=True)
            baseline = workspace.snapshot(1)
            prepare(workspace)
            self.assertEqual(preference(workspace, 1), FEDERAL)
            preference(workspace, 1, "Саратовская область")
            self.assertEqual(preference(workspace, 2), FEDERAL)
            self.assertEqual(preference(workspace, 1), "Саратовская область")
            self.assertEqual(workspace.snapshot(1), baseline)
            with self.assertRaises(Rejected):
                preference(workspace, 1, "<script>")
