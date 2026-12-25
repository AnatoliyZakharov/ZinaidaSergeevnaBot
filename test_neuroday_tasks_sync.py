import asyncio
import tempfile
import unittest
from unittest.mock import AsyncMock
from pathlib import Path
from uuid import uuid4

import demo_workflows
import neuroday_google_tasks

from demo_core import Rejected, Workspace
from neuroday_web_guard import GuardedWorkspace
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
        self.workspace.initialize(allow_fixtures=True)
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

    def rename(self):
        return {"action": "patch", "requestId": str(uuid4()), "id": self.local_id, "version": 1,
                "title": "Новое название"}

    async def test_access_closed_before_sending_does_not_block_later_writes(self):
        guarded = GuardedWorkspace(self.workspace)
        request, opened = self.writer.request, self.workspace

        def signed_in():
            with opened.connect(write=True) as db:
                token = opened.issue_session(db, 1)
            guarded.authorize_session(token, 1, None, writable=True)

        async def closing(endpoint, *, token):
            opened.close_access(1)
            return await request(endpoint, token=token)

        with guarded.request_scope():
            signed_in()
            self.writer.request = closing
            self.workspace = guarded
            with self.assertRaises(Rejected) as error:
                await self.action(self.rename())
            self.assertEqual((error.exception.status, self.writer.writes), (401, []))
            opened.open_access(1)
            self.writer.request = request
            signed_in()
            await self.action(self.rename())
        self.assertEqual(len(self.writer.writes), 1)

    async def test_request_cancelled_before_sending_does_not_block_later_writes(self):
        request = self.writer.request
        self.writer.request = AsyncMock(side_effect=asyncio.CancelledError)
        with self.assertRaises(asyncio.CancelledError):
            await self.action(self.rename())
        self.assertEqual(self.writer.writes, [])
        self.writer.request = request
        await self.action(self.rename())
        self.assertEqual(len(self.writer.writes), 1)

    async def test_request_cancelled_while_sending_stays_blocked(self):
        self.writer.failure = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.action(self.rename())
        self.writer.failure = None
        with self.assertRaisesRegex(Rejected, "Повторная отправка заблокирована"):
            await self.action(self.rename())
        self.assertEqual(len(self.writer.writes), 1)


class FixtureOrganizationTransport:
    fixture_operations = True

    def __init__(self):
        self.items = {}
        self.writes = []
        self.failure = None

    async def request(self, endpoint, *, token):
        if endpoint not in self.items:
            raise Rejected(404, "fixture missing")
        return self.items[endpoint].copy()

    async def mutate(self, method, endpoint, *, token, data, etag, params):
        self.writes.append((method, endpoint, data, etag, params))
        if self.failure:
            raise self.failure
        if endpoint.endswith("/move"):
            old = endpoint.removesuffix("/move")
            task = self.items[old]
            if task["etag"] != etag:
                raise Rejected(412, "fixture conflict")
            target = old
            if params.get("destinationTasklist"):
                target = BASE + "/lists/" + params["destinationTasklist"] + "/tasks/" + task["id"]
            self.items.pop(old)
            task = {**task, "etag": '"moved"', "updated": "2026-12-12T10:00:00Z"}
            if "parent" in params:
                task["parent"] = params["parent"]
            else:
                task.pop("parent", None)
            self.items[target] = task
            return task.copy()
        if method == "PATCH":
            item = self.items[endpoint]
            if item["etag"] != etag:
                raise Rejected(412, "fixture conflict")
            item = self.items[endpoint] = {**item, **data, "etag": '"renamed"'}
            return item.copy()
        item = {"id": "new-list", "etag": '"new-list-version"', **data}
        self.items[endpoint + "/new-list"] = item
        return item.copy()


class GoogleTasksFixtureOrganizationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Workspace(Path(directory.name) / "fixture.sqlite")
        self.workspace.initialize(allow_fixtures=True)
        demo_workflows.prepare(self.workspace)
        neuroday_google_tasks.prepare(self.workspace)
        self.transport = FixtureOrganizationTransport()
        initial_lists = [{"id": "one", "title": "Первый", "etag": '"list-one"'},
                         {"id": "two", "title": "Второй", "etag": '"list-two"'}]
        self.task = {"_listId": "one", "id": "moving", "etag": '"old-task"', "title": "Задача",
                     "updated": "2026-12-12T08:00:00Z", "status": "needsAction"}
        self.parent = {**self.task, "_listId": "two", "id": "parent", "title": "Родитель"}
        self.transport.items = {
            BASE + "/users/@me/lists/" + row["id"]: row
            for row in initial_lists
        }
        self.transport.items[BASE + "/lists/one/tasks/moving"] = self.task
        self.transport.items[BASE + "/lists/two/tasks/parent"] = self.parent
        neuroday_google_tasks.project(self.workspace, 1, "verified", [self.task, self.parent],
                                      complete=True, lists=initial_lists)
        data = self.view()
        self.task_id, self.parent_id = (
            next(local for local, value in data["tasks"].items() if value["list_id"] == lid)
            for lid in ("one", "two")
        )

    def view(self):
        return neuroday_google_tasks.view(self.workspace, 1, verified_subject="verified")

    async def action(self, action, **bits):
        from neuroday_tasks_sync import mutate_fixture
        return await mutate_fixture(
            self.workspace, 1, "verified",
            {"action": action, "requestId": str(uuid4()), **bits},
            transport=self.transport, guard=lambda db: None,
        )

    async def test_list_create_and_rename_keep_version_and_replay(self):
        created = await self.action("create_list", title="Тестовый список")
        self.assertEqual(created, {"id": "new-list", "replay": False})
        old = next(row for row in self.view()["lists"] if row["id"] == "new-list")
        request_id = str(uuid4())
        renamed = await self.action("rename_list", requestId=request_id, listId="new-list",
                                    revision=old["revision"], title="Уточнённый список")
        self.assertEqual(renamed, {"id": "new-list", "replay": False})
        self.assertEqual(await self.action("rename_list", requestId=request_id, listId="new-list",
                                           revision=old["revision"], title="Уточнённый список"),
                         {"id": "new-list", "replay": True})
        self.assertEqual(self.transport.writes[-1][3], '"new-list-version"')
        with self.assertRaises(Rejected):
            await self.action("rename_list", listId="new-list", revision=old["revision"], title="Устарело")
        self.assertEqual(len(self.transport.writes), 2)
        self.assertIn({"id": "new-list", "title": "Уточнённый список", "revision": '"renamed"'},
                      self.view()["lists"])

    async def test_operations_cancelled_before_sending_do_not_block_later_ones(self):
        request = self.transport.request
        for action, bits in (("rename_list", {"listId": "one", "revision": '"list-one"', "title": "Новое имя"}),
                             ("move", {"id": self.task_id, "version": 1, "listId": "two", "parentId": None})):
            with self.subTest(action):
                self.transport.writes.clear()
                self.transport.request = AsyncMock(side_effect=asyncio.CancelledError)
                with self.assertRaises(asyncio.CancelledError):
                    await self.action(action, **bits)
                self.assertEqual(self.transport.writes, [])
                self.transport.request = request
                await self.action(action, **bits)
                self.assertEqual(len(self.transport.writes), 1)

    def test_only_the_own_unfinished_claim_is_released(self):
        """No session is checked there: the conditions of the DELETE alone protect every other claim."""
        own = {"space": 1, "request_id": "own", "intent": "intent", "binding": "binding"}
        for table, result, finished, release in (
                ("web_google_task_receipts", "task", self.task_id, neuroday_google_tasks.abandon_mutation),
                ("web_google_task_fixture_list_receipts", "result_id", "list", neuroday_google_tasks.abandon_fixture_list)):
            def left():
                with self.workspace.connect() as db:
                    return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

            def abandon(claim):
                release(self.workspace, {"request_id": claim["request_id"]}, claim)

            with self.workspace.connect(write=True) as db:
                db.execute(f"INSERT INTO {table}(space,request_id,intent,binding,target) VALUES (1,'own','intent','binding','x')")
            for field, other in (("space", 2), ("request_id", "x"), ("intent", "x"), ("binding", "x")):
                with self.subTest(table, field=field):
                    abandon({**own, field: other})
                    self.assertEqual(left(), 1)
            for value, expected in ((finished, 1), (None, 0)):
                with self.subTest(table, result=value):
                    with self.workspace.connect(write=True) as db:
                        db.execute(f"UPDATE {table} SET {result}=?", (value,))
                    abandon(own)
                    self.assertEqual(left(), expected)

    async def test_access_closed_before_a_rename_does_not_block_later_ones(self):
        opened, request = self.workspace, self.transport.request
        self.workspace = guarded = GuardedWorkspace(opened)
        rename = {"listId": "one", "revision": '"list-one"', "title": "Новое имя"}

        def signed_in():
            with opened.connect(write=True) as db:
                token = opened.issue_session(db, 1)
            guarded.authorize_session(token, 1, None, writable=True)

        async def closing(endpoint, *, token):
            opened.close_access(1)
            return await request(endpoint, token=token)

        with guarded.request_scope():
            signed_in()
            self.transport.request = closing
            with self.assertRaises(Rejected) as error:
                await self.action("rename_list", **rename)
            self.assertEqual((error.exception.status, self.transport.writes), (401, []))
            opened.open_access(1)
            self.transport.request = request
            signed_in()
            await self.action("rename_list", **rename)
        self.assertEqual(len(self.transport.writes), 1)

    async def test_cross_list_move_uses_one_post_keeps_local_id_and_supports_replay(self):
        request_id = str(uuid4())
        controls = {"requestId": request_id, "id": self.task_id, "version": 1,
                    "listId": "two", "parentId": self.parent_id}
        self.assertEqual(await self.action("move", **controls), {"id": self.task_id, "replay": False})
        self.assertEqual(await self.action("move", **controls), {"id": self.task_id, "replay": True})
        row = self.view()["tasks"][self.task_id]
        self.assertEqual((row["list_id"], row["parent_id"]), ("two", self.parent_id))
        self.assertEqual(len(self.view()["tasks"]), 2)
        self.assertEqual(self.transport.writes, [
            ("POST", BASE + "/lists/one/tasks/moving/move", None, '"old-task"',
             {"destinationTasklist": "two", "parent": "parent"}),
        ])

    async def test_ambiguous_move_and_list_create_lock_survive_restart(self):
        self.transport.failure = Rejected(503, "fixture uncertainty")
        controls = {"id": self.task_id, "version": 1, "listId": "two", "parentId": None}
        with self.assertRaises(Rejected):
            await self.action("move", **controls)
        with self.assertRaises(Rejected):
            await self.action("create_list", title="Телеметрия")
        self.assertEqual(len(self.transport.writes), 2)
        self.workspace = Workspace(self.workspace.path)
        self.transport.failure = None
        with self.assertRaisesRegex(Rejected, "Повторная отправка заблокирована"):
            await self.action("move", **{**controls, "parentId": self.parent_id})
        with self.assertRaisesRegex(Rejected, "Повторная отправка заблокирована"):
            await self.action("create_list", title="Другое название")
        self.assertEqual(len(self.transport.writes), 2)
        self.assertEqual(self.view()["tasks"][self.task_id]["list_id"], "one")

    async def test_unscoped_list_stale_and_cycle_fail_before_dispatch(self):
        without_fixtures = Workspace(self.workspace.path.with_name("private.sqlite"))
        without_fixtures.initialize()
        from neuroday_tasks_sync import mutate_fixture
        with self.assertRaises(Rejected):
            await mutate_fixture(without_fixtures, 1, "verified",
                                 {"action": "create_list", "requestId": str(uuid4()), "title": "Чужой"},
                                 transport=self.transport, guard=lambda db: None)
        with self.assertRaises(Rejected):
            await self.action("move", id=self.task_id, version=1, listId="foreign", parentId=None)
        with self.assertRaises(Rejected):
            await self.action("move", id=self.task_id, version=2, listId="two", parentId=None)
        with self.assertRaises(Rejected):
            await self.action("move", id=self.task_id, version=1, listId="one", parentId=self.task_id)
        child = {**self.task, "id": "child", "parent": "moving", "title": "Подзадача"}
        neuroday_google_tasks.project(self.workspace, 1, "verified", [child])
        nested = next(key for key, row in self.view()["tasks"].items() if row["parent_id"] == self.task_id)
        with self.assertRaisesRegex(Rejected, "внутри перемещаемой ветки"):
            await self.action("move", id=self.task_id, version=1, listId="one", parentId=nested)
        with self.assertRaisesRegex(Rejected, "с подзадачами между списками"):
            await self.action("move", id=self.task_id, version=1, listId="two", parentId=None)
        self.assertEqual(self.transport.writes, [])

    async def test_confirmed_fixture_delete_projects_tombstone_and_never_resends(self):
        from neuroday_tasks_sync import SyntheticTasksTransport

        class Recorder(SyntheticTasksTransport):
            def __init__(self, **seed):
                super().__init__(**seed)
                self.methods = []

            async def mutate(self, method, endpoint, **options):
                self.methods.append((method, options.get("etag")))
                return await super().mutate(method, endpoint, **options)

        self.transport = Recorder(lists=[{"id": "one", "title": "Первый", "etag": '"list-one"'}],
                                   tasks=[self.task])
        with self.assertRaises(Rejected):
            await self.action("delete", id=self.task_id, version=1, confirmed=False)
        request_id = str(uuid4())
        params = {"requestId": request_id, "id": self.task_id, "version": 1, "confirmed": True}
        result = await self.action("delete", **params)
        self.assertEqual(result, {"id": self.task_id, "replay": False})
        self.assertEqual(await self.action("delete", **params), {"id": self.task_id, "replay": True})
        row = next(item for item in demo_workflows.snapshot(self.workspace, 1)["tasks"]
                   if item["id"] == self.task_id)
        self.assertEqual((row["status"], row["title"]), ("Отменено", "Задача"))
        self.assertEqual(self.transport.methods, [("DELETE", '"old-task"')])

    async def test_uncertain_delete_blocks_move_patch_and_second_delete(self):
        from neuroday_tasks_sync import SyntheticTasksTransport

        class LostResponse(SyntheticTasksTransport):
            async def mutate(self, method, endpoint, **options):
                await super().mutate(method, endpoint, **options)
                raise Rejected(503, "fixture response lost")

        self.transport = LostResponse(lists=[{"id": "one", "title": "Первый", "etag": '"list-one"'}],
                                      tasks=[self.task])
        params = {"id": self.task_id, "version": 1, "confirmed": True}
        with self.assertRaises(Rejected):
            await self.action("delete", **params)
        self.workspace = Workspace(self.workspace.path)
        with self.assertRaisesRegex(Rejected, "Повторная отправка заблокирована"):
            await self.action("delete", **params)
        with self.assertRaisesRegex(Rejected, "Повторная отправка заблокирована"):
            await self.action("move", id=self.task_id, version=1, listId="two", parentId=None)
        with self.assertRaisesRegex(Rejected, "Повторная отправка заблокирована"):
            await mutate(self.workspace, 1, "verified", {
                "action": "patch", "requestId": str(uuid4()), "id": self.task_id, "version": 1, "title": "Изменение",
            }, transport=self.transport, token=None, allowed=True, guard=lambda db: None,
                conditional_supported=True)
        remote = await self.transport.request(BASE + "/lists/one/tasks/moving")
        self.assertTrue(remote["deleted"])
        local = next(item for item in demo_workflows.snapshot(self.workspace, 1)["tasks"]
                     if item["id"] == self.task_id)
        self.assertEqual(local["status"], "В работе")

    async def test_reusable_fixture_transport_feeds_snapshot_pageless(self):
        from neuroday_tasks_sync import SyntheticTasksTransport

        transport = SyntheticTasksTransport(lists=[{"id": "one", "title": "Первый"}], tasks=[self.task])
        tasks, lists = await complete_snapshot(transport, None, with_lists=True)
        self.assertEqual([(row["_listId"], row["id"]) for row in tasks], [("one", "moving")])
        self.assertEqual([row["id"] for row in lists], ["one"])
