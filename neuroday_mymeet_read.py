"""Bounded MYmeet reads for one explicitly approved Web account."""
from datetime import datetime, timedelta, timezone
import http.client
import json
import re
from urllib.parse import urlencode

from demo_core import Rejected
from neuroday_imports import explicit_google_event_id
from neuroday_google_calendar import ProviderError
from neuroday_mymeet_projection import project

HOST = "backend.mymeet.ai"
MAX_BODY = 2 * 1024 * 1024
PAGE_SIZE = 50
MAX_PAGES = 4
MAX_IMPORTS = 20


class MymeetRead:
    def __init__(self, token, *, connection_factory=None):
        if not re.fullmatch(r"[!-~]{16,512}", token):
            raise ValueError("Invalid Web MYmeet credential")
        self.token = token
        self.connection_factory = connection_factory or http.client.HTTPSConnection

    def _get(self, path, params, *, missing=False):
        connection = self.connection_factory(HOST, timeout=5)
        try:
            connection.request("GET", path + "?" + urlencode(params), headers={
                "X-API-KEY": self.token, "Accept": "application/json", "Accept-Encoding": "identity",
            })
            with connection.getresponse() as response:
                if missing and response.status == 404:
                    return None
                if response.status in {401, 403}:
                    raise Rejected(409, "MYmeet отклонил доступ.")
                if response.status != 200:
                    raise Rejected(502, "Не удалось получить данные MYmeet.")
                raw = response.read(MAX_BODY + 1)
                if len(raw) > MAX_BODY:
                    raise Rejected(502, "Ответ MYmeet слишком велик.")
                result = json.loads(raw)
                if not isinstance(result, dict):
                    raise Rejected(502, "MYmeet вернул неожиданный ответ.")
                return result
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            raise Rejected(502, "Не удалось получить данные MYmeet.") from None
        finally:
            connection.close()

    def candidates(self, now):
        result = []
        seen = set()
        for page in range(MAX_PAGES):
            response = self._get("/api/workspaces/active/all-meetings", {
                "page": page, "perPage": PAGE_SIZE,
                "dateFrom": int((now - timedelta(days=30)).timestamp() * 1000),
                "dateTo": int(now.timestamp() * 1000),
            })
            items = next((response[key] for key in ("followups", "items", "meetings", "data") if key in response), None)
            if not isinstance(items, list) or len(items) > PAGE_SIZE or any(not isinstance(item, dict) for item in items):
                raise Rejected(502, "MYmeet вернул неполный список встреч.")
            for item in items:
                event = explicit_google_event_id(item)
                if event is None:
                    continue
                meeting = item.get("id") or item.get("meetingId") or item.get("meeting_id")
                if not isinstance(meeting, str) or not re.fullmatch(r"[A-Za-z0-9._~:-]{1,256}", meeting):
                    raise Rejected(502, "MYmeet вернул неожиданный идентификатор.")
                if event in seen:
                    raise Rejected(409, "Найдены несколько протоколов для одной встречи. Требуется сверка.")
                seen.add(event)
                result.append((event, item))
            total = response.get("total", response.get("totalCount"))
            if len(items) < PAGE_SIZE or type(total) is int and (page + 1) * PAGE_SIZE >= total:
                return result
        raise Rejected(502, "Список MYmeet превышает предел одного обновления.")

    def protocol(self, meeting):
        return self._get("/api/storage/download", {"meeting_id": meeting, "format": "json"}, missing=True)


def sync(workspace, account, calendar, client, *, guard, now=None):
    """Import exact owned Calendar matches idempotently; keep every previous record."""
    if not callable(guard):
        raise TypeError("An account and session guard is required")
    total = {"protocols": 0, "tasks": 0}
    with workspace.connect() as db:
        guard(db)
    candidates = client.candidates(now or datetime.now(timezone.utc))
    if len(candidates) > MAX_IMPORTS:
        raise Rejected(409, "Слишком много протоколов для одной сверки.")
    for event_id, item in candidates:
        with workspace.connect() as db:
            guard(db)
        try:
            owned = calendar.owned_event(event_id)
        except ProviderError as error:
            if error.status in {404, 410}:
                continue
            raise Rejected(502, "Не удалось подтвердить встречу Google Calendar.") from None
        except Rejected as error:
            if error.status in {400, 409}:
                continue
            raise
        def fetch_protocol(meeting_id):
            with workspace.connect() as db:
                guard(db)
            return client.protocol(meeting_id)

        changed = project(workspace, account, calendar.subject, item, owned, fetch_protocol, guard=guard)
        total["protocols"] += int(changed["created"])
        total["tasks"] += changed["tasks_created"]
    return total
