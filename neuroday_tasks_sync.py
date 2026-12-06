"""Bounded Google Tasks reads and separately negotiated status write-back."""
import asyncio
from urllib.parse import quote

from demo_core import Rejected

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


async def complete_snapshot(transport, token):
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
            return result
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
