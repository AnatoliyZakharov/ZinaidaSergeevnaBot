"""Compare a restored workspace with its original: check_restore.py original.sqlite restored.sqlite

The restored copy must be sound, hold every row of the original, and hold no sign-in state.
"""
from contextlib import closing
import sqlite3
import sys

SIGN_IN_STATE = {"sessions", "links", "web_google_state"}
DEVICE_COLUMNS = {"web_preferences": {"device", "device_until"}}


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


def problems(original, restored):
    found = []
    with closing(sqlite3.connect(f"file:{original}?mode=ro", uri=True)) as first, \
            closing(sqlite3.connect(f"file:{restored}?mode=ro", uri=True)) as second:
        if second.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            found.append("integrity check failed")
        if second.execute("PRAGMA foreign_key_check").fetchall():
            found.append("foreign key check failed")
        schema = "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        if first.execute(schema).fetchall() != second.execute(schema).fetchall():
            return found + ["schema differs"]
        for (table,) in first.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall():
            if table in SIGN_IN_STATE:
                if second.execute(f"SELECT count(*) FROM {quoted(table)}").fetchone()[0]:
                    found.append(f"{table}: sign-in state is kept")
                continue
            columns = [row[1] for row in first.execute(f"PRAGMA table_info({quoted(table)})")
                       if row[1] not in DEVICE_COLUMNS.get(table, ())]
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
