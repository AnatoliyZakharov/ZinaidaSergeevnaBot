import unittest

from demo_core import Rejected
from neuroday_tasks_sync import BASE, complete_snapshot, write_statuses


class Feed:
    def __init__(self, queue):
        self.queue = iter(queue)
        self.calls = []

    async def request(self, endpoint, *, token, params):
        self.calls.append((endpoint, token, params))
        result = next(self.queue)
        if isinstance(result, Exception):
            raise result
        return result


class GoogleTasksSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_complete_pages_with_hidden_completed_and_deleted(self):
        feed = Feed([
            {"items": [{"id": "list/a"}], "nextPageToken": "more-lists"},
            {"items": [{"id": "list-b"}]},
            {"items": [{"id": "task-1"}], "nextPageToken": "more-tasks"},
            {"items": [{"id": "task-2", "deleted": True}]},
            {"items": [{"id": "task-3"}]},
        ])
        result = await complete_snapshot(feed, "synthetic-token")
        self.assertEqual([(item["_listId"], item["id"]) for item in result],
                         [("list/a", "task-1"), ("list/a", "task-2"), ("list-b", "task-3")])
        self.assertEqual(feed.calls[2][0], BASE + "/lists/list%2Fa/tasks")
        for _, _, params in feed.calls[2:]:
            self.assertEqual([params[key] for key in ("showCompleted", "showHidden", "showDeleted")],
                             ["true"] * 3)
        self.assertEqual(feed.calls[3][2]["pageToken"], "more-tasks")

    async def test_network_failure_and_replayed_cursor_yield_no_snapshot(self):
        for feed in (Feed([{"items": [{"id": "list"}]}, Rejected(502, "Synthetic outage")]),
                     Feed([{"kind": "tasks#taskLists", "nextPageToken": "same"},
                           {"kind": "tasks#taskLists", "nextPageToken": "same"}])):
            with self.assertRaises(Rejected):
                await complete_snapshot(feed, "fixture")

    async def test_write_guard_subject_and_revision(self):
        class Writer:
            def __init__(self):
                self.changes = []

            async def subject(self):
                return "verified"

            async def compare_and_set_status(self, change):
                self.changes.append(change)

        writer = Writer()
        changes = [{"status": "needsAction"}, {"status": "completed"}]
        for subject, approved, revision in (("verified", False, True), ("other", True, True),
                                             ("verified", True, False)):
            with self.assertRaises(Rejected):
                await write_statuses(writer, subject, changes, allowed=approved, is_current=lambda _: revision)
        self.assertFalse(writer.changes)
        self.assertEqual(await write_statuses(writer, "verified", changes, allowed=True,
                                              is_current=lambda _: True), 2)
        self.assertEqual(writer.changes, changes)

    async def test_untyped_empty_or_error_envelope_is_not_a_complete_snapshot(self):
        for terminal in ({}, {"error": {}}, {"kind": "tasks#taskLists"}, {"items": None}):
            feed = Feed([
                {"items": [{"id": "list"}]},
                {"items": [{"id": "deleted", "deleted": True}], "nextPageToken": "last"},
                terminal,
            ])
            with self.assertRaises(Rejected):
                await complete_snapshot(feed, "fixture")
        self.assertEqual(await complete_snapshot(Feed([{"kind": "tasks#taskLists"}]), "fixture"), [])
        self.assertEqual(await complete_snapshot(Feed([
            {"items": [{"id": "empty"}]}, {"kind": "tasks#tasks"},
        ]), "fixture"), [])

    async def test_stale_second_status_change_prevents_first_write(self):
        from unittest.mock import AsyncMock

        writer = AsyncMock()
        writer.subject.return_value = "verified"
        with self.assertRaises(Rejected):
            await write_statuses(writer, "verified", [1, 2], allowed=True, is_current=lambda item: item == 1)
        writer.compare_and_set_status.assert_not_awaited()
