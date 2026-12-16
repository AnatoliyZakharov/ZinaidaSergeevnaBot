"""Loopback-only HTTPS prototype and offline Telegram command harness."""
import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import tempfile
import ssl
import time
from collections import defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from aiohttp import web
from telegram.ext import CommandHandler

import demo_otp
import demo_workflows
import neuroday_commands
import neuroday_analytics
import neuroday_telegram_link
import neuroday_calendar_projection
import neuroday_mymeet_projection
import neuroday_mymeet_read
from neuroday_imports import _external_key
from neuroday_google_calendar import OwnedCalendar, ProviderError, SyntheticCalendarTransport
import neuroday_preferences
import neuroday_contacts
import neuroday_daily_jobs
import neuroday_daily_runner
import neuroday_daily_notifications
import neuroday_google_tasks
import neuroday_task_ingest
import neuroday_tasks_sync
import neuroday_telemost
from neuroday_speechkit import PCM_LIMIT, SpeechKit
from neuroday_integrations import CALLBACK, CALLBACK_COOKIES, STATE_TTL, Integrations, MissingRefreshToken, SubjectMismatch
import production_calendar
from demo_core import Rejected, SESSION_SECONDS, Workspace, digest

ASSETS = Path(__file__).with_name("demo_web")
COOKIE = "__Host-zina_session"
ID_RE = r"[1-9][0-9]{0,17}"


def telegram_handlers(workspace):
    """Only registered by the offline harness, never by the production bot."""
    async def link(update, context):
        if len(context.args) != 1:
            raise Rejected(400, "Команда: /web_link КОД")
        workspace.confirm_link(update.effective_user.id, context.args[0])
        await update.effective_message.reply_text("Код подтверждён. Вернитесь в браузер.")

    async def edit(update, context):
        if len(context.args) < 3 or any(not re.fullmatch(ID_RE, arg) for arg in context.args[:2]):
            raise Rejected(400, "Команда: /task_status ID ВЕРСИЯ СТАТУС")
        item_id, version = map(int, context.args[:2])
        status = " ".join(context.args[2:])
        item = workspace.edit(update.effective_user.id, "tasks", item_id,
                              {"status": status, "version": version})
        await update.effective_message.reply_text(json.dumps(item, ensure_ascii=False))

    async def workday(update, context):
        if context.args:
            raise Rejected(400, "Команда: /workday")
        snapshot = workspace.snapshot(update.effective_user.id)
        await update.effective_message.reply_text(json.dumps(snapshot, ensure_ascii=False))

    async def contacts(update, context):
        if context.args:
            raise Rejected(400, "Команда: /contacts")
        neuroday_contacts.prepare(workspace)
        entries = neuroday_contacts.list_contacts(workspace, update.effective_user.id)
        await update.effective_message.reply_text(json.dumps(entries, ensure_ascii=False))

    async def add_contact(update, context):
        if len(context.args) < 2:
            raise Rejected(400, "Команда: /add_contact ИМЯ EMAIL")
        neuroday_contacts.prepare(workspace)
        entry = neuroday_contacts.create_contact(workspace, update.effective_user.id,
            {"first_name": " ".join(context.args[:-1]), "email": context.args[-1]})
        await update.effective_message.reply_text(json.dumps(entry, ensure_ascii=False))

    async def forward_fixture(update, context):
        if len(context.args) < 2 or not re.fullmatch(r"[0-9]{1,18}", context.args[0]):
            raise Rejected(400, "Команда стенда: /forward_fixture UPDATE_ID НАЗВАНИЕ")
        actor = update.effective_user.id
        demo_workflows.prepare(workspace)
        neuroday_task_ingest.prepare(workspace)
        result = neuroday_task_ingest.ingest_telegram_task(
            workspace, actor, bot_id=1, bound_actor=actor, private_chat=actor, sender=actor,
            update_id=int(context.args[0]), title=" ".join(context.args[1:]))
        await update.effective_message.reply_text(json.dumps(result, ensure_ascii=False))

    async def command_fixture(update, context):
        if len(context.args) < 2:
            raise Rejected(400, "Команда стенда: /assistant_fixture REQUEST_ID ТЕКСТ")
        demo_workflows.prepare(workspace)
        neuroday_preferences.prepare(workspace)
        result = neuroday_commands.execute(workspace, update.effective_user.id,
                                           " ".join(context.args[1:]), context.args[0])
        await update.effective_message.reply_text(json.dumps(result, ensure_ascii=False))

    async def confirm_fixture_link(update, context):
        workspace.require_fixture_writes()
        if len(context.args) != 1:
            raise Rejected(400, "Команда стенда: /telegram_confirm КОД")
        actor = update.effective_user.id
        neuroday_telegram_link.confirm(workspace, bot_id=1, sender=actor, private_chat=actor,
                                       code=context.args[0])
        await update.effective_message.reply_text("Вернитесь в Web и завершите привязку.")

    async def linked_command(update, context):
        workspace.require_fixture_writes()
        if len(context.args) < 2:
            raise Rejected(400, "Команда стенда: /linked_assistant REQUEST_ID ТЕКСТ")
        actor = update.effective_user.id
        account, generation = neuroday_telegram_link.resolve_binding(workspace, bot_id=1, sender=actor, private_chat=actor)
        guard = lambda db: neuroday_telegram_link.assert_binding(
            db, account, bot_id=1, sender=actor, private_chat=actor, generation=generation)
        result = neuroday_commands.execute(workspace, account, " ".join(context.args[1:]),
                                           context.args[0], guard=guard)
        await update.effective_message.reply_text(json.dumps(result, ensure_ascii=False))

    async def linked_forward(update, context):
        workspace.require_fixture_writes()
        if len(context.args) < 2 or not re.fullmatch(r"[0-9]{1,18}", context.args[0]):
            raise Rejected(400, "Команда стенда: /linked_forward UPDATE_ID НАЗВАНИЕ")
        actor = update.effective_user.id
        account, generation = neuroday_telegram_link.resolve_binding(workspace, bot_id=1, sender=actor,
                                                                    private_chat=actor)

        def guard(db):
            neuroday_telegram_link.assert_binding(db, account, bot_id=1, sender=actor, private_chat=actor,
                                                 generation=generation)

        result = neuroday_task_ingest.ingest_telegram_task(
            workspace, account, bot_id=1, bound_actor=actor, private_chat=actor, sender=actor,
            update_id=int(context.args[0]), title=" ".join(context.args[1:]), guard=guard)
        await update.effective_message.reply_text(json.dumps(result, ensure_ascii=False))

    return {"web_link": CommandHandler("web_link", link), "task_status": CommandHandler("task_status", edit),
            "workday": CommandHandler("workday", workday), "contacts": CommandHandler("contacts", contacts),
            "add_contact": CommandHandler("add_contact", add_contact),
            "forward_fixture": CommandHandler("forward_fixture", forward_fixture),
            "assistant_fixture": CommandHandler("assistant_fixture", command_fixture),
            "telegram_confirm": CommandHandler("telegram_confirm", confirm_fixture_link),
            "linked_assistant": CommandHandler("linked_assistant", linked_command),
            "linked_forward": CommandHandler("linked_forward", linked_forward)}


async def demo_telegram(workspace, actor, text):
    """Local operator harness. Actor IDs are synthetic fixture identities."""
    command, *args = text.split() or [""]
    handler = telegram_handlers(workspace).get(command.removeprefix("/"))
    if not command.startswith("/") or handler is None:
        raise Rejected(400, "Неизвестная команда.")
    replies = []

    async def reply_text(message):
        replies.append(message)

    update = SimpleNamespace(effective_user=SimpleNamespace(id=actor),
                             effective_message=SimpleNamespace(reply_text=reply_text))
    await handler.callback(update, SimpleNamespace(args=args))
    return replies[0]


def create_app(workspace, origin, *, deliver_code=None, private_preview=False, integration_transport=None, calendar_fixture=None, voice_fixture=None, admin_fixture_accounts=(), mymeet_fixture=None, telemost_fixture=None, reminder_fixture_accounts=(), tasks_fixture=None):
    if private_preview:
        workspace.require_private_preview()
    neuroday = private_preview or deliver_code is not None
    fixture_channels = neuroday and workspace.fixture_writes_enabled()
    if (calendar_fixture is not None or voice_fixture is not None or admin_fixture_accounts or mymeet_fixture is not None or telemost_fixture is not None or reminder_fixture_accounts or tasks_fixture is not None) and not fixture_channels:
        raise Rejected(403, "Имитатор интеграций требует отдельную SQLite для фикстур.")
    workspace.prepare_email_auth()
    if neuroday:
        demo_otp.prepare(workspace)
        demo_workflows.prepare(workspace)
        production_calendar.prepare(workspace)
        neuroday_preferences.prepare(workspace)
        neuroday_contacts.prepare(workspace)
        neuroday_task_ingest.prepare(workspace)
    if fixture_channels:
        neuroday_telegram_link.prepare(workspace)
    if tasks_fixture is not None:
        tasks_fixture = dict(tasks_fixture)
        if any(not isinstance(value, tuple) or len(value) != 2 or not isinstance(value[0], str)
               or not value[0].startswith("synthetic-")
               or getattr(value[1], "fixture_operations", False) is not True
               or isinstance(value[1], neuroday_tasks_sync.TasksMutationTransport)
               for value in tasks_fixture.values()):
            raise ValueError("Synthetic Tasks requires a fixture transport and subject")
        neuroday_google_tasks.prepare(workspace)
    fixture_tasks_pending = set()
    reminder_fixture_accounts = frozenset(reminder_fixture_accounts)
    if reminder_fixture_accounts:
        neuroday_daily_notifications.prepare_inbox(workspace)

    async def run_reminder_fixture():
        while True:
            now = datetime.now(timezone.utc)
            for account in reminder_fixture_accounts:
                for job in neuroday_daily_notifications.NOTIFICATIONS:
                    try:
                        neuroday_daily_notifications.deliver_inbox(workspace, account, job, now=now)
                    except Rejected:
                        continue
            await asyncio.sleep(60)

    voice_accounts = frozenset()
    speechkit = None
    if private_preview and os.environ.get("NEURODAY_SPEECHKIT_APPROVED") == "1":
        account_list = os.environ.get("NEURODAY_SPEECHKIT_ACCOUNTS", "")
        credential = os.environ.get("NEURODAY_SPEECHKIT_API_KEY", "")
        if re.fullmatch(ID_RE + "(?:," + ID_RE + ")*", account_list) and credential:
            voice_accounts = frozenset(map(int, account_list.split(",")))
            speechkit = SpeechKit(credential)
    voice_quota = defaultdict(deque)
    admin_fixture_accounts = frozenset(admin_fixture_accounts)
    analytics_accounts = frozenset()
    analytics_allowed = os.environ.get("NEURODAY_ANALYTICS_ACCOUNTS", "")
    if (private_preview and os.environ.get("NEURODAY_ANALYTICS_APPROVED") == "1"
            and re.fullmatch(ID_RE + "(?:," + ID_RE + ")*", analytics_allowed)):
        analytics_accounts = frozenset(map(int, analytics_allowed.split(",")))
    analytics_subjects = frozenset()
    subjects = os.environ.get("NEURODAY_ANALYTICS_SUBJECTS", analytics_allowed)
    if analytics_accounts and re.fullmatch(ID_RE + "(?:," + ID_RE + ")*", subjects):
        analytics_subjects = frozenset(map(int, subjects.split(",")))
    if not analytics_subjects:
        analytics_accounts = frozenset()

    def collect_analytics(account):
        return bool(admin_fixture_accounts or account in analytics_subjects)

    if admin_fixture_accounts or analytics_accounts:
        neuroday_analytics.prepare(workspace)
    if telemost_fixture is not None:
        if calendar_fixture is None:
            raise ValueError("A fixture Calendar is required for Telemost")
        neuroday_telemost.prepare(workspace)
    if calendar_fixture is not None:
        neuroday_calendar_projection.prepare(workspace)
        with workspace.connect(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS web_calendar_fixture_invite_claims (
                event_key TEXT PRIMARY KEY, attempt_key TEXT NOT NULL
            )""")
    if mymeet_fixture is not None:
        neuroday_mymeet_projection.prepare(workspace)
    calendar = production_calendar.Calendar(Path(workspace.path).parent) if neuroday else None
    integrations = Integrations(
        workspace, origin, transport=integration_transport, tasks_preview=private_preview,
        oauth_allowed=not fixture_channels or integration_transport is not None,
        calendar_only=private_preview and os.environ.get("NEURODAY_GOOGLE_CALENDAR_READ_APPROVED") == "1",
    ) if neuroday else None
    mymeet_client = None
    mymeet_account = None
    if private_preview and integrations.calendar_read_enabled and os.environ.get("NEURODAY_MYMEET_READ_APPROVED") == "1":
        account_value = os.environ.get("NEURODAY_MYMEET_ACCOUNT", "")
        credential = os.environ.get("NEURODAY_MYMEET_API_KEY", "")
        if re.fullmatch(ID_RE, account_value) and credential and integrations.provider_available("google-calendar", int(account_value)):
            mymeet_account = int(account_value)
            mymeet_client = neuroday_mymeet_read.MymeetRead(credential)
            neuroday_mymeet_projection.prepare(workspace)
    mymeet_pending = False
    mymeet_background = mymeet_client is not None and os.environ.get("NEURODAY_MYMEET_BACKGROUND_APPROVED") == "1"
    if mymeet_background:
        neuroday_daily_jobs.prepare(workspace)

    async def run_mymeet_background():
        async def import_due(_dispatch, guard):
            await sync_mymeet(mymeet_account, None, job_guard=guard)
            return True

        while True:
            if integrations.calendar_binding_matches(integrations._active_calendar(mymeet_account)):
                prefs = neuroday_preferences.get(workspace, mymeet_account)
                await neuroday_daily_runner.sync_due(
                    workspace, mymeet_account, "mymeet", prefs["timezone"], transport=import_due,
                    clock=lambda: datetime.now(timezone.utc))
            await asyncio.sleep(60)

    otp_key = secrets.token_bytes(32)
    host = origin.removeprefix("https://")
    windows = defaultdict(deque)

    @web.middleware
    async def boundary(request, handler):
        try:
            if request.host != host:
                raise Rejected(400, "Недопустимый адрес.")
            request_origin = request.headers.get("Origin")
            if request_origin is not None and request_origin != origin:
                raise Rejected(403, "Недопустимый источник.")
            if request.method not in {"GET", "HEAD"} and request_origin != origin:
                raise Rejected(403, "Недопустимый источник.")
            now = time.monotonic()
            key = "link" if request.path.startswith(("/api/link/", "/api/email/")) else "api"
            if request.path.startswith("/api/"):
                recent = windows[key]
                while recent and recent[0] <= now - 60:
                    recent.popleft()
                if len(recent) >= (20 if key == "link" else 180):
                    raise Rejected(429, "Слишком много запросов. Повторите через минуту.")
                recent.append(now)
            response = await handler(request)
        except Rejected as exc:
            response = web.json_response({"error": str(exc)}, status=exc.status)
        except web.HTTPException as exc:
            response = web.json_response({"error": exc.reason}, status=exc.status)
        for key, value in {
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
                                       "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; "
                                       "form-action 'self'; img-src 'self'",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        }.items():
            response.headers[key] = value
        return response

    app = web.Application(middlewares=[boundary], client_max_size=8192)

    if (private_preview and integrations is not None) or reminder_fixture_accounts:
        async def integration_sync_lifecycle(_app):
            workers = []
            if private_preview and integrations.tasks_sync_enabled:
                workers.append(asyncio.create_task(integrations.run_google_tasks_sync()))
            if private_preview and integrations.calendar_read_enabled:
                workers.append(asyncio.create_task(integrations.run_google_calendar_sync()))
            if reminder_fixture_accounts:
                workers.append(asyncio.create_task(run_reminder_fixture()))
            if mymeet_background:
                workers.append(asyncio.create_task(run_mymeet_background()))
            try:
                yield
            finally:
                for worker in workers:
                    worker.cancel()
                await asyncio.gather(*workers, return_exceptions=True)

        app.cleanup_ctx.append(integration_sync_lifecycle)

    async def body(request):
        try:
            if request.content_type != "application/json":
                raise ValueError
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError
            return data
        except ValueError:
            raise Rejected(400, "Ожидается JSON-объект.") from None

    def authenticate(request, mutation=False):
        account, csrf, name = workspace.session(request.cookies.get(COOKIE))
        if mutation and not hmac.compare_digest(
            csrf.encode(), request.headers.get("X-CSRF-Token", "").encode()
        ):
            raise Rejected(403, "Проверка CSRF не пройдена.")
        return account, csrf, name

    async def session(request):
        try:
            account, csrf, name = authenticate(request)
        except Rejected as exc:
            if exc.status != 401:
                raise
            return web.json_response({"linked": False, "passwordLogin": True} if private_preview else {"linked": False})
        result = {"linked": True, "csrf": csrf, "name": name}
        if private_preview:
            result["passwordLogin"] = True
        if neuroday:
            result["assistant"] = demo_otp.assistant_profile(workspace, account)
            if voice_fixture is not None:
                result["voiceFixture"] = True
            elif account in voice_accounts:
                result["voicePcm"] = True
            if collect_analytics(account):
                neuroday_analytics.record(workspace, account, "user_active")
            if account in admin_fixture_accounts:
                result["adminFixture"] = True
            if account in analytics_accounts:
                result["adminAnalytics"] = True
            if account in reminder_fixture_accounts:
                result["reminderFixture"] = True
            if calendar_fixture is not None and account in calendar_fixture:
                result["calendarFixture"] = True
            if tasks_fixture is not None and account in tasks_fixture:
                result["tasksFixture"] = True
        return web.json_response(result)

    async def start(request):
        data = await body(request)
        return web.json_response(workspace.start_link(data.get("actor")))

    async def finish(request):
        data = await body(request)
        token = workspace.finish_link(data.get("code"), data.get("browser_secret"),
                                      request.cookies.get(COOKIE))
        return session_response(token)

    async def email(request):
        data = await body(request)
        token = workspace.email_auth(
            data.get("email"), data.get("password"),
            register=request.match_info["mode"] == "register",
            previous_token=request.cookies.get(COOKIE),
        )
        if private_preview:
            account, _, _ = workspace.session(token)
            demo_workflows.seed(workspace, account)
        return session_response(token)

    def session_response(token):
        response = web.json_response({"linked": True})
        response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, secure=True,
                            httponly=True, samesite="Strict", path="/")
        return response

    def google_task_view(account):
        if tasks_fixture is not None and account in tasks_fixture:
            subject, _ = tasks_fixture[account]
            return {**neuroday_google_tasks.view(workspace, account, verified_subject=subject),
                    "connected": True, "writable": True, "fixture": True}
        return integrations.google_task_view(account)

    def visible_tasks(account, tasks):
        if not neuroday:
            return tasks
        metadata = google_task_view(account)
        projected_ids = set(metadata["projected_ids"])
        return [task for task in tasks if task["id"] not in projected_ids
                or task["id"] in metadata["tasks"]]

    def require_local_task(account, item_id):
        if neuroday and type(item_id) is int:
            if item_id in google_task_view(account)["projected_ids"]:
                raise Rejected(409, "Изменяйте эту задачу через Google Tasks.")

    async def items(request):
        account, _, _ = authenticate(request)
        if request.query.keys() - {"q", "status"}:
            raise Rejected(400, "Недопустимые параметры.")
        table = request.match_info["table"]
        rows = workspace.items(account, table, query=request.query.get("q", ""),
                               status=request.query.get("status", ""))
        if table == "tasks":
            rows = visible_tasks(account, rows)
        elif neuroday:
            rows = demo_workflows.active_schedule(workspace, account, rows)
        return web.json_response({"items": rows})

    async def edit(request):
        data = await body(request)
        account, _, _ = authenticate(request, mutation=True)
        if request.query:
            raise Rejected(400, "Недопустимые параметры.")
        if neuroday and request.match_info["table"] == "schedule":
            raise Rejected(400, "Редактируйте встречу через карточку календаря.")
        table, item_id = request.match_info["table"], int(request.match_info["id"])
        if table == "tasks":
            require_local_task(account, item_id)
        item = workspace.edit(account, table, item_id, data)
        return web.json_response({"item": item})

    async def workday(request):
        account, _, _ = authenticate(request)
        if request.query:
            raise Rejected(400, "Недопустимые параметры.")
        result = workspace.snapshot(account)
        result["tasks"] = visible_tasks(account, result["tasks"])
        if neuroday:
            result["schedule"] = demo_workflows.active_schedule(workspace, account, result["schedule"])
        return web.json_response(result)

    async def export(request):
        account, _, _ = authenticate(request)
        if request.query:
            raise Rejected(400, "Недопустимые параметры.")
        result = workspace.export(account)
        result["tasks"] = visible_tasks(account, result["tasks"])
        return web.json_response(result,
                                 headers={"Content-Disposition": 'attachment; filename="zina.json"'})

    async def logout(request):
        authenticate(request, mutation=True)
        workspace.logout(request.cookies[COOKIE])
        response = web.json_response({"linked": False})
        response.set_cookie(COOKIE, "", max_age=0, secure=True, httponly=True,
                            samesite="Strict", path="/")
        return response

    async def otp_start(request):
        data = await body(request)
        challenge = demo_otp.start(workspace, data.get("email"), deliver_code, otp_key)
        return web.json_response({"challenge": challenge})

    async def otp_verify(request):
        data = await body(request)
        token = demo_otp.verify(workspace, data.get("email"), data.get("challenge"),
                                data.get("code"), otp_key, request.cookies.get(COOKIE))
        account, _, _ = workspace.session(token)
        demo_workflows.seed(workspace, account)
        return session_response(token)

    async def save_assistant(request):
        data = await body(request)
        account, _, _ = authenticate(request, mutation=True)
        demo_otp.save_assistant(workspace, account, data.get("portrait"), data.get("name"))
        return web.json_response({"ok": True})

    async def assistant_command(request):
        account, _, _ = authenticate(request, mutation=True)
        data = await body(request)
        prefs = effective_preferences(request, account)
        zone = prefs["effectiveTimezone"]

        def read_schedule(view, **options):
            rows = demo_workflows.snapshot(workspace, account, display_timezone=zone)
            add_calendar_projection(rows, account, zone, view, {"view": view, **options})
            return rows["schedule"]

        def read_workspace(kind):
            if kind == "schedule":
                return read_schedule("day")
            return visible_tasks(account, demo_workflows.snapshot(workspace, account)["tasks"])

        result = neuroday_commands.execute(workspace, account, data.get("command"), data.get("requestId"),
                                           display_timezone=zone, workspace_reader=read_workspace,
                                           slot_reader=lambda day: read_schedule("week", week_start=day),
                                           business_hours=(prefs["workStart"], prefs["workEnd"]))
        if collect_analytics(account) and (result.get("created") or result.get("meeting")):
            feature = "tasks_used" if result.get("created") else "calendar_used"
            neuroday_analytics.record_value(workspace, account, feature)
        return web.json_response(result)

    async def fixture_telegram_link(request):
        account, _, _ = authenticate(request, mutation=True)
        session = request.cookies[COOKIE]
        action = request.match_info.get("action")
        if action == "start":
            return web.json_response(neuroday_telegram_link.start(workspace, account, session, bot_id=1))
        if action == "finish":
            data = await body(request)
            neuroday_telegram_link.finish(workspace, account, session, data.get("actor"))
        if action == "disconnect":
            neuroday_telegram_link.disconnect(workspace, account, session)
        return web.json_response(neuroday_telegram_link.status(workspace, account, session))

    async def analytics_report(request):
        account, _, _ = authenticate(request, mutation=True)
        allowed = admin_fixture_accounts if request.path.startswith("/api/fixture/") else analytics_accounts
        if account not in allowed:
            raise Rejected(403, "Недостаточно прав.")
        values = request.query.getall("days", [])
        if len(values) != 1 or values[0] not in {"1", "7", "30"}:
            raise Rejected(400, "Выберите период: 1, 7 или 30 дней.")
        subjects = None if request.path.startswith("/api/fixture/") else analytics_subjects
        return web.json_response(neuroday_analytics.report(workspace, int(values[0]), accounts=subjects))

    async def fixture_tasks_action(request):
        account, _, _ = authenticate(request, mutation=True)
        binding = tasks_fixture.get(account)
        if binding is None:
            raise Rejected(403, "Тестовый Google Tasks не привязан.")
        data = await body(request)
        session = request.cookies[COOKIE]
        subject, transport = binding

        def guard(db):
            active = db.execute("SELECT 1 FROM sessions WHERE token=? AND account=? AND expires>?",
                                (digest(session), account, int(time.time()))).fetchone()
            if active is None or tasks_fixture.get(account) is not binding:
                raise Rejected(409, "Сессия или привязка тестовых задач изменилась.")

        if account in fixture_tasks_pending:
            raise Rejected(409, "Данные задач уже меняются.")
        fixture_tasks_pending.add(account)
        try:
            if data == {"action": "refresh"}:
                with workspace.connect() as db:
                    guard(db)
                items, lists = await neuroday_tasks_sync.complete_snapshot(transport, None, with_lists=True)
                result = neuroday_google_tasks.project(workspace, account, subject, items, lists=lists,
                                                        complete=True, guard=guard)
            elif data.get("action") in ("create", "patch"):
                result = await neuroday_tasks_sync.mutate(workspace, account, subject, data, transport=transport,
                                                          token=None, allowed=True, guard=guard,
                                                          conditional_supported=True)
            else:
                result = await neuroday_tasks_sync.mutate_fixture(workspace, account, subject, data,
                                                                  transport=transport, guard=guard)
            return web.json_response(result)
        finally:
            fixture_tasks_pending.discard(account)

    async def fixture_reminders(request):
        account, _, _ = authenticate(request, mutation=request.method == "POST")
        if account not in reminder_fixture_accounts:
            raise Rejected(403, "Тестовые напоминания недоступны.")
        if request.method == "POST":
            data = await body(request)
            receipt = data.get("receipt")
            if set(data) != {"receipt"} or not isinstance(receipt, str) or not 1 <= len(receipt) <= 128:
                raise Rejected(400, "Недопустимое напоминание.")
            neuroday_daily_notifications.acknowledge_inbox(workspace, account, receipt)
        return web.json_response({"items": neuroday_daily_notifications.pending_inbox(workspace, account)})

    async def fixture_voice(request):
        account, _, _ = authenticate(request, mutation=True)
        if request.content_type not in {"audio/ogg", "audio/webm", "audio/mp4"}:
            raise Rejected(415, "Ожидается звуковая запись Ogg, WebM или MP4.")
        size = request.content_length
        if size is None or not 1 <= size <= 131072:
            raise Rejected(413, "Запись должна быть короче и не превышать 128 КиБ.")
        try:
            recording = await asyncio.wait_for(request.content.readexactly(size), timeout=8)
            transcript = await asyncio.wait_for(voice_fixture(recording, request.content_type), timeout=5)
        except (TimeoutError, asyncio.IncompleteReadError):
            raise Rejected(502, "Не удалось получить или распознать запись.") from None
        current, _, _ = authenticate(request, mutation=True)
        if current != account:
            raise Rejected(403, "Сессия изменилась.")
        return web.json_response({"transcript": demo_workflows.text(transcript, maximum=200, required=True)})

    async def speechkit_voice(request):
        account, _, _ = authenticate(request, mutation=True)
        if account not in voice_accounts:
            raise Rejected(403, "Распознавание речи недоступно.")
        size = request.content_length
        if request.content_type != "application/octet-stream":
            raise Rejected(415, "Ожидается звуковая запись PCM.")
        if size is None or not 2 <= size <= PCM_LIMIT or size % 2:
            raise Rejected(413, "Недопустимый размер звуковой записи.")
        try:
            recording = await asyncio.wait_for(request.content.readexactly(size), timeout=5)
        except (TimeoutError, asyncio.IncompleteReadError):
            raise Rejected(400, "Не удалось получить запись.") from None
        authenticate(request, mutation=True)
        now = time.monotonic()
        recent = voice_quota[account]
        while recent and recent[0] <= now - 3600:
            recent.popleft()
        if len(recent) >= 12 or recent and recent[-1] > now - 15:
            raise Rejected(429, "Лимит распознавания исчерпан. Попробуйте позже.")
        recent.append(now)
        transcript = await speechkit(recording)
        authenticate(request, mutation=True)
        return web.json_response({"transcript": demo_workflows.text(transcript, maximum=200, required=True)})

    async def fixture_calendar_command(request):
        account, _, _ = authenticate(request, mutation=True)
        adapter = calendar_fixture.get(account)
        if adapter is None:
            raise Rejected(403, "Тестовый календарь не привязан.")
        action = request.match_info["action"]
        payload = await body(request)
        if payload.get("confirmed") is not True:
            raise Rejected(400, "Подтвердите операцию с тестовым календарём.")

        def guard(db):
            session = request.cookies.get(COOKIE)
            active = db.execute("SELECT 1 FROM sessions WHERE token=? AND account=? AND expires>?",
                                (digest(session), account, int(time.time()))).fetchone()
            if active is None or calendar_fixture.get(account) is not adapter:
                raise Rejected(409, "Сессия или привязка тестового календаря изменилась.")

        with workspace.connect() as db:
            guard(db)
        try:
            if action == "refresh":
                return web.json_response(neuroday_calendar_projection.refresh(workspace, account, adapter, guard=guard))
            if action == "telemost":
                create = telemost_fixture.get(account) if telemost_fixture is not None else None
                if create is None:
                    raise Rejected(403, "Тестовый Телемост не привязан.")
                return web.json_response(neuroday_telemost.process_upcoming(
                    workspace, account, adapter, create_conference=create, guard=guard))
            event_id = payload.get("eventId")
            revision = payload.get("revision")
            if action in {"create", "update"}:
                start, end = payload.get("start"), payload.get("end")
                if "localStart" in payload or "localEnd" in payload:
                    zone = effective_preferences(request, account)["effectiveTimezone"]
                    if payload.get("displayTimezone") != zone:
                        raise Rejected(409, "Часовой пояс изменился. Откройте редактор снова.")
                    previous = adapter.owned_event(event_id) if action == "update" else {}
                    display_zone = ZoneInfo(zone)
                    def bound(field, previous_field):
                        value = demo_workflows.parsed_date(payload.get(field), timestamp=True)
                        prior = previous.get(previous_field, {}).get("dateTime")
                        instant = demo_workflows._utc_for_meeting(value, display_zone, prior)
                        return {"dateTime": instant.isoformat(), "timeZone": zone}
                    start, end = bound("localStart", "start"), bound("localEnd", "end")
                if action == "create":
                    event = adapter.create(payload.get("operationId"), title=payload.get("title"),
                                           start=start, end=end, confirmed=True)
                else:
                    event = adapter.update(event_id, revision, title=payload.get("title"),
                                           start=start, end=end, confirmed=True)
            elif action == "invite":
                claim = None

                def before_send(current, additions):
                    nonlocal claim
                    scoped_event = _external_key("fixture-invite-event", account, adapter.subject,
                                                 adapter.calendar_id, current.id)
                    attempt = _external_key("fixture-invite-attempt", scoped_event, current.version,
                                            *sorted(additions))
                    with workspace.connect(write=True) as db:
                        guard(db)
                        inserted = db.execute("""INSERT INTO web_calendar_fixture_invite_claims
                            (event_key,attempt_key) VALUES (?,?) ON CONFLICT(event_key) DO NOTHING""",
                                              (scoped_event, attempt))
                        if inserted.rowcount != 1:
                            raise Rejected(409, "Предыдущая отправка приглашений не подтверждена.")
                    claim = (scoped_event, attempt)

                event = adapter.invite_fixture(event_id, revision, payload.get("addresses"),
                                               confirmed=True, before_send=before_send)
                if claim is not None:
                    # Only a validated PATCH result reaches this point. A
                    # read-only replay cannot release an unresolved attempt.
                    with workspace.connect(write=True) as db:
                        guard(db)
                        db.execute("""DELETE FROM web_calendar_fixture_invite_claims
                            WHERE event_key=? AND attempt_key=?""", claim)
            else:
                adapter.cancel(event_id, revision, confirmed=True)
                return web.json_response({"cancelled": True})
        except ProviderError as error:
            status = 409 if error.status in {404, 409, 412} else 502
            raise Rejected(status, "Тестовый календарь не смог выполнить операцию.") from None
        return web.json_response({"eventId": event.id, "revision": event.version})

    async def fixture_mymeet_import(request):
        account, _, _ = authenticate(request, mutation=True)
        adapter = mymeet_fixture.get(account)
        bound_calendar = calendar_fixture.get(account) if calendar_fixture is not None else None
        if adapter is None or bound_calendar is None:
            raise Rejected(403, "Тестовые подключения MYmeet и Calendar не привязаны.")
        payload = await body(request)
        meeting_id = payload.get("meetingId")
        if (set(payload) != {"meetingId", "confirmed"} or payload["confirmed"] is not True
                or not isinstance(meeting_id, str) or not 1 <= len(meeting_id) <= 256):
            raise Rejected(400, "Подтвердите импорт тестового протокола.")

        def guard(db):
            session = request.cookies.get(COOKIE)
            active = db.execute("SELECT 1 FROM sessions WHERE token=? AND account=? AND expires>?",
                                (digest(session), account, int(time.time()))).fetchone()
            if (active is None or mymeet_fixture.get(account) is not adapter
                    or calendar_fixture.get(account) is not bound_calendar):
                raise Rejected(409, "Сессия или привязка тестового сервиса изменилась.")
        try:
            result = adapter.import_protocol(workspace, account, bound_calendar, meeting_id, guard=guard)
        except ProviderError as error:
            status = 409 if error.status in {404, 409, 412} else 502
            raise Rejected(status, "Не удалось подтвердить событие в тестовом календаре.") from None
        return web.json_response(result)

    def effective_preferences(request, account):
        return neuroday_preferences.effective(neuroday_preferences.get(workspace, account),
                                              request.headers.get("X-Neuroday-Timezone"))

    async def workflow_snapshot(request):
        account, _, _ = authenticate(request)
        view = request.headers.get("X-Neuroday-Calendar-View")
        week = request.headers.get("X-Neuroday-Calendar-Week")
        if view not in (None, "none", "day", "week") or (week is None) != (view != "week"):
            raise Rejected(400, "Недопустимый диапазон календаря.")
        week_start = None
        if week is not None:
            try:
                week_start = date.fromisoformat(week)
                if week_start.isoformat() != week or not 1900 <= week_start.year <= 2200:
                    raise ValueError
            except ValueError:
                raise Rejected(400, "Недопустимая дата начала недели.") from None
        options = {} if view is None else {"view": view, "week_start": week_start}

        prefs = effective_preferences(request, account)
        zone = prefs["effectiveTimezone"]
        result = demo_workflows.snapshot(workspace, account, display_timezone=zone)
        result["calendarTimezone"] = zone
        result["timezoneFallback"] = prefs["timezoneFallback"]
        result["birthdays"] = neuroday_contacts.birthdays(workspace, account)
        metadata = google_task_view(account)
        visible = metadata["tasks"]
        fixture = metadata.get("fixture", False)
        result["googleTasksSync"] = metadata["connected"]
        if fixture:
            result["googleTasksFixture"] = True
            result["googleTaskLists"] = metadata["lists"]
        projected_ids = set(metadata["projected_ids"])
        if projected_ids or metadata["lists"]:
            listed = metadata["lists"] if fixture else [
                {key: item[key] for key in ("id", "title")} for item in metadata["lists"]
            ]
            result["googleTaskLists"] = listed
            result["googleTaskCreateLists"] = [item for item in listed
                                               if fixture or item["id"] in integrations.tasks_write_lists]
            result["googleTasksCreate"] = bool(result["googleTaskCreateLists"] and metadata["writable"]
                                               and (fixture or integrations.tasks_write_enabled))
            result["tasks"] = [
                {**task, "googleTask": {**visible[task["id"]], "editable": metadata["writable"]
                                       and (fixture or integrations.tasks_update_enabled
                                            and visible[task["id"]]["list_id"] in integrations.tasks_write_lists)
                                       and not visible[task["id"]]["assigned"]}}
                if task["id"] in visible else task
                for task in result["tasks"]
                if task["id"] not in projected_ids or task["id"] in visible
            ]
        add_calendar_projection(result, account, zone, view, options)
        return web.json_response(result)

    def add_calendar_projection(result, account, zone, view, options):
        bound_calendar = calendar_fixture.get(account) if calendar_fixture is not None else None
        if bound_calendar is not None and view != "none":
            result["schedule"].extend(neuroday_calendar_projection.items(
                workspace, account, subject=bound_calendar.subject, calendar_id=bound_calendar.calendar_id,
                display_timezone=zone, fixture_refs=True, include_received=bound_calendar.include_received,
                **options))
            result["schedule"].sort(key=lambda item: item["starts_at"])
        elif integrations.calendar_read_enabled and integrations.provider_available("google-calendar", account):
            result["calendarSync"] = integrations.calendar_binding_matches(integrations._active_calendar(account))
            if result["calendarSync"] and view != "none":
                result["schedule"].extend(integrations.calendar_items(account, zone, **options))
                result["schedule"].sort(key=lambda item: item["starts_at"])

    async def google_calendar_event_details(request):
        account, _, _ = authenticate(request)
        session = request.cookies[COOKIE]
        if set(request.query) != {"id"} or len(request.query) != 1:
            raise Rejected(400, "Укажите встречу.")
        result = await integrations.google_calendar_event_details(account, session, request.query["id"])
        return web.json_response(result, headers={"Cache-Control": "no-store"})

    async def workflow_meeting_end(request):
        account, _, _ = authenticate(request)
        if set(request.query) != {"start"} or len(request.query) != 1:
            raise Rejected(400, "Укажите время начала встречи.")
        zone = effective_preferences(request, account)["effectiveTimezone"]
        return web.json_response(demo_workflows.meeting_end(request.query["start"], zone))

    async def workflow_command(request):
        data = await body(request)
        account, _, _ = authenticate(request, mutation=True)
        action = request.match_info["action"]
        if action in ("meeting", "move_meeting"):
            browser_zone = request.headers.get("X-Neuroday-Timezone")
            zone = effective_preferences(request, account)["effectiveTimezone"]
            expected = data.get("displayTimezone", zone)

            def confirm_timezone(db):
                current, _ = neuroday_preferences.snapshot(db, account)
                actual = neuroday_preferences.effective(current, browser_zone)["effectiveTimezone"]
                if expected != actual or zone != actual:
                    raise Rejected(409, "Часовой пояс изменился. Откройте редактор встречи заново.")

            if action == "move_meeting":
                item_id = demo_workflows.move_meeting(workspace, account, data, display_timezone=zone,
                                                      guard=confirm_timezone)
            else:
                request_id = data.pop("requestId", None)
                receipt = None
                if request_id is not None:
                    if (data.get("id") is not None or not isinstance(request_id, str)
                            or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", request_id)):
                        raise Rejected(400, "Недопустимый идентификатор создания встречи.")
                    command_hash = hashlib.sha256(json.dumps([zone, data], sort_keys=True).encode()).hexdigest()
                    receipt = (request_id, command_hash)
                item_id = demo_workflows.meeting(workspace, account, data, display_timezone=zone,
                                                 guard=confirm_timezone, receipt=receipt)
        elif action == "cancel_meeting":
            item_id = demo_workflows.cancel_meeting(workspace, account, data)
        else:
            if action != "create":
                require_local_task(account, data.get("id"))
            item_id = demo_workflows.task(workspace, account, action, data)
        if collect_analytics(account) and action in {"meeting", "create"}:
            feature = "calendar_used" if action == "meeting" else "tasks_used"
            neuroday_analytics.record_value(workspace, account, feature)
        return web.json_response({"id": item_id})

    def integration_statuses(account):
        statuses = integrations.list(account)
        if mymeet_client is not None and account == mymeet_account:
            for status in statuses:
                if status["id"] == "mymeet":
                    ready = integrations.calendar_binding_matches(integrations._active_calendar(account))
                    status.update(status="connected" if ready else "reauth_required", mymeetRead=True,
                                  syncEnabled=ready)
        return statuses

    async def integration_list(request):
        account, _, _ = authenticate(request, mutation=True)
        return web.json_response({"integrations": integration_statuses(account)})

    async def sync_mymeet(account, session, *, job_guard=None):
        nonlocal mymeet_pending
        if mymeet_client is None or account != mymeet_account:
            raise Rejected(403, "Обновление MYmeet недоступно.")
        if mymeet_pending or account in integrations.calendar_pending:
            raise Rejected(409, "Данные встреч уже обновляются.")
        mymeet_pending = True
        integrations.calendar_pending.add(account)
        try:
            row, payload, adapter = await integrations.verified_primary_calendar(account, session)
            def guard(db):
                if job_guard is not None:
                    job_guard(db)
                if not integrations._calendar_current(db, account, row["revision"], session):
                    raise Rejected(409, "Сессия или подключение Google Calendar изменились.")

            if "refresh_token" in payload:
                with workspace.connect(write=True) as db:
                    guard(db)
                    db.execute("UPDATE web_google_connections SET refresh=? WHERE account=? AND provider='google-calendar'",
                               (integrations.cipher.encrypt(integrations.token(payload, "refresh_token").encode()), account))
            await asyncio.to_thread(neuroday_mymeet_read.sync, workspace, account, adapter, mymeet_client, guard=guard)
        finally:
            integrations.calendar_pending.discard(account)
            mymeet_pending = False

    async def integration_action(request):
        account, _, _ = authenticate(request, mutation=True)
        provider = request.match_info["provider"]
        action = request.match_info["action"]
        if action == "connect":
            url, browser = integrations.start(account, provider, request.cookies[COOKIE])
            response = web.json_response({"url": url})
            response.set_cookie(CALLBACK_COOKIES[provider], browser, max_age=STATE_TTL, secure=True,
                                httponly=True, samesite="Lax", path="/")
            return response
        if action == "check":
            await integrations.check(account, provider, request.cookies[COOKIE])
        elif action == "sync":
            if provider == "google-calendar":
                await integrations.sync_google_calendar(account, request.cookies[COOKIE])
            elif provider == "google-tasks":
                await integrations.sync_google_tasks(account, request.cookies[COOKIE])
            elif provider == "mymeet":
                await sync_mymeet(account, request.cookies[COOKIE])
            else:
                raise Rejected(404, "Операция недоступна.")
        else:
            integrations.disconnect(account, provider)
        return web.json_response({"integrations": integration_statuses(account)})

    async def google_task_command(request):
        account, _, _ = authenticate(request, mutation=True)
        # The provider accepts 8192 characters of notes, including multibyte text.
        operation = await body(request.clone(client_max_size=65536))
        return web.json_response(await integrations.write_google_task(account, request.cookies[COOKIE], operation))

    async def integration_callback(request):
        try:
            state = request.query.getall("state", [])
            code = request.query.getall("code", [])
            if len(state) != 1:
                raise Rejected(400, "Недействительный ответ Google.")
            await integrations.finish(request.cookies, state[0],
                                      code[0] if len(code) == 1 and "error" not in request.query else None,
                                      current_session=request.cookies.get(COOKIE))
        except SubjectMismatch:
            result = "mismatch"
        except MissingRefreshToken:
            result = "missing_refresh"
        except Rejected:
            result = "failed"
        else:
            result = "connected"
        if result != "connected":
            logging.getLogger(__name__).warning("Google OAuth callback rejected (%s)", result)
        return web.Response(status=303, headers={"Location": "/?section=integrations&google=" + result})

    async def contact_collection(request):
        account, _, _ = authenticate(request, mutation=True)
        if request.method == "GET":
            if request.query.keys() - {"q"} or len(request.query) > 1:
                raise Rejected(400, "Недопустимый фильтр.")
            return web.json_response({"contacts": neuroday_contacts.list_contacts(
                workspace, account, request.query.get("q", ""))})
        return web.json_response({"contact": neuroday_contacts.create_contact(workspace, account, await body(request))})

    async def birthday_greeting(request):
        account, _, _ = authenticate(request, mutation=True)
        data = await body(request)
        neuroday_contacts.set_greeting(workspace, account, int(request.match_info["contact_id"]),
                                       data.get("day"), data.get("greeted"))
        return web.json_response({"ok": True})

    async def contact_item(request):
        account, _, _ = authenticate(request, mutation=True)
        payload = await body(request)
        version = payload.pop("version", None)
        contact_id = int(request.match_info["contact_id"])
        if request.method == "PATCH":
            result = neuroday_contacts.update_contact(workspace, account, contact_id, version, payload)
            return web.json_response({"contact": result})
        if payload:
            raise Rejected(400, "Недопустимые данные.")
        neuroday_contacts.delete_contact(workspace, account, contact_id, version)
        return web.json_response({"ok": True})

    async def workspace_preferences(request):
        account, _, _ = authenticate(request, mutation=True)
        if request.method == "POST":
            data = await body(request)
            saved = neuroday_preferences.save(workspace, account, data, request.cookies[COOKIE])
            prefs = neuroday_preferences.effective(saved, request.headers.get("X-Neuroday-Timezone",
                                                                               data.get("browserTimezone")))
        else:
            prefs = effective_preferences(request, account)
        return web.json_response(prefs)

    async def calendar_settings(request):
        account, _, _ = authenticate(request, mutation=request.method == "POST")
        if request.method == "POST":
            payload = await body(request)
            if set(payload) != {"region"} or not isinstance(payload["region"], str):
                raise Rejected(400, "Укажите регион.")
            region = production_calendar.preference(workspace, account, payload["region"])
        else:
            region = production_calendar.preference(workspace, account)
        return web.json_response({"region": region, "regions": production_calendar.REGIONS})

    async def production_days(request):
        account, _, _ = authenticate(request)
        try:
            if len(request.query) != 2 or set(request.query) != {"start", "days"}:
                raise ValueError
            start = production_calendar.iso(request.query["start"])
            count = int(request.query["days"])
            if not 1 <= count <= 14:
                raise ValueError
            production_calendar.iso((start + timedelta(days=count - 1)).isoformat())
        except ValueError:
            raise Rejected(400, "Укажите дату начала и период от 1 до 14 дней.") from None
        region = production_calendar.preference(workspace, account)
        return web.json_response(calendar.range(start, count, region))

    def asset(name):
        async def handler(_):
            return web.FileResponse(ASSETS / name)
        return handler

    app.router.add_get("/", asset("neuroday.html" if neuroday else "index.html"))
    if neuroday:
        app.router.add_get("/entry.css", asset("entry.css"))
        app.router.add_get("/workday.css", asset("workday.css"))
        for skill in range(1, 20):
            app.router.add_get(f"/skills/{skill}.svg", asset(f"assets/skills/{skill}.svg"))
        app.router.add_get("/workflow.js", asset("workflow.js"))
        app.router.add_get("/voice.js", asset("voice.js"))
        app.router.add_get("/admin.js", asset("admin.js"))
        app.router.add_get("/admin.css", asset("admin.css"))
        app.router.add_get("/preferences.js", asset("preferences.js"))
        app.router.add_get("/contacts.js", asset("contacts.js"))
        app.router.add_get("/contacts.css", asset("contacts.css"))
        app.router.add_get("/api/contacts", contact_collection)
        app.router.add_post("/api/contacts", contact_collection)
        app.router.add_post(r"/api/contacts/{contact_id:" + ID_RE + "}/birthday-greeting", birthday_greeting)
        app.router.add_patch(r"/api/contacts/{contact_id:" + ID_RE + "}", contact_item)
        app.router.add_delete(r"/api/contacts/{contact_id:" + ID_RE + "}", contact_item)
        app.router.add_get("/api/preferences", workspace_preferences)
        app.router.add_post("/api/preferences", workspace_preferences)
        app.router.add_get("/production-calendar.js", asset("production-calendar.js"))
        app.router.add_get(CALLBACK, integration_callback, allow_head=False)
        app.router.add_get("/api/integrations", integration_list)
        app.router.add_post("/api/integrations/google-tasks/task", google_task_command)
        app.router.add_post("/api/integrations/{provider}/{action:connect|check|sync|disconnect}", integration_action)
        app.router.add_get("/api/production-calendar", production_days)
        app.router.add_get("/api/calendar-settings", calendar_settings)
        app.router.add_post("/api/calendar-settings", calendar_settings)
        if analytics_accounts:
            app.router.add_get("/api/admin/analytics", analytics_report)
        if admin_fixture_accounts:
            app.router.add_get("/api/fixture/admin/analytics", analytics_report)
        if tasks_fixture is not None:
            app.router.add_post("/api/fixture/google-tasks", fixture_tasks_action)
        if reminder_fixture_accounts:
            app.router.add_get("/api/fixture/reminders", fixture_reminders)
            app.router.add_post("/api/fixture/reminders", fixture_reminders)
        if speechkit is not None:
            app.router.add_post("/api/assistant/voice", speechkit_voice)
        if voice_fixture is not None:
            app.router.add_post("/api/fixture/voice", fixture_voice)
        if fixture_channels:
            app.router.add_get("/api/fixture/telegram-link", fixture_telegram_link)
            app.router.add_post("/api/fixture/telegram-link/{action:start|finish|disconnect}", fixture_telegram_link)
        if calendar_fixture is not None:
            app.router.add_post("/api/fixture/calendar/{action:refresh|create|update|invite|cancel}",
                                fixture_calendar_command)
        if telemost_fixture is not None:
            app.router.add_post("/api/fixture/calendar/{action:telemost}", fixture_calendar_command)
        if mymeet_fixture is not None:
            app.router.add_post("/api/fixture/mymeet/import", fixture_mymeet_import)
        app.router.add_get("/api/workspace", workflow_snapshot)
        app.router.add_get("/api/workspace/meeting_end", workflow_meeting_end)
        app.router.add_get("/api/workspace/google_calendar_event", google_calendar_event_details)
        app.router.add_post("/api/workspace/{action:meeting|move_meeting|cancel_meeting|create|edit|verify|delete|status}", workflow_command)
        for image_name in ("img.png", "imgWindowControl.svg", "imgWindowControl1.svg",
                           "imgWindowControl2.svg", "imgIconHome.svg", "imgIconCalendar.svg",
                           "imgIconCheck.svg", "imgIconDoc.svg", "imgIconMoney.svg",
                           "imgIconSettings.svg", "imgIconFile.svg", "imgIconSend.svg", "imgFrame.svg",
                           "task-edit.svg", "task-delete.svg", "contact-edit.svg", "contact-book.svg",
                           "dialog-send.svg", "dialog-mic.svg", "clock-sun.svg"):
            app.router.add_get(f"/workday/{image_name}", asset(f"assets/workday/{image_name}"))
        app.router.add_get("/api/workday", workday)
        app.router.add_get("/entry.js", asset("entry.js"))
        app.router.add_get("/assistant-portrait.png", asset("assets/assistant-portrait.png"))
        if deliver_code is not None:
            app.router.add_post("/api/email/code", otp_start)
            app.router.add_post("/api/email/verify", otp_verify)
        app.router.add_post("/api/assistant", save_assistant)
        app.router.add_post("/api/assistant/command", assistant_command)
        app.router.add_get("/assistant-female.png", asset("assets/assistant-female.png"))
        app.router.add_get("/assistant-male.png", asset("assets/assistant-male.png"))
    app.router.add_get("/app.css", asset("app.css"))
    app.router.add_get("/app.js", asset("app.js"))
    app.router.add_get("/api/session", session)
    if not private_preview:
        app.router.add_post("/api/link/start", start)
        app.router.add_post("/api/link/finish", finish)
    modes = "login" if private_preview else "register|login"
    app.router.add_post(f"/api/email/{{mode:{modes}}}", email)
    app.router.add_get("/api/{table:tasks|schedule}", items)
    app.router.add_patch(f"/api/{{table:tasks|schedule}}/{{id:{ID_RE}}}", edit)
    app.router.add_get("/api/export", export)
    app.router.add_post("/api/logout", logout)
    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "serve", "telegram", "preview-account", "google-tasks-fixture"):
        command = commands.add_parser(name)
        command.add_argument("--db", required=True)
        if name == "init":
            command.add_argument("--allow-fixtures", action="store_true")
        if name == "serve":
            command.add_argument("--cert", required=True)
            command.add_argument("--key", required=True)
            command.add_argument("--port", type=int, default=8443)
            entry = command.add_mutually_exclusive_group()
            entry.add_argument("--test-mailbox", type=Path)
            entry.add_argument("--preview-origin")
            command.add_argument("--synthetic-workflows", action="store_true")
        if name == "preview-account":
            command.add_argument("--email", required=True)
        if name == "google-tasks-fixture":
            command.add_argument("--actor", type=int, required=True, choices=[1, 2])
            command.add_argument("--fixture", type=Path, required=True)
        if name == "telegram":
            command.add_argument("--actor", type=int, required=True, choices=[1, 2])
            command.add_argument("--text", required=True)
    args = parser.parse_args()
    workspace = Workspace(args.db)
    if args.command == "init":
        workspace.initialize(allow_fixtures=args.allow_fixtures)
    elif args.command == "preview-account":
        from getpass import getpass

        try:
            workspace.require_private_preview()
        except Rejected as exc:
            parser.exit(1, str(exc) + "\n")
        password = getpass("Preview password: ")
        if len(password) < 20 or password != getpass("Confirm preview password: "):
            parser.error("Use a unique password of at least 20 characters.")
        workspace.prepare_email_auth()
        try:
            token = workspace.email_auth(args.email, password, register=True)
            workspace.logout(token)
        except Rejected as exc:
            parser.exit(1, str(exc) + "\n")
    elif args.command == "google-tasks-fixture":
        try:
            workspace.require_fixture_writes()
            with args.fixture.open("rb") as source:
                raw = source.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError
            fixture = json.loads(raw)
            if (not isinstance(fixture, dict) or set(fixture) != {"data_class", "subject", "items"}
                    or fixture["data_class"] != "synthetic" or not isinstance(fixture["items"], list)
                    or not isinstance(fixture["subject"], str) or not fixture["subject"].startswith("synthetic-")):
                raise ValueError
            demo_workflows.prepare(workspace)
            neuroday_google_tasks.prepare(workspace)
            print(json.dumps(neuroday_google_tasks.project(workspace, args.actor, fixture["subject"], fixture["items"])))
        except Rejected as exc:
            parser.exit(1, str(exc) + "\n")
        except (OSError, ValueError, RecursionError):
            parser.exit(1, "Не удалось импортировать синтетический fixture Google Tasks.\n")
    elif args.command == "telegram":
        try:
            workspace.require_fixture_writes()
            print(asyncio.run(demo_telegram(workspace, args.actor, args.text)))
        except Rejected as exc:
            parser.exit(1, str(exc) + "\n")
        except (OSError, ValueError):
            parser.exit(1, "Команда требует отдельную SQLite, созданную с --allow-fixtures.\n")
    else:
        with workspace.connect():
            pass
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(args.cert, args.key)
        deliver = None
        if args.test_mailbox:
            mailbox = args.test_mailbox.resolve(strict=True)
            if not mailbox.is_dir() or mailbox.stat().st_mode & 0o077:
                parser.error("--test-mailbox must be an existing private directory (0700)")

            def deliver(email, code):
                with tempfile.NamedTemporaryFile(mode="w", dir=mailbox, suffix=".txt",
                                                 prefix=email + "-", delete=False) as message:
                    message.write(code + "\n")

        origin = args.preview_origin or f"https://127.0.0.1:{args.port}"
        if args.preview_origin and not re.fullmatch(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)+", origin, re.ASCII):
            parser.error("--preview-origin requires a lowercase HTTPS hostname.")
        fixtures = {}
        if args.synthetic_workflows:
            if not args.test_mailbox or not workspace.fixture_writes_enabled():
                parser.error("--synthetic-workflows requires a marked SQLite and --test-mailbox")
            calendar = SyntheticCalendarTransport(subject="synthetic-calendar-owner", calendar_id="synthetic-primary")
            tasks = neuroday_tasks_sync.SyntheticTasksTransport(lists=[
                {"id": "synthetic-inbox", "title": "Входящие задачи"},
                {"id": "synthetic-work", "title": "Рабочий список"},
            ])
            fixtures = {
                "calendar_fixture": {1: OwnedCalendar(calendar, subject="synthetic-calendar-owner",
                                                       calendar_id="synthetic-primary", include_received=True)},
                "tasks_fixture": {1: ("synthetic-tasks-owner", tasks)},
                "reminder_fixture_accounts": (1,),
            }
        web.run_app(create_app(workspace, origin, deliver_code=deliver,
                               private_preview=bool(args.preview_origin), **fixtures),
                    host="127.0.0.1", port=args.port, ssl_context=context, access_log=None)


if __name__ == "__main__":
    main()
