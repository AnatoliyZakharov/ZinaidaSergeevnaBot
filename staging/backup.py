"""Create or restore a verified SQLite snapshot of the isolated demo workspace."""
import argparse
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

if not __package__:
    # Also support running the script directly from a checkout.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from demo_core import Workspace

SIGN_IN_TABLES = {"sessions", "links", "web_google_state", "demo_otp"}


def _check_database(connection):
    if [row[0] for row in connection.execute("PRAGMA integrity_check")] != ["ok"]:
        raise ValueError("SQLite integrity check failed.")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("SQLite foreign key check failed.")


def copy_workspace(source, destination):
    """Publish a checked, private copy without sign-in state and without replacing any destination entry."""
    destination = Path(destination).absolute()
    with Workspace(source).connect() as original:
        original.execute("PRAGMA query_only = ON")
        if os.path.lexists(destination):
            raise FileExistsError("Destination already exists.")
        with tempfile.TemporaryDirectory(prefix=".workspace-copy-", dir=destination.parent) as temp:
            pending = Path(temp) / "workspace.sqlite"
            with pending.open("xb") as file:
                os.fchmod(file.fileno(), 0o600)
            with closing(sqlite3.connect(pending)) as snapshot:
                original.backup(snapshot)
                if snapshot.execute("PRAGMA journal_mode = DELETE").fetchone()[0] != "delete":
                    raise ValueError("Snapshot requires a standalone SQLite file.")

            with Workspace(pending).connect(write=True) as snapshot:
                _check_database(snapshot)
                snapshot.execute("PRAGMA secure_delete = ON")
                tables = {row[0] for row in snapshot.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                for table in SIGN_IN_TABLES & tables:
                    snapshot.execute(f"DELETE FROM {table}")
                if "web_preferences" in tables:
                    snapshot.execute("UPDATE web_preferences SET device=NULL, device_until=0")
            with closing(sqlite3.connect(pending, isolation_level=None)) as snapshot:
                # Free pages may still hold what the workspace deleted long ago.
                snapshot.execute("PRAGMA temp_store = MEMORY")
                snapshot.execute("VACUUM")
                _check_database(snapshot)

            # The private temporary file and destination are on the same filesystem.
            # Publishing by hard link is atomic and refuses even a dangling symlink.
            os.link(pending, destination)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("backup", "restore"))
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args(argv)
    try:
        copy_workspace(args.source, args.destination)
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"Workspace copy refused ({type(error).__name__}).\n")
    print("Verified workspace copy created.")


if __name__ == "__main__":
    main()
