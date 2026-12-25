"""Compare a restored workspace with its original: check_restore.py original.sqlite restored.sqlite

The restored copy must be sound, hold every row of the original, and hold no sign-in state.
"""
from contextlib import closing
from pathlib import Path
import sqlite3
import sys

SIGN_IN_STATE = {"sessions", "links", "web_google_state", "demo_otp"}
# A restore also forgets the device: these columns are cleared, the rest of the row stays.
CLEARED = {"web_preferences": {"device": None, "device_until": 0}}


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


def connect(path):
    # Not mode=ro: SQLite 3.43 then skips the CHECK constraints in integrity_check and answers "ok".
    # Nothing here writes, and a missing file is still an error.
    return sqlite3.connect(Path(path).absolute().as_uri() + "?mode=rw", uri=True)


def problems(original, restored):
    found = []
    with closing(connect(original)) as first, closing(connect(restored)) as second:
        if second.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            found.append("integrity check failed")
        if second.execute("PRAGMA foreign_key_check").fetchall():
            found.append("foreign key check failed")
        # The application reads the kind of the database from these marks.
        for mark in ("application_id", "user_version"):
            if len({db.execute(f"PRAGMA {mark}").fetchone()[0] for db in (first, second)}) != 1:
                found.append(f"{mark} differs")
        schema = "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        if first.execute(schema).fetchall() != second.execute(schema).fetchall():
            return found + ["schema differs"]
        for (table,) in first.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall():
            if table in SIGN_IN_STATE:
                if second.execute(f"SELECT count(*) FROM {quoted(table)}").fetchone()[0]:
                    found.append(f"{table}: sign-in state is kept")
                continue
            columns = [row[1] for row in first.execute(f"PRAGMA table_info({quoted(table)})")
                       if row[1] not in CLEARED.get(table, ())]
            for column, value in CLEARED.get(table, {}).items():
                if second.execute(f"SELECT count(*) FROM {quoted(table)} WHERE {quoted(column)} IS NOT ?",
                                  (value,)).fetchone()[0]:
                    found.append(f"{table}: {column} is kept")
            query = f"SELECT {', '.join(map(quoted, columns))} FROM {quoted(table)}"
            if sorted(map(repr, first.execute(query))) != sorted(map(repr, second.execute(query))):
                found.append(f"{table}: rows differ")
        if not first.execute("SELECT count(*) FROM sessions").fetchone()[0]:
            found.append("the original has no session, nothing is proved")
        if not first.execute("SELECT count(*) FROM tasks").fetchone()[0]:
            found.append("the original has no tasks, nothing is proved")
    return found


if __name__ == "__main__":
    result = problems(*sys.argv[1:])
    if result:
        sys.exit("Restored copy: " + "; ".join(result))
