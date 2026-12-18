"""Offline five-day Russian production calendar and controlled catalog updates."""
import argparse
import fcntl
import json
import os
import re
import stat
import tempfile
from datetime import date, timedelta
from pathlib import Path

from demo_core import Rejected

DATA = Path(__file__).resolve().parent / "calendar_data"
FEDERAL = "Россия — федеральный календарь"
REGIONS = (FEDERAL, *sorted((DATA / "regions.txt").read_text(encoding="utf-8").splitlines()))
CATALOG = "production-calendar.json"
LIMIT = 128 * 1024
KINDS = {
    "work": "Рабочий день", "weekend": "Выходной",
    "federal_holiday": "Федеральный праздник", "regional_holiday": "Региональный праздник",
    "transferred_off": "Перенесённый выходной", "working_weekend": "Рабочий выходной",
    "shortened": "Сокращённый рабочий день", "regional_note": "Региональная особенность",
}
HOLIDAYS = {(1, day): "Новогодние каникулы" for day in range(1, 9)}
HOLIDAYS.update({(1, 7): "Рождество Христово", (2, 23): "День защитника Отечества",
                 (3, 8): "Международный женский день", (5, 1): "Праздник Весны и Труда",
                 (5, 9): "День Победы", (6, 12): "День России", (11, 4): "День народного единства"})
ONE_DAY = timedelta(days=1)


def iso(value):
    if not isinstance(value, str) or len(value) != 10:
        raise ValueError("Expected an ISO date")
    result = date.fromisoformat(value)
    if result.isoformat() != value or not 1900 <= result.year <= 2199:
        raise ValueError("Date outside the supported range")
    return result


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate calendar key")
        result[key] = value
    return result


def load_catalog(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Expected a regular calendar file")
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("Calendar exceeds size limit")
    data = json.loads(raw, object_pairs_hook=unique_pairs)
    if not isinstance(data, dict) or set(data) != {"version", "updated", "sources", "years", "overrides"}:
        raise ValueError("Invalid catalog fields")
    if not isinstance(data["version"], str) or not re.fullmatch(r"[0-9.]{1,30}", data["version"]):
        raise ValueError("Invalid calendar version")
    iso(data["updated"])
    sources, years, overrides = (data[key] for key in ("sources", "years", "overrides"))
    if not all(isinstance(item, dict) and item for item in (sources, years, overrides)):
        raise ValueError("Expected nonempty catalog sections")
    if "tk" not in sources or any(not isinstance(s, str) or not 1 <= len(s) <= 350 for s in sources.values()):
        raise ValueError("Missing or invalid legal source")
    for year, source in years.items():
        if not re.fullmatch(r"20[0-9]{2}", year) or not isinstance(source, str) or source not in sources:
            raise ValueError("Invalid federal year")
    if FEDERAL not in overrides:
        raise ValueError("Federal exceptions required")
    for region, rules in overrides.items():
        if region not in REGIONS or not isinstance(rules, dict) or not rules:
            raise ValueError("Invalid region rules")
        for day, rule in rules.items():
            if str(iso(day).year) not in years or not isinstance(rule, list) or len(rule) not in (3, 4):
                raise ValueError("Invalid rule")
            kind, label, source = rule[:3]
            permitted = {"working_weekend", "transferred_off", "shortened"}
            if region != FEDERAL:
                permitted |= {"regional_holiday", "regional_note"}
            if not isinstance(kind, str) or kind not in permitted or not isinstance(label, str) or not 1 <= len(label) <= 200:
                raise ValueError("Invalid rule type or label")
            if not isinstance(source, str) or source not in sources or len(rule) == 4 and (
                    type(rule[3]) is not int or rule[3] != 1 or kind not in {"working_weekend", "shortened"}):
                raise ValueError("Invalid rule source or shortening")
    return data


class Calendar:
    def __init__(self, directory=None):
        self.builtin = load_catalog(DATA / "russia.json")
        self.path = Path(directory) / CATALOG if directory is not None else None
        self.previous = self.path.with_suffix(".previous.json") if self.path else None
        self.data = self.builtin
        self.signature = None
        self.loaded_active = False

    def catalog(self):
        if self.path is None:
            return self.data
        paths = (self.path, self.previous)
        signatures = []
        for path in paths:
            try:
                info = path.stat()
                signatures.append((info.st_ino, info.st_size, info.st_mtime_ns))
            except OSError:
                signatures.append(None)
        if signatures != self.signature:
            self.signature = signatures
            for path in paths if not self.loaded_active else paths[:1]:
                try:
                    candidate = load_catalog(path)
                    self._check_coverage(candidate, self.builtin)
                    self.data = candidate
                    self.loaded_active = path == self.path
                    break
                except (OSError, ValueError, RecursionError):
                    continue
        return self.data

    @staticmethod
    def _check_coverage(candidate, original):
        if not original["years"].keys() <= candidate["years"].keys() or any(
            not days.keys() <= candidate["overrides"].get(region, {}).keys()
            for region, days in original["overrides"].items()
        ):
            raise ValueError("Update drops previously verified calendar dates")

    @staticmethod
    def _write(path, data):
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                json.dump(data, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)

    def install(self, source):
        current = self.catalog()
        update = load_catalog(source)
        self._check_coverage(update, current)
        if update["updated"] < current["updated"] or update["version"] == current["version"]:
            raise ValueError("Expected a new catalog version")
        self._write(self.previous, current)
        self._write(self.path, update)

    def rollback(self):
        previous = load_catalog(self.previous)
        self._check_coverage(previous, self.builtin)
        self._write(self.path, previous)

    @staticmethod
    def _holiday(data, day, region):
        regional = data["overrides"].get(region, {}).get(day.isoformat()) if region != FEDERAL else None
        if regional and regional[0] == "regional_holiday":
            return regional
        label = HOLIDAYS.get((day.month, day.day))
        return ["federal_holiday", label, "tk"] if label else None

    def day(self, day, region=FEDERAL, *, data=None):
        data = self.catalog() if data is None else data
        key = day.isoformat()
        regional = data["overrides"].get(region, {}).get(key) if region != FEDERAL else None
        federal = data["overrides"][FEDERAL].get(key)
        rule = self._holiday(data, day, region) or regional or federal
        work = day.weekday() < 5
        if rule:
            kind, label, source = rule[:3]
            shortened = rule[3] if len(rule) == 4 else int(kind == "shortened")
            if kind in {"federal_holiday", "regional_holiday", "transferred_off"}:
                work = False
            if kind in {"working_weekend", "shortened"}:
                work = True
        else:
            kind = "work" if work else "weekend"
            label, source, shortened = KINDS[kind], None, 0
            following = self._holiday(data, day + ONE_DAY, region)
            if work and following:
                kind, label, source, shortened = "shortened", KINDS["shortened"], following[2], 1
        return {"date": key, "kind": kind, "label": label, "working": work, "shortened_hours": shortened,
                "holiday": kind in {"federal_holiday", "regional_holiday"}, "source": data["sources"].get(source),
                "approved_year": str(day.year) in data["years"]}

    def next_working_day(self, day, region=FEDERAL):
        data = self.catalog()
        for offset in range(1, 367):
            candidate = day + timedelta(days=offset)
            if self.day(candidate, region, data=data)["working"]:
                return candidate
        raise ValueError("No working day in the next year")

    def working_days(self, start, end, region=FEDERAL):
        distance = (end - start).days
        if not 0 <= distance <= 3660:
            raise ValueError("Invalid working day interval")
        data = self.catalog()
        return sum(self.day(start + timedelta(days=i), region, data=data)["working"] for i in range(distance + 1))

    def range(self, start, count, region):
        data = self.catalog()
        days = [self.day(start + timedelta(days=i), region, data=data) for i in range(count)]
        if not all(day["approved_year"] for day in days):
            coverage = "Год не проверен полностью. Переносы могут отсутствовать."
        elif region == FEDERAL or region == "Саратовская область":
            coverage = ""
        elif region in data["overrides"]:
            coverage = "Региональное покрытие частичное. Показаны подтверждённые особенности."
        else:
            coverage = "Региональные особенности не проверены. Показан федеральный календарь."
        return {"days": days, "region": region, "version": data["version"],
                "updated": data["updated"], "coverage": coverage}


def prepare(workspace):
    with workspace.connect(write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS demo_calendar_preferences (
            account INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
            region TEXT NOT NULL)""")


def preference(workspace, account, region=None):
    if region is not None and region not in REGIONS:
        raise Rejected(400, "Выберите регион из справочника.")
    with workspace.connect(write=region is not None) as db:
        workspace.actor(db, account)
        if region is not None:
            db.execute("""INSERT INTO demo_calendar_preferences VALUES (?,?)
                ON CONFLICT(account) DO UPDATE SET region=excluded.region""", (account, region))
        row = db.execute("SELECT region FROM demo_calendar_preferences WHERE account=?", (account,)).fetchone()
    return row["region"] if row else FEDERAL


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("install").add_argument("source", type=Path)
    commands.add_parser("rollback")
    args = parser.parse_args()
    calendar = Calendar(args.directory)
    try:
        lock = args.directory / ".production-calendar.lock"
        with lock.open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            if args.command == "install":
                calendar.install(args.source)
            else:
                calendar.rollback()
    except (OSError, ValueError, RecursionError):
        parser.exit(1, "Calendar update rejected; verify file, coverage and permissions.\n")
    print(calendar.catalog()["version"])


if __name__ == "__main__":
    main()
