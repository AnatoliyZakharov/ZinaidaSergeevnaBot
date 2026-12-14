"""Bounded Google Tasks reads and separately negotiated status write-back."""
import asyncio
import json
import re
from datetime import date
from urllib.parse import quote, urlsplit
from uuid import UUID

from aiohttp import ClientError, ClientSession, ClientTimeout

from demo_core import Rejected
from my_tasks import GT_DONE, GT_OPEN, ST_DONE, ST_IN_WORK
from neuroday_google_tasks import (
    abandon_mutation, claim_mutation, identifier, normalize, project, provider_metadata, recheck_mutation,
)

BASE = "https://tasks.googleapis.com/tasks/v1"
PAGE_LIMIT = 500
ITEM_LIMIT = 20000


async def pages(transport, token, endpoint, parameters, budget, *, kind):
    results, seen = [], set()
    cursor = None
    while budget[0]:
        budget[0] -= 1
        query = dict(parameters)
        if cursor is not None:
            query["pageToken"] = cursor
        payload = await transport.request(endpoint, token=token, params=query)
        if (not isinstance(payload, dict) or "error" in payload
                or ("kind" in payload and payload["kind"] != kind)
                or ("items" not in payload and payload.get("kind") != kind)
                or not isinstance(payload.get("items", []), list)):
            raise Rejected(502, "Google Tasks вернул некорректную страницу.")
        batch = payload.get("items", [])
        if any(not isinstance(item, dict) for item in batch) or len(results) + len(batch) > ITEM_LIMIT:
            raise Rejected(502, "Ответ Google Tasks превышает предел синхронизации.")
        results.extend(batch)
        cursor = payload.get("nextPageToken")
        if cursor is None:
            return results
        if not isinstance(cursor, str) or not 1 <= len(cursor) <= 2048 or cursor in seen:
            raise Rejected(502, "Google Tasks вернул недействительный курсор.")
        seen.add(cursor)
    raise Rejected(502, "Google Tasks не завершил выдачу страниц.")


async def complete_snapshot(transport, token, *, with_lists=False):
    budget = [PAGE_LIMIT]
    try:
        async with asyncio.timeout(90):
            lists = await pages(transport, token, BASE + "/users/@me/lists",
                                {"maxResults": 100}, budget, kind="tasks#taskLists")
            result, seen = [], set()
            for item in lists:
                list_id = item.get("id")
                if not isinstance(list_id, str) or not 1 <= len(list_id) <= 255 or list_id in seen or list_id in {".", ".."}:
                    raise Rejected(502, "Google Tasks вернул недопустимый список.")
                seen.add(list_id)
                tasks = await pages(transport, token, BASE + "/lists/" + quote(list_id, safe="") + "/tasks",
                                    {"maxResults": 100, "showCompleted": "true", "showHidden": "true",
                                     "showDeleted": "true"}, budget, kind="tasks#tasks")
                if len(result) + len(tasks) > ITEM_LIMIT:
                    raise Rejected(502, "Ответ Google Tasks превышает предел синхронизации.")
                result.extend({**task, "_listId": list_id} for task in tasks)
            return (result, lists) if with_lists else result
    except TimeoutError:
        raise Rejected(502, "Google Tasks не завершил выдачу вовремя.") from None


async def write_statuses(writer, subject, changes, *, allowed, is_current, limit=20):
    """Apply conditional status changes via a separately authorized transport.

    The staging Google transport provides no writer. A writer must verify its
    subject and perform conditional writes using the current provider revision.
    """
    if not allowed or writer is None:
        raise Rejected(403, "Обратная синхронизация Google Tasks выключена.")
    if len(changes) > limit:
        raise Rejected(409, "Слишком много изменений статуса для одного запуска.")
    if await writer.subject() != subject:
        raise Rejected(409, "Google-аккаунт изменился.")
    if any(not is_current(change) for change in changes):
        raise Rejected(409, "Локальная задача уже изменилась.")
    for change in changes:
        if not is_current(change):
            raise Rejected(409, "Локальная задача уже изменилась.")
        await writer.compare_and_set_status(change)
    return len(changes)


class TasksMutationTransport:
    """Fixed-endpoint Google Tasks get/insert/patch, without redirect or retries."""

    async def request(self, endpoint, *, token):
        return await self._send("GET", endpoint, token=token)

    async def mutate(self, method, endpoint, *, token, data, etag, params):
        if method not in {"POST", "PATCH"}:
            raise Rejected(403, "Этот способ записи Google Tasks выключен.")
        return await self._send(method, endpoint, token=token, data=data, etag=etag, params=params)

    async def _send(self, method, endpoint, *, token, data=None, etag=None, params=None):
        value = urlsplit(endpoint)
        suffix = "" if method == "POST" else r"/[A-Za-z0-9._~%-]+"
        pattern = r"/tasks/v1/lists/[A-Za-z0-9._~%-]+/tasks" + suffix
        if (value.scheme != "https" or value.netloc != "tasks.googleapis.com" or value.query or value.fragment
                or not re.fullmatch(pattern, value.path) or any(part in {".", ".."} for part in value.path.split("/"))
                or not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]{1,8192}={0,2}", token)):
            raise Rejected(400, "Недопустимый запрос Google Tasks.")
        headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
        if method == "PATCH":
            if not isinstance(etag, str) or not re.fullmatch(r'"[!#-~]{1,253}"', etag):
                raise Rejected(409, "Не подтверждена версия задачи Google Tasks.")
            headers["If-Match"] = etag
        try:
            async with ClientSession(timeout=ClientTimeout(total=15), trust_env=False) as client:
                async with client.request(method, endpoint, headers=headers, json=data, params=params,
                                          allow_redirects=False) as response:
                    if response.status == 412:
                        raise Rejected(412, "Задача Google Tasks уже изменилась.")
                    if response.status != 200:
                        raise Rejected(502, "Google Tasks не подтвердил операцию.")
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        data.extend(chunk)
                        if len(data) > 1024 * 1024:
                            raise Rejected(502, "Ответ Google Tasks превышает предел.")
                    return json.loads(data)
        except (ClientError, TimeoutError, ValueError, RecursionError):
            raise Rejected(502, "Google Tasks не подтвердил операцию.") from None


def _operation(payload):
    if not isinstance(payload, dict):
        raise Rejected(400, "Недопустимая операция Google Tasks.")
    action = payload.get("action")
    if action not in ("create", "patch"):
        raise Rejected(400, "Этот способ записи Google Tasks выключен.")
    request_id = payload.get("requestId")
    try:
        if str(UUID(request_id)) != request_id:
            raise ValueError
    except (ValueError, AttributeError, TypeError):
        raise Rejected(400, "Недопустимый идентификатор операции Google Tasks.") from None
    fields = {}
    operation = {"action": action, "request_id": request_id, "fields": fields}
    allowed = {"title", "notes", "status", "due"}
    if action == "create":
        allowed |= {"listId", "parentId"}
        list_id = payload.get("listId")
        parent_id = payload.get("parentId")
        if (not isinstance(list_id, str) or list_id in {".", ".."}
                or parent_id is not None and (type(parent_id) is not int or not 1 <= parent_id < 2**63)
                or "title" not in payload):
            raise Rejected(400, "Выберите список и укажите название задачи.")
        operation.update(list_id=identifier(list_id), parent_id=parent_id)
    else:
        allowed |= {"id", "version"}
        local_id, version = payload.get("id"), payload.get("version")
        if any(type(value) is not int or not 1 <= value < 2**63 for value in (local_id, version)):
            raise Rejected(400, "Укажите допустимую задачу и её версию.")
        operation.update(local_id=local_id, version=version)
    if not payload.keys() <= allowed | {"action", "requestId"}:
        raise Rejected(400, "Недопустимые поля Google Tasks.")
    if "title" in payload:
        title = payload["title"]
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 1024 or not title.strip().isprintable():
            raise Rejected(400, "Введите название до 1024 символов.")
        fields["title"] = title.strip()
    if "notes" in payload:
        notes = payload["notes"]
        if not isinstance(notes, str) or len(notes) > 8192 or "\x00" in notes:
            raise Rejected(400, "Описание должно содержать не более 8192 символов.")
        fields["notes"] = notes
    if "due" in payload:
        due = payload["due"]
        try:
            if due != "" and date.fromisoformat(due).isoformat() != due:
                raise ValueError
        except (TypeError, ValueError):
            raise Rejected(400, "Укажите дату срока Google Tasks.") from None
        fields["due"] = due
    if "status" in payload:
        status = payload["status"]
        if status in (GT_OPEN, ST_IN_WORK):
            fields["status"] = GT_OPEN
        elif status in (GT_DONE, ST_DONE):
            fields["status"] = GT_DONE
        else:
            raise Rejected(400, "Недопустимый статус Google Tasks.")
    if not fields:
        raise Rejected(400, "Укажите изменения задачи.")
    if action == "create":
        fields.update(notes=fields.get("notes", ""), due=fields.get("due", ""),
                      status=fields.get("status", GT_OPEN))
    return operation


def _projected_fields(values, notes):
    return {"title": values[6], "notes": notes, "due": values[7],
            "status": GT_DONE if values[8] == ST_DONE else GT_OPEN}


def _confirmed(raw, target, operation):
    if not isinstance(raw, dict):
        raise Rejected(502, "Google Tasks не подтвердил операцию.")
    item = {**raw, "_listId": target["list_id"]}
    values = normalize(item)
    etag, notes, _, assigned = provider_metadata(item)
    if (values[6] is None or assigned or not etag or
            operation["action"] == "patch" and (values[1] != target["provider_id"] or etag == target["provider_etag"])):
        raise Rejected(502, "Google Tasks не подтвердил версию задачи.")
    confirmed = _projected_fields(values, notes)
    if any(confirmed[key] != value for key, value in operation["fields"].items()):
        raise Rejected(502, "Google Tasks не подтвердил запрошенные поля.")
    if operation["action"] == "create" and target["parent"] != values[2]:
        raise Rejected(502, "Google Tasks не подтвердил родительскую задачу.")
    return item


async def mutate(workspace, account, verified_subject, operation, *, transport, token, allowed=False,
                 guard=None, conditional_supported=False, allowed_lists=None):
    """Send only an explicitly authorized mutation and never replay an uncertain write."""
    if allowed is not True or not callable(guard):
        raise Rejected(403, "Запись Google Tasks выключена.")
    operation = _operation(operation)
    patch = operation["action"] == "patch"
    if patch and conditional_supported is not True:
        raise Rejected(409, "Условная запись Google Tasks ещё не подтверждена.")
    transport = transport if transport is not None else TasksMutationTransport()
    target = claim_mutation(workspace, account, verified_subject, operation, guard=guard, allowed_lists=allowed_lists)
    if target.get("replay"):
        return target
    endpoint = BASE + "/lists/" + quote(target["list_id"], safe="") + "/tasks"
    etag = target.get("provider_etag")
    try:
        unchanged = False
        if patch:
            endpoint += "/" + quote(target["provider_id"], safe="")
            remote = await transport.request(endpoint, token=token)
            if (not isinstance(remote, dict) or remote.get("id") != target["provider_id"]
                    or remote.get("deleted") or remote.get("assignmentInfo") is not None
                    or remote.get("etag") != etag):
                raise Rejected(409, "Задача Google Tasks уже изменилась. Обновите список.")
            values = normalize({**remote, "_listId": target["list_id"]})
            current = _projected_fields(values, provider_metadata(remote)[1])
            unchanged = all(current[field] == value for field, value in operation["fields"].items())
        with workspace.connect() as db:
            db.execute("BEGIN")
            recheck_mutation(db, workspace, account, operation, target, guard)
    except Exception:
        abandon_mutation(workspace, operation, target)
        raise
    if unchanged:
        abandon_mutation(workspace, operation, target)
        return {"id": operation["local_id"], "replay": False}
    fields = dict(operation["fields"])
    if "due" in fields:
        fields["due"] = fields["due"] + "T00:00:00Z" if fields["due"] else None
    if patch and fields.get("status") == GT_OPEN:
        fields["completed"] = None
    parameters = {"parent": target["parent"]} if not patch and target.get("parent") else None
    try:
        raw = await transport.mutate("PATCH" if patch else "POST", endpoint, token=token,
                                     data=fields, etag=etag, params=parameters)
    except Rejected as error:
        if patch and error.status == 412:
            abandon_mutation(workspace, operation, target)
            raise Rejected(409, "Задача Google Tasks уже изменилась. Обновите список.") from None
        raise
    item = _confirmed(raw, target, operation)
    return project(workspace, account, verified_subject, [item], guard=guard, receipt=(operation, target))
