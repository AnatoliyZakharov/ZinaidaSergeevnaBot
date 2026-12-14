import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

import demo_workflows
import neuroday_google_tasks

from demo_core import Rejected, Workspace
from neuroday_tasks_sync import BASE, complete_snapshot, mutate, write_statuses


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


class FixtureWriter:
    def __init__(self):
        self.writes = []
        self.failure = None
        self.current = {"id": "existing", "etag": '"old"', "title": "Original",
                        "updated": "2026-12-12T08:00:00Z", "status": "needsAction"}

    async def request(self, endpoint, *, token):
        return self.current.copy()

    async def mutate(self, method, endpoint, *, token, data, etag, params):
        self.writes.append((method, endpoint, data, etag, params))
        if self.failure:
            raise self.failure
        result = {**self.current, **data, "etag": '"new"', "updated": "2026-12-12T09:00:00Z"}
        if method == "POST":
            result["id"] = "created"
        if params:
            result["parent"] = params["parent"]
        return result


class GoogleTasksMutationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Workspace(Path(directory.name) / "workspace.sqlite")
        self.workspace.initialize()
        demo_workflows.prepare(self.workspace)
        neuroday_google_tasks.prepare(self.workspace)
        self.writer = FixtureWriter()
        neuroday_google_tasks.project(self.workspace, 1, "verified", [
            {**self.writer.current, "_listId": "my-list"},
        ], complete=True, lists=[{"id": "my-list", "title": "Рабочие задачи"},
                                 {"id": "empty", "title": "Пустой список"}])
        self.local_id = next(iter(neuroday_google_tasks.view(
            self.workspace, 1, verified_subject="verified")["tasks"]))

    async def action(self, data, **overrides):
        return await mutate(self.workspace, 1, "verified", data, **{
            "transport": self.writer, "token": "synthetic-token", "allowed": True,
            "guard": lambda db: None, "conditional_supported": True, **overrides,
        })

    async def test_complete_metadata_and_owned_read_scope(self):
        raw = {**self.writer.current, "_listId": "my-list", "id": "child", "parent": "existing",
               "notes": "Описание\nИз Google", "completed": "2026-12-12T16:00:00+05:00",
               "status": "completed", "due": "2026-12-12T23:59:59-11:00"}
        neuroday_google_tasks.project(self.workspace, 1, "verified", [raw])
        data = neuroday_google_tasks.view(self.workspace, 1, verified_subject="verified")
        self.assertEqual(len(data["lists"]), 2)
        child = next(row for row in data["tasks"].values() if row["parent_id"] is not None)
        self.assertEqual((child["parent_id"], child["notes"], child["completed"]),
                         (self.local_id, raw["notes"], "2026-12-12T11:00:00+00:00"))
        self.assertIn("2026-12-12", [row["due"] for row in demo_workflows.snapshot(self.workspace, 1)["tasks"]])
        wrong = neuroday_google_tasks.view(self.workspace, 1, verified_subject="wrong")
        self.assertEqual((wrong["lists"], wrong["tasks"]), ([], {}))
        self.assertEqual(len(wrong["projected_ids"]), 2)
        self.assertEqual(neuroday_google_tasks.view(self.workspace, 2)["projected_ids"], [])

    async def test_create_parent_and_successful_replay(self):
        request = {"action": "create", "requestId": str(uuid4()), "listId": "my-list",
                   "title": "Новая подзадача", "notes": "Описание", "due": "2026-12-19",
                   "parentId": self.local_id}
        result = await self.action(request)
        self.assertEqual(await self.action(request), {**result, "replay": True})
        method, endpoint, body, etag, params = self.writer.writes[0]
        self.assertEqual((method, endpoint, etag, params),
                         ("POST", BASE + "/lists/my-list/tasks", None, {"parent": "existing"}))
        self.assertEqual(body["due"], "2026-12-19T00:00:00Z")
        self.assertEqual(len(self.writer.writes), 1)
        self.assertTrue(any(row["id"] == result["id"] and row["title"] == request["title"]
                            for row in demo_workflows.snapshot(self.workspace, 1)["tasks"]))

    async def test_uncertain_create_blocks_equivalent_intent_across_request_ids_and_restart(self):
        self.writer.failure = Rejected(502, "Unconfirmed")
        request = {"action": "create", "requestId": str(uuid4()), "listId": "my-list", "title": "Сохранить", "due": "2026-12-19"}
        with self.assertRaises(Rejected):
            await self.action(request)
        self.workspace = Workspace(self.workspace.path)
        self.writer.failure = None
        with self.assertRaisesRegex(Rejected, "Повторная отправка заблокирована"):
            await self.action({**request, "requestId": str(uuid4()), "notes": ""})
        self.assertEqual(len(self.writer.writes), 1)

    async def test_write_list_allowlist_and_unchanged_patch(self):
        request = {"action": "create", "requestId": str(uuid4()), "listId": "my-list", "title": "Новая"}
        with self.assertRaisesRegex(Rejected, "не разрешена"):
            await self.action(request, allowed_lists={"empty"})
        edit = {"action": "patch", "requestId": str(uuid4()), "id": self.local_id,
                "version": 1, "title": "Original", "due": ""}
        with self.assertRaisesRegex(Rejected, "не разрешена"):
            await self.action(edit, allowed_lists={"empty"})
        self.assertEqual(await self.action(edit, allowed_lists={"my-list"}),
                         {"id": self.local_id, "replay": False})
        self.assertEqual(self.writer.writes, [])

    async def test_patch_requires_gate_and_current_etag_and_preserves_local_attribution(self):
        request = {"action": "patch", "requestId": str(uuid4()), "id": self.local_id,
                   "version": 1, "status": "Выполнено", "notes": "Явное изменение"}
        with self.assertRaises(Rejected):
            await self.action(request, conditional_supported=False)
        self.writer.current["etag"] = '"different"'
        with self.assertRaisesRegex(Rejected, "уже изменилась"):
            await self.action(request)
        self.assertEqual(self.writer.writes, [])
        self.writer.current["etag"] = '"old"'
        result = await self.action(request)
        self.assertEqual(result["id"], self.local_id)
        self.assertEqual(self.writer.writes[0][3], '"old"')
        current = next(row for row in demo_workflows.snapshot(self.workspace, 1)["tasks"]
                       if row["id"] == self.local_id)
        self.assertEqual(current["status"], "Выполнено")
        self.assertEqual(current["assigner"], "")

    async def test_metadata_only_refresh_invalidates_old_local_optimistic_version(self):
        neuroday_google_tasks.project(self.workspace, 1, "verified", [
            {**self.writer.current, "_listId": "my-list", "notes": "Новая удалённая правка",
             "etag": '"notes-change"', "updated": "2026-12-12T08:01:00Z"},
        ])
        row = next(item for item in demo_workflows.snapshot(self.workspace, 1)["tasks"]
                   if item["id"] == self.local_id)
        self.assertEqual(row["version"], 2)
        with self.assertRaises(Rejected):
            await self.action({"action": "patch", "requestId": str(uuid4()), "id": self.local_id,
                               "version": 1, "notes": "Старый экран"})
        self.assertEqual(self.writer.writes, [])

    async def test_legacy_projection_is_recognized_even_without_metadata_table(self):
        with self.workspace.connect(write=True) as db:
            db.execute("DROP TABLE web_google_task_metadata")
        view = neuroday_google_tasks.view(self.workspace, 1, verified_subject=None)
        self.assertEqual(view, {"lists": [], "tasks": {}, "projected_ids": [self.local_id]})

    async def test_bound_writes_disabled_or_guard_failure_have_no_external_effects(self):
        request = {"action": "create", "requestId": str(uuid4()), "listId": "my-list", "title": "Новая"}
        with self.assertRaises(Rejected):
            await self.action(request, allowed=False)
        def revoked(db):
            raise Rejected(403, "revoked")
        with self.assertRaisesRegex(Rejected, "revoked"):
            await self.action(request, guard=revoked)
        self.assertEqual(self.writer.writes, [])
