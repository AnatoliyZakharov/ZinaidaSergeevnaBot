"""Publish a separately verified synthetic migration candidate without touching the starting DB."""
from pathlib import Path
from tempfile import TemporaryDirectory

from demo_core import Workspace
from staging.backup import copy_workspace


def publish_fixture_candidate(source: Workspace, destination, steps):
    """Run explicit offline migration steps on a private candidate, then atomically publish it.

    A failed step discards the candidate. A successful result never replaces an
    existing destination. No rollback operation changes the input SQLite.
    """
    source.require_fixture_writes()
    destination = Path(destination).absolute()
    with TemporaryDirectory(prefix=".neuroday-migration-", dir=destination.parent) as temp:
        candidate = Workspace(Path(temp) / "workspace.sqlite")
        copy_workspace(source.path, candidate.path, restore=True)
        candidate.require_fixture_writes()
        results = [step(candidate) for step in steps]
        copy_workspace(candidate.path, destination, restore=True)
    return results
