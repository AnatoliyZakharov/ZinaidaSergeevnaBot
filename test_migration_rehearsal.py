from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from demo_core import Rejected, Workspace
from neuroday_contacts import create_contact, list_contacts, prepare
from staging.migration_rehearsal import publish_fixture_candidate


class MigrationRehearsalTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.source = Workspace(self.directory / "fixture.sqlite")
        self.source.initialize(allow_fixtures=True)
        prepare(self.source)

    def test_failure_does_not_publish_candidate_or_change_source(self):
        original = self.source.path.read_bytes()
        destination = self.directory / "candidate.sqlite"

        def add(copy):
            create_contact(copy, 1, {"first_name": "Imported", "email": "candidate@example.test"})

        def fail(copy):
            self.assertEqual(len(list_contacts(copy, 1)), 1)
            raise Rejected(409, "Synthetic second-step failure")

        with self.assertRaises(Rejected):
            publish_fixture_candidate(self.source, destination, [add, fail])
        self.assertFalse(destination.exists())
        self.assertEqual(self.source.path.read_bytes(), original)

        publish_fixture_candidate(self.source, destination, [add])
        result = Workspace(destination)
        self.assertEqual(list_contacts(result, 1)[0]["first_name"], "Imported")
        self.assertEqual(list_contacts(result, 2), [])
        self.assertEqual(self.source.path.read_bytes(), original)
        with self.assertRaises(FileExistsError):
            publish_fixture_candidate(self.source, destination, [])
