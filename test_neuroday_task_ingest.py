from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest

from demo_core import Rejected, Workspace
import demo_workflows
from my_tasks import ST_DONE
import neuroday_task_ingest as ingest


class TelegramIngestTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Workspace(Path(temp.name) / "workspace.sqlite")
        self.workspace.initialize(allow_fixtures=True)
        demo_workflows.prepare(self.workspace)
        ingest.prepare(self.workspace)
        self.update = {"bot_id": 73, "bound_actor": 4301, "private_chat": 4301,
                       "sender": 4301, "update_id": 1, "title": "Подготовить отчёт"}

    def receive(self, account=1, **overrides):
        return ingest.ingest_telegram_task(self.workspace, account, **{**self.update, **overrides})

    def row(self, account, item):
        return next((row for row in demo_workflows.snapshot(self.workspace, account)["tasks"]
                     if row["id"] == item), None)

    def test_same_task_in_web_and_replay_preserves_user_changes(self):
        result = self.receive(assigner="Поручитель", due="2027-03-01", assigned_at="2026-12-04T10:00:00+04:00")
        item = result["id"]
        self.assertTrue(result["created"])
        self.assertEqual(self.row(1, item)["source"], "Telegram")
        self.assertEqual(self.row(1, item)["due"], "2027-03-01")
        demo_workflows.task(self.workspace, 1, "edit", {
            "id": item, "version": 1, "title": "Уточнённый отчёт", "due": "",
        })
        demo_workflows.task(self.workspace, 1, "status", {"id": item, "version": 2, "status": ST_DONE})
        self.assertEqual(self.receive(title="Старая версия"), {"id": item, "created": False})
        row = self.row(1, item)
        self.assertEqual((row["title"], row["due"], row["status"]), ("Уточнённый отчёт", "", ST_DONE))
        metadata = ingest.get_telegram_source(self.workspace, 1, item)
        self.assertEqual((metadata["source_assigner"], metadata["assigned_at"], metadata["source_due"]),
                         ("Поручитель", "2026-12-04T06:00:00+00:00", "2027-03-01"))
        self.assertNotIn("4301", metadata["external_id"].split(":")[0])

    def test_stable_channel_origin_dedupes_separate_forwards(self):
        forwarded = self.receive(channel_origin=(-10004301, 32))
        replay = self.receive(channel_origin=(-10004301, 32), update_id=2)
        other = self.receive(channel_origin=(-10004301, 33), update_id=3)
        unknown = self.receive(update_id=4)
        self.assertEqual(replay, {"id": forwarded["id"], "created": False})
        self.assertNotEqual(other["id"], forwarded["id"])
        self.assertTrue(unknown["created"])
        self.assertIsNone(ingest.get_telegram_source(self.workspace, 1, unknown["id"])["assigned_at"])

    def test_delete_does_not_resurrect_on_replay_or_reuse_metadata(self):
        first = self.receive()["id"]
        demo_workflows.task(self.workspace, 1, "delete", {"id": first, "version": 1})
        self.assertEqual(self.receive(), {"id": None, "created": False})
        unrelated = demo_workflows.task(self.workspace, 1, "create", {"title": "Ручное поручение"})
        self.assertIsNone(ingest.get_telegram_source(self.workspace, 1, unrelated))

    def test_concurrent_idempotency_and_tenant_scope(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            writes = list(pool.map(lambda _: self.receive(), range(4)))
        self.assertEqual(sum(write["created"] for write in writes), 1)
        ids = {write["id"] for write in writes}
        self.assertEqual(len(ids), 1)
        item = ids.pop()
        self.assertIsNone(self.row(2, item))
        self.assertIsNone(ingest.get_telegram_source(self.workspace, 2, item))
        other = self.receive(2, private_chat=4302, sender=4302, bound_actor=4302)["id"]
        self.assertNotEqual(item, other)
        self.assertIsNone(ingest.get_telegram_source(self.workspace, 1, other))

    def test_invalid_input_does_not_change_fixture_data(self):
        before = demo_workflows.snapshot(self.workspace, 1)
        for override, expected in (
            ({"sender": 4302}, 403), ({"private_chat": -4301}, 403),
            ({"due": "2027-02-31"}, 400), ({"assigned_at": "2026-12-04T10:00:00"}, 400),
            ({"channel_origin": (4301, 1)}, 400), ({"update_id": True}, 400),
        ):
            with self.subTest(override=override), self.assertRaises(Rejected) as rejected:
                self.receive(**override)
            self.assertEqual(rejected.exception.status, expected)
        self.assertEqual(demo_workflows.snapshot(self.workspace, 1), before)
