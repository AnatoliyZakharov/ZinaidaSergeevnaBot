"""Browser regression of Neuroday Web on synthetic data. No external calls.

Every scenario starts its own local stand with a new fixture database.
python -m staging.check_browser [scenario ...]; NEURODAY_BROWSER_CHANNEL=chrome uses the installed Chrome."""
import faulthandler
import os
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime, timedelta, timezone
import urllib.error
import urllib.request
from pathlib import Path

if not __debug__:
    sys.exit("The scenarios check with assert: run without -O and PYTHONOPTIMIZE.")

from playwright.sync_api import expect, sync_playwright  # noqa: E402

from staging import supervise  # noqa: E402

LIMIT = 300  # seconds for all scenarios together
WORKER = "--worker"


def capture_timezone(page, name, selector=None):
    output = os.environ.get("NEURODAY_TIMEZONE_SCREENSHOTS")
    if not output:
        return
    path = Path(output)
    path.mkdir(parents=True, exist_ok=True)
    if selector:
        page.locator(selector).scroll_into_view_if_needed()
    page.screenshot(path=path / (name + ".png"), animations="disabled")


def check_regional_timezone(page):
    protocol = page.context.new_cdp_session(page)
    mode = page.locator("#regional-mode")
    status = page.locator("#regional-clock-status")
    zone = page.locator("#regional-zone")
    clocks = page.locator("#regional-clock-list")
    def device(name):
        protocol.send("Emulation.setTimezoneOverride", {"timezoneId": name})
        page.evaluate("window.dispatchEvent(new Event('focus'))")
    try:
        device("Europe/Moscow")
        expect(mode).to_have_text("Автоматически")
        expect(zone).to_have_text("Расписание: UTC+3")
        expect(clocks.locator('button[aria-pressed="true"]')).to_have_count(2)
        capture_timezone(page, "01-auto-moscow-murmansk")
        for city, offset in (("Саратов", "UTC+4"), ("Норильск", "UTC+7"),
                             ("Чукотка", "UTC+12"), ("Березники", "UTC+5"),
                             ("Москва", "UTC+3"), ("Мурманск", "UTC+3")):
            clocks.get_by_role("button", name="Выбрать часовой пояс: " + city).click()
            expect(mode).to_have_text("Вручную")
            expect(zone).to_have_text("Расписание: " + offset)
            if city == "Норильск":
                capture_timezone(page, "02-manual-norilsk", ".regional-clocks")
        device("Europe/Paris")
        expect(zone).to_have_text("Расписание: UTC+3")
        mode.click()
        capture_timezone(page, "03-mode-menu", ".regional-clocks")
        page.get_by_role("button", name="Автоматически", exact=True).click()
        expect(mode).to_have_text("Автоматически")
        expect(status).to_contain_text("по настройкам устройства")
        expect(clocks.locator('button[aria-pressed="true"]')).to_have_count(0)
        capture_timezone(page, "04-outside-list-paris", ".regional-clocks")
        device("Europe/Saratov")
        expect(zone).to_have_text("Расписание: UTC+4")
        expect(status).to_contain_text("Пояс устройства изменился")
        capture_timezone(page, "05-device-changed", ".regional-clocks")
        if os.environ.get("NEURODAY_TIMEZONE_SCREENSHOTS"):
            page.set_viewport_size({"width": 390, "height": 844})
            capture_timezone(page, "06-mobile", ".regional-clocks")
            page.set_viewport_size({"width": 1648, "height": 928})
    finally:
        device("")
        protocol.detach()


def check_space_filters(page, origin):
    session = page.request.get(origin + "/api/session").json()
    headers = {"Origin": origin, "X-CSRF-Token": session["csrf"]}
    instant = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
    for category in ("work", "personal"):
        title = "Filter " + category
        assert page.request.post(origin + "/api/workspace/create", headers=headers, data={
            "title": title, "visibility": category, "due": instant.date().isoformat(),
        }).status == 200
        assert page.request.post(origin + "/api/workspace/meeting", headers=headers, data={
            "title": "Meeting " + category, "visibility": category,
            "starts_at": instant.isoformat(timespec="minutes"),
            "ends_at": (instant + timedelta(hours=1)).isoformat(timespec="minutes"),
        }).status == 200
    original = page.request.get(origin + "/api/workspace").json()
    work = page.get_by_role("checkbox", name="Рабочее", exact=True)
    personal = page.get_by_role("checkbox", name="Личное", exact=True)
    page.locator("#home-tab").click()
    expect(page.get_by_role("table", name="Расписание дня").get_by_role("columnheader")).to_have_text(
        ["Время", "Длительность", "Название", "Организатор"])
    expect(page.get_by_role("table", name="Мои задачи").get_by_role("columnheader")).to_have_text(
        ["Статус", "Задача", "Поручитель"])
    expect(page.get_by_role("row").filter(has_text="Meeting work")).to_contain_text("1 ч")
    expect(work).to_be_checked()
    expect(personal).to_be_checked()
    for section, container, kind in (("home", "#day-tasks", "Filter"),
                                     ("schedule", "#calendar-grid", "Meeting"),
                                     ("tasks", "#task-groups", "Filter")):
        page.locator(f"#{section}-tab").click()
        listing = page.locator(container)
        for work_on, personal_on in ((True, True), (True, False), (False, True), (False, False)):
            work.set_checked(work_on)
            personal.set_checked(personal_on)
            for label, enabled in (("work", work_on), ("personal", personal_on)):
                task = listing.get_by_text(f"{kind} {label}", exact=True)
                if enabled:
                    expect(task).to_be_visible()
                else:
                    expect(task).to_have_count(0)
        work.check()
        personal.check()
    page.locator("#task-filters summary").click()
    page.locator("#task-grouping").select_option("source")
    assert not page.locator("#task-filters").evaluate("(node) => node.open")
    expect(page.locator("#task-grouping-label")).to_have_text("Группировка: по источнику")
    group = page.locator("#task-groups").get_by_role("button", name="Neuroday", exact=True)
    group.click()
    expect(group).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#task-groups").get_by_text("Filter personal", exact=True)).to_be_hidden()
    group.click()
    expect(page.locator("#task-groups").get_by_text("Filter personal", exact=True)).to_be_visible()
    page.locator("#task-filters summary").click()
    page.locator("#task-source").select_option("MYmeet")
    expect(page.locator("#task-groups").get_by_text("Filter personal", exact=True)).to_have_count(0)
    page.locator("#task-source").select_option("")
    page.locator("#task-grouping").select_option("due")
    expect(page.locator("#task-grouping-label")).to_have_text("По срокам")
    page.locator("#task-search").fill("Filter personal")
    expect(page.locator("#task-groups").get_by_text("Filter work", exact=True)).to_have_count(0)
    expect(page.locator("#task-groups").get_by_text("Filter personal", exact=True)).to_be_visible()
    page.locator("#task-search").fill("")
    assert page.request.get(origin + "/api/workspace").json() == original


def check_integrations(page, origin):
    page.locator("#integrations-tab").click()
    expect(page.locator("#workspace-heading")).to_have_text("Интеграции")
    view = page.locator("#integrations-view")
    expect(view.get_by_role("heading")).to_have_text(
        ["Google Calendar", "Google Tasks", "MYmeet"])
    expect(view.locator(".integration-card")).to_have_count(3)
    buttons = view.locator('button[data-action="connect"]:disabled')
    expect(buttons).to_have_count(3)
    expect(view.get_by_text("Доступ подтверждён", exact=True)).to_have_count(0)
    expect(view.get_by_text("Синхронизация выключена.")).to_have_count(2)
    expect(page.locator("#workspace-filters")).to_be_hidden()

    page.goto(origin + "/?section=integrations&google=failed")
    expect(page.locator("#workspace-heading")).to_have_text("Интеграции")
    expect(page.locator("#notice")).to_have_text("Ошибка подключения Google. Попробуйте ещё раз.")
    assert "google=" not in page.url
    page.goto(origin + "/?section=integrations&google=mismatch")
    expect(page.locator("#notice")).to_contain_text("Выберите тот же аккаунт Google")
    assert "google=" not in page.url

    calendar_status = "connected"
    stale_session = False
    expected_csrf = page.request.get(origin + "/api/session").json()["csrf"]
    status_path = "**/api/integrations"
    check_path = "**/api/integrations/google-calendar/check"
    private_marker = "fixture-private-provider-response"

    def integration_status(route):
        assert route.request.headers["x-csrf-token"] == expected_csrf
        if stale_session:
            route.fulfill(status=401, json={"error": private_marker})
            return
        route.fulfill(json={"integrations": [
            {"id": "google-calendar", "status": calendar_status, "lastChecked": "2026-12-03T12:00:00Z"},
            {"id": "google-tasks", "status": "disconnected"},
            {"id": "mymeet", "status": "not_configured"},
        ]})

    def revoke_access(route):
        nonlocal calendar_status
        calendar_status = "reauth_required"
        route.fulfill(status=409, json={"error": private_marker})

    page.route(status_path, integration_status)
    page.route(check_path, revoke_access)
    try:
        page.locator("#home-tab").click()
        page.locator("#integrations-tab").click()
        calendar = view.get_by_role("article", name="Google Calendar", exact=True)
        tasks = view.get_by_role("article", name="Google Tasks", exact=True)
        expect(calendar.get_by_text("Доступ подтверждён", exact=True)).to_be_visible()
        expect(calendar.get_by_text("Последняя проверка:")).to_be_visible()
        expect(tasks.get_by_text("Не подключена", exact=True)).to_be_visible()
        calendar.get_by_role("button", name="Проверить доступ Google Calendar").click()
        expect(calendar.get_by_text("Требуется повторная авторизация", exact=True)).to_be_visible()
        expect(calendar.get_by_text("Ошибка проверки доступа. Попробуйте ещё раз.")).to_be_visible()
        expect(page.get_by_text(private_marker)).to_have_count(0)
        expect(calendar.get_by_role("button", name="Подключить заново Google Calendar")).to_be_visible()

        stale_session = True
        page.locator("#home-tab").click()
        page.locator("#integrations-tab").click()
        # The page starts again: with the real session it opens the first section.
        expect(page.locator("#notice")).to_contain_text("Прежняя сессия завершена")
        expect(page.locator("#workspace-heading")).to_have_text("Мой день")
        expect(page.get_by_text(private_marker)).to_have_count(0)
    finally:
        page.unroute(status_path)
        page.unroute(check_path)

    page.goto(origin)
    expect(view).to_be_hidden()
    expect(page.locator("#workspace-heading")).to_have_text("Мой день")


def check_production_calendar(page, origin):
    page.locator("#settings-tab").click()
    expect(page.locator("#calendar-region")).to_have_count(0)
    expect(page.get_by_role("link", name="Скачать данные JSON")).to_have_count(0)
    assert page.request.get(origin + "/api/calendar-settings").json()["region"] == "Россия — федеральный календарь"
    csrf = page.request.get(origin + "/api/session").json()["csrf"]
    saved = page.request.post(origin + "/api/calendar-settings",
                              headers={"Origin": origin, "X-CSRF-Token": csrf},
                              data={"region": "Саратовская область"})
    assert saved.ok and saved.json()["region"] == "Саратовская область"
    query = origin + "/api/production-calendar?start=2026-04-21&days=1"
    assert page.request.get(query).json()["days"][0]["label"] == "Радоница"
    assert page.request.get(origin + "/api/production-calendar?start=2026-12-31&days=2").json()["days"][1]["date"] == "2027-01-01"
    assert page.request.get(origin + "/api/production-calendar?start=invalid&days=500").status == 400
    assert page.request.post(origin + "/api/calendar-settings",
                             headers={"Origin": origin}, data={"region": "Москва"}).status == 403

    page.clock.set_fixed_time(datetime(2026, 4, 21, 12))
    page.locator("#home-tab").click()
    expect(page.locator("#production-today")).to_have_text("Радоница")
    page.locator("#schedule-tab").click()
    page.locator("#calendar-today").click()
    holiday = page.locator('[data-production-date="2026-04-21"]')
    expect(holiday.get_by_text("Радоница")).to_be_visible()
    holiday_column = holiday.locator("..")
    expect(holiday_column).to_have_css("background-color", "rgb(251, 238, 240)")
    expect(holiday_column).to_have_css("background-image", re.compile("gradient"))
    work_column = page.locator('[data-production-date="2026-04-22"]').locator("..")
    expect(work_column).to_have_css("background-color", "rgba(0, 0, 0, 0)")
    page.locator("#space-work").uncheck()
    page.locator("#space-personal").uncheck()
    expect(holiday.get_by_text("Радоница")).to_be_visible()

    # The page reloads itself after the answer: the next goto must not meet that navigation.
    with page.expect_event("load"), page.expect_response(
            lambda response: response.url.endswith("/api/logout")) as logout:
        page.locator("#logout").click()
    assert logout.value.status == 200
    assert page.request.get(query).status == 401

    page.goto(origin + "/?section=integrations&google=failed")
    expect(page.locator("#notice")).to_have_text("Войдите в Neuroday и начните подключение Google заново.")
    assert "google=" not in page.url


def check_assistant_dialog(page, origin):
    page.locator("#home-tab").click()
    expect(page.get_by_text("Требует внимания", exact=True)).to_have_count(0)
    command = page.locator("#assistant-command")
    log = page.locator("#assistant-dialog-log")
    command.fill("Добавь задачу: Проверка диалога")
    command.press("Enter")
    expect(log).to_contain_text("Задача добавлена.")
    expect(page.locator("#day-tasks")).to_contain_text("Проверка диалога")
    command.fill("Отправь приглашение")
    command.press("Enter")
    expect(log).to_contain_text("Команда не выполнена.")
    csrf = page.request.get(origin + "/api/session").json()["csrf"]
    request_id = "00000000-0000-4000-8000-000000000001"
    data = {"command": "Создай задачу: Повтор команды", "requestId": request_id}
    endpoint = origin + "/api/assistant/command"
    forbidden = page.request.post(endpoint, headers={"Origin": origin}, data=data)
    assert forbidden.status == 403
    headers = {"Origin": origin, "X-CSRF-Token": csrf}
    first = page.request.post(endpoint, headers=headers, data=data)
    second = page.request.post(endpoint, headers=headers, data=data)
    assert first.status == second.status == 200 and first.json() == second.json()


def check_fixture_interfaces(page, origin):
    speak = page.locator("#assistant-speak")
    expect(speak).to_be_disabled()
    expect(page.locator("#analytics-tab")).to_be_hidden()
    page.evaluate("""() => {
      Object.defineProperty(navigator.mediaDevices, 'getUserMedia', { value: async () => ({
        getTracks: () => [{ stop: () => { window.fixtureMicrophoneReleased = true; } }]
      })});
      window.MediaRecorder = class extends EventTarget {
        static isTypeSupported(type) { return type === "audio/mp4"; }
        start() { this.state = 'recording'; }
        stop() {
          this.state = 'inactive';
          this.dispatchEvent(Object.assign(new Event('dataavailable'), {data: new Blob(['fixture'])}));
          this.dispatchEvent(new Event('stop'));
        }
      };
      configureVoice({linked: true, voiceFixture: true});
    }""")
    voice = "**/api/fixture/voice"
    analytics = "**/api/fixture/admin/analytics?days=*"
    csrf = page.request.get(origin + "/api/session").json()["csrf"]
    def transcribe(route):
        assert route.request.headers["x-csrf-token"] == csrf
        assert route.request.headers["content-type"] == "audio/mp4"
        assert route.request.post_data == "fixture"
        route.fulfill(json={"transcript": "Добавь задачу: Голосовой черновик"})
    page.route(voice, transcribe)
    speak.click()
    expect(speak).to_have_text("Остановить")
    speak.click()
    expect(page.locator("#assistant-command")).to_have_value("Добавь задачу: Голосовой черновик")
    assert page.evaluate("window.fixtureMicrophoneReleased")
    expect(page.locator("#day-tasks")).not_to_contain_text("Голосовой черновик")
    page.locator("#assistant-command").fill("")
    page.unroute(voice)
    page.evaluate("configureVoice({linked: true})")

    def aggregates(route):
        assert route.request.headers["x-csrf-token"] == csrf
        days = int(route.request.url.rsplit("=", 1)[1])
        route.fulfill(json={"days": days, "registeredAccounts": 3, "activeAccounts": days,
                            "firstValue": 1, "features": {"tasks_used": 1, "calendar_used": 0}})
    page.route(analytics, aggregates)
    page.evaluate("byId('analytics-tab').hidden = false")
    page.locator("#analytics-tab").click()
    panel = page.locator("#admin-view")
    expect(panel.get_by_text("Активные пользователи", exact=True)).to_be_visible()
    expect(panel.locator(".admin-kpis dd").nth(1)).to_have_text("7")
    panel.get_by_role("combobox").select_option("30")
    expect(panel.locator(".admin-kpis dd").nth(1)).to_have_text("30")
    page.locator("#home-tab").click()
    page.unroute(analytics)
    page.evaluate("byId('analytics-tab').hidden = true; clearAdminAnalytics()")


def check_workspace_tools(page, origin):
    page.locator("#home-tab").click()
    navigation = page.locator("#workspace-navigation")
    toggle = page.locator("#toggle-workspace-nav")
    expect(toggle).to_have_accessible_name("Свернуть меню")
    expect(toggle).to_have_text("")
    assert toggle.bounding_box()["width"] <= 44

    clocks = page.locator(".workspace-assistant #regional-clock-list")
    expect(clocks.locator("dd")).to_have_count(6)
    expect(navigation.locator("#regional-clock-list")).to_have_count(0)
    expect(clocks.locator("time").first).to_have_text(re.compile(r"^\d{2}:\d{2}$"))
    page.evaluate("renderRegionalClocks(new Date('2026-12-06T09:00:00Z'))")
    expect(clocks.get_by_role("img", name="День")).to_have_count(5)
    expect(clocks.get_by_role("img", name="Ночь")).to_have_count(1)
    expect(clocks.locator("dd").nth(4).get_by_role("img", name="Ночь")).to_be_visible()
    assert clocks.get_by_role("img", name="День").first.evaluate("img => img.complete && img.naturalWidth > 0")
    assistant = page.locator(".workspace-assistant").bounding_box()
    central = page.locator(".workspace-main").bounding_box()
    toggle.press("Enter")
    expect(navigation).to_be_hidden()
    expect(toggle).to_have_accessible_name("Показать меню")
    expect(page.locator("#notice")).to_be_hidden()
    expect(clocks).to_be_visible()
    assert page.locator(".workspace-assistant").bounding_box()["width"] == assistant["width"]
    assert page.locator(".workspace-main").bounding_box()["width"] > central["width"]
    page.reload()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.press("Enter")
    expect(navigation).to_be_visible()
    expect(page.locator("#notice")).to_be_hidden()

    page.locator("#settings-tab").click()
    form = page.locator("#preferences-form")
    expect(form.locator('[name="workStart"]')).to_have_value("09:00")
    help_link = page.locator("#settings-view").get_by_role("link", name="Что умеет Зиночка")
    help_link.press("Enter")
    help_dialog = page.get_by_role("dialog", name="Что умеет Зиночка")
    expect(help_dialog).to_be_visible()
    cards = help_dialog.locator(".skill-card")
    expect(cards).to_have_count(19)
    expect(cards.first.locator("h4")).to_have_text("Автоматическое добавление Телемоста")
    expect(cards.last.locator("h4")).to_have_text("Персональная память")
    expect(help_dialog.locator(".skill-card img")).to_have_count(19)
    wait_until(page, "[...document.querySelectorAll('.skill-card img')].every(image => image.complete)")
    assert all(card["loaded"] and card["width"] == 28 for card in help_dialog.locator(".skill-card img").evaluate_all(
        """images => images.map(image => ({loaded: image.complete && image.naturalWidth > 0,
                                         width: image.getBoundingClientRect().width}))"""
    ))
    old_viewport = page.viewport_size
    page.set_viewport_size({"width": 390, "height": 844})
    assert help_dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
    page.set_viewport_size(old_viewport)

    help_dialog.press("Escape")
    expect(help_link).to_be_focused()
    form.get_by_text("Профиль и часовой пояс", exact=True).click()
    form.locator('[name="timezoneMode"]').select_option("manual")
    form.locator('[name="timezone"]').select_option("Asia/Anadyr")
    expect(form.locator("#profile-timezone")).to_contain_text("Asia/Anadyr")
    form.locator('[name="workStart"]').fill("08:30")
    form.get_by_role("button", name="Сохранить").click()
    expect(form.locator("#profile-timezone")).to_contain_text("Часовой пояс: Asia/Anadyr")
    capture_timezone(page, "07-settings")
    expect(form.locator("#preferences-feedback")).to_have_text("Настройки сохранены.")
    csrf = page.request.get(origin + "/api/session").json()["csrf"]
    headers = {"Origin": origin, "X-CSRF-Token": csrf}
    value = page.request.post(origin + "/api/preferences", headers=headers,
                              data={"browserTimezone": "Europe/Moscow"}).json()
    assert value["timezone"] == "Asia/Anadyr"
    form.locator('[name="timezoneMode"]').select_option("auto")
    expect(page.locator("#regional-mode")).to_have_text("Автоматически")

    page.locator("#contacts-tab").click()
    contacts = page.locator("#contacts-view")
    contacts.get_by_role("button", name="Добавить контакт").click()
    contacts.locator('input[name="first_name"]').fill("Тест")
    contacts.locator('input[name="last_name"]').fill("Контакт")
    contacts.locator('input[name="email"]').fill("contact@example.test")
    birthday_day, birthday_month = page.evaluate("() => [new Date().getDate(), new Date().getMonth() + 1]")
    contacts.locator('input[name="birth_day"]').fill(str(birthday_day))
    contacts.locator('input[name="birth_month"]').fill(str(birthday_month))
    contacts.locator('input[name="category"][value="work"]').check()

    contacts.get_by_role("button", name="Сохранить контакт").click()
    expect(contacts.get_by_text("contact@example.test", exact=True)).to_be_visible()
    page.locator("#home-tab").click()
    mark = page.get_by_role("checkbox", name="Поздравили: Тест Контакт")
    mark.check()
    expect(mark).to_be_enabled()
    page.locator("#schedule-tab").click()
    birthday = page.get_by_role("button", name="День рождения: Тест Контакт")
    birthday.click()
    expect(page.locator("#birthday-dialog")).to_be_visible()
    page.locator("#birthday-dialog").get_by_role("button", name="Закрыть").click()
    page.locator("#show-birthdays").uncheck()
    expect(birthday).to_have_count(0)
    page.locator("#show-birthdays").check()
    page.locator("#home-tab").click()
    expect(mark).to_be_checked()
    page.locator("#contacts-tab").click()
    contacts.get_by_role("searchbox").fill("no-such-contact")
    expect(contacts.get_by_text("Контакты не найдены", exact=True)).to_be_visible()
    contacts.get_by_role("searchbox").fill("Контакт")
    expect(contacts.get_by_text("contact@example.test", exact=True)).to_be_visible()


def check_large_day_on_mobile(page, origin):
    page.locator("#home-tab").click()
    response = page.request.get(origin + "/api/workspace")
    assert response.ok
    data = response.json()
    start = datetime.now().replace(hour=9, minute=0, second=0, microsecond=0)
    data["schedule"] = [
        {"id": 1000 + index, "starts_at": (start + timedelta(minutes=30 * index)).isoformat(),
         "title": f"Встреча нагрузки {index + 1}", "visibility": "personal"}
        for index in range(12)
    ]
    data["tasks"] = [
        {"id": 2000 + index, "title": f"Задача нагрузки {index + 1}", "visibility": "personal",
         "status": "В работе"}
        for index in range(20)
    ]
    page.route("**/api/workspace", lambda route: route.fulfill(json=data))
    try:
        page.set_viewport_size({"width": 1648, "height": 928})
        page.reload()
        expect(page.locator("#day-events tr")).to_have_count(12)
        composer = page.locator("#assistant-command")
        expect(composer).to_be_in_viewport()
        page.set_viewport_size({"width": 390, "height": 844})
        events = page.locator("#day-events")
        tasks = page.locator("#day-tasks")
        expect(events.locator("tr")).to_have_count(12)
        expect(tasks.locator("tr")).to_have_count(20)
        assert events.evaluate("el => el.scrollHeight <= el.clientHeight + 1")
        assert page.locator("#day-task-scroll").evaluate("el => el.scrollHeight > el.clientHeight")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    finally:
        page.unroute("**/api/workspace")
        page.set_viewport_size({"width": 1648, "height": 928})


def bounding_boxes(page, locators):
    """The calendar may be redrawn between two measurements: measure again, but not forever."""
    for _ in range(50):
        boxes = [locator.bounding_box() for locator in locators]
        if all(boxes):
            return boxes
        page.wait_for_timeout(100)
    raise AssertionError("elements have no size")


def check_google_calendar_projection(page, origin):
    workspace = page.request.get(origin + "/api/workspace").json()
    native = {"source": "Google Calendar", "visibility": "work", "read_only": True}
    meeting = {**native, "id": "google-calendar:meeting", "title": "Синтетическая встреча Google",
               "starts_at": "2026-12-09T18:00", "ends_at": "2026-12-09T19:00",
               "canonical_start": "2026-12-09T14:00:00+00:00",
               "canonical_end": "2026-12-09T15:00:00+00:00",
               "organizer": "Организатор Google", "attendees": "Синтетический участник",
               "join_url": "https://telemost.yandex.ru/j/342"}
    all_day = {**native, "id": "google-calendar:all-day", "title": "Событие на весь день Google",
               "starts_at": "2026-12-08T00:00", "ends_at": "2026-12-10T00:00",
               "canonical_start": "2026-12-08", "canonical_end": "2026-12-10", "all_day": True,
               "join_url": "javascript:alert(1)"}
    following = {**meeting, "id": "google-calendar:following", "title": "X" * 160,
                 "starts_at": "2026-12-09T19:00", "ends_at": "2026-12-09T19:30",
                 "canonical_start": "2026-12-09T15:00:00+00:00",
                 "canonical_end": "2026-12-09T15:30:00+00:00"}
    overlapping = {**following, "id": "google-calendar:overlap", "title": "Пересечение",
                   "starts_at": "2026-12-09T19:07", "ends_at": "2026-12-09T19:22"}
    path = "**/api/workspace"
    page.route(path, lambda route: route.fulfill(json={**workspace, "calendarTimezone": "Europe/Saratov",
                                                           "schedule": [all_day, meeting, following, overlapping]}))
    page.clock.set_fixed_time(datetime(2026, 12, 9, 12, tzinfo=timezone.utc))
    try:
        # Calendar wall time cannot be reparsed in the device timezone at a DST gap.
        protocol = page.context.new_cdp_session(page)
        protocol.send("Emulation.setTimezoneOverride", {"timezoneId": "America/Los_Angeles"})
        try:
            assert page.evaluate("""() => meetingClock(
                {read_only: true, starts_at: "2026-03-08T02:30"}, calendarHour)""") == "02:30"
        finally:
            protocol.send("Emulation.setTimezoneOverride", {"timezoneId": ""})
            protocol.detach()
        page.locator("#home-tab").click()
        day = page.get_by_role("table", name="Расписание дня")
        expect(day.get_by_role("row").filter(has_text=meeting["title"])).to_contain_text("Организатор Google")
        expect(day.get_by_role("row").filter(has_text=all_day["title"])).to_contain_text("Весь день")
        expect(page.locator("#next-meeting").get_by_role("link", name="Подключиться")).to_have_attribute(
            "href", meeting["join_url"])
        capture_timezone(page, "08-my-day")
        capture_timezone(page, "09-next-meeting", ".assistant-next")

        page.locator("#schedule-tab").click()
        page.locator("#calendar-today").click()
        calendar = page.locator("#calendar-grid")
        expect(calendar.get_by_role("button", name=all_day["title"], exact=True)).to_have_count(2)
        cards = calendar.locator(".calendar-event")
        expect(cards).to_have_count(3)
        ordered = [calendar.get_by_role("button", name=re.compile(re.escape(item["title"])))
                   for item in (meeting, following, overlapping)]
        for locator, height in zip(ordered, (48, 24, 12)):
            expect(locator).to_have_css("height", re.compile(rf"^(?:{height-1}\.[0-9]+|{height}(?:\.[0-9]+)?)px$"))
        first, second, overlap = bounding_boxes(page, ordered)
        assert abs(first["height"] - 48) < 1 and abs(second["height"] - 24) < 1
        assert abs(first["y"] + first["height"] - second["y"]) < 1
        assert abs(overlap["y"] - second["y"] - 7 / 60 * 48) < 1 and abs(overlap["height"] - 12) < 1
        assert abs(second["width"] * 2 - first["width"]) < 1
        assert abs(second["x"] + second["width"] - overlap["x"]) < 1
        capture_timezone(page, "10-calendar")
        calendar.get_by_role("button", name=re.compile(meeting["title"])).click()
        dialog = page.locator("#workflow-dialog")
        expect(dialog.get_by_text("Синтетический участник")).to_be_visible()
        join = dialog.get_by_role("link", name="Подключиться")
        expect(join).to_have_attribute("href", meeting["join_url"])
        expect(join).to_have_attribute("rel", "noopener noreferrer")
        expect(dialog.get_by_role("button", name="Редактировать")).to_have_count(0)
        dialog.get_by_role("button", name="Закрыть").click()
        calendar.get_by_role("button", name=all_day["title"], exact=True).first.click()
        expect(dialog.get_by_role("link", name="Подключиться")).to_have_count(0)
        dialog.get_by_role("button", name="Закрыть").click()
        work = page.locator("#space-work")
        personal = page.locator("#space-personal")
        for work_on, personal_on in ((True, True), (True, False), (False, True), (False, False)):
            work.set_checked(work_on)
            personal.set_checked(personal_on)
            expect(calendar.get_by_role("button", name=re.compile(meeting["title"]))).to_have_count(int(work_on))
            assert page.evaluate("""() => ['space-work', 'space-personal']
                .map(id => localStorage.getItem('neuroday:show:' + id) !== 'false')""") == [work_on, personal_on]
        page.reload(wait_until="domcontentloaded")
        expect(work).not_to_be_checked()
        expect(personal).not_to_be_checked()
        work.check()
        personal.check()
    finally:
        page.unroute(path)
        page.clock.set_fixed_time(datetime.now(timezone.utc))


def sign_in(browser, origin, mailbox):
    page = browser.new_page(ignore_https_errors=True, viewport={"width": 1648, "height": 928})
    page.goto(origin)
    landing_help = page.locator("#landing").get_by_role("link", name="Что умеет Зиночка")
    expect(landing_help).to_have_count(0)
    page.get_by_role("button", name="Начать работу").click()
    email = "workflow-regression@neuroday.test"
    page.locator("#entry-email").fill(email)
    page.get_by_role("button", name="Получить код").click()
    expect(page.locator("#entry-code")).to_be_visible()
    page.locator("#entry-code").fill(next(mailbox.glob(email + "-*.txt")).read_text().strip())
    page.locator("#verify-code button[type=submit]").click()
    page.get_by_role("button", name="Выбрать внешность").click()
    page.get_by_role("button", name="Продолжить").click()
    page.get_by_role("button", name="Готово").click()
    expect(page.locator("#workspace-heading")).to_have_text("Мой день")
    expect(page.locator(".workspace-main").get_by_role("link", name="Что умеет Зиночка")).to_have_count(0)
    return page


def check_timezone_only(browser, origin, mailbox):
    page = sign_in(browser, origin, mailbox)
    check_regional_timezone(page)
    csrf = page.request.get(origin + "/api/session").json()["csrf"]
    headers = {"Origin": origin, "X-CSRF-Token": csrf, "X-Neuroday-Timezone": "Europe/Moscow"}
    before = page.request.get(origin + "/api/workspace", headers=headers).json()["schedule"]
    rejected = page.request.post(origin + "/api/workspace/meeting", headers=headers, data={
        "title": "Устаревший редактор", "starts_at": "2090-05-04T10:00", "ends_at": "2090-05-04T11:00",
        "displayTimezone": "Asia/Anadyr",
    })
    assert rejected.status == 409
    assert page.request.get(origin + "/api/workspace", headers=headers).json()["schedule"] == before


def check_integration_regressions(browser, origin, mailbox):
    check_integrations(sign_in(browser, origin, mailbox), origin)


def check(browser, origin, mailbox):
    page = sign_in(browser, origin, mailbox)
    check_workspace_tools(page, origin)
    check_assistant_dialog(page, origin)
    check_fixture_interfaces(page, origin)
    page.locator("#home-tab").click()
    check_space_filters(page, origin)
    page.locator("#tasks-tab").click()
    page.get_by_role("button", name="Требует верификации").click()
    page.get_by_role("button", name="Проверить").first.click()
    row = page.locator("#task-groups tr[data-editing]")
    row.get_by_role("textbox", name="Название задачи").fill("Аудит редактора")
    row.get_by_role("textbox", name="Поручитель").fill("Поручитель QA")
    page.set_viewport_size({"width": 390, "height": 844})
    verify_button = row.get_by_role("button", name="Подтвердить задачу")
    expect(verify_button).to_be_visible()
    bounds = verify_button.bounding_box()
    assert bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= 390
    row.get_by_role("checkbox", name="Подтверждаю отсутствие срока").check()
    row.get_by_role("button", name="Подтвердить задачу").click()
    expect(row).to_have_count(0)

    page.locator("#protocols-tab").click()
    expect(page.locator("#protocol-filters button").first).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.set_viewport_size({"width": 1648, "height": 928})
    expect(page.get_by_role("columnheader", name="Дата встречи")).to_have_count(0)
    expect(page.locator("#protocol-groups h3").filter(has_text=" · ")).to_have_count(3)
    block = page.locator("#protocol-groups tr").filter(has_text="Аудит редактора")
    expect(block.get_by_role("button", name="Удалить")).to_have_count(0)
    expect(block.locator("td").nth(2)).to_have_text("—")
    block.get_by_role("button", name="Редактировать").click()
    row = page.locator("#protocol-groups tr[data-editing]")
    title = row.get_by_role("textbox", name="Название задачи")
    assignee = row.get_by_role("textbox", name="Исполнитель")
    title.fill("Локальный черновик")
    assignee.fill("Исполнитель QA")

    snapshot = page.request.get(origin + "/api/workspace").json()
    item = next(task for task in snapshot["tasks"] if task["title"] == "Аудит редактора")
    csrf = page.request.get(origin + "/api/session").json()["csrf"]
    changed = page.request.post(origin + "/api/workspace/edit", headers={
        "Origin": origin, "X-CSRF-Token": csrf,
    }, data={"id": item["id"], "version": item["version"], "title": "Правка на сервере",
             "due": "2026-12-10", "assigner": "Поручитель QA"})
    assert changed.status == 200
    row.get_by_role("button", name="Сохранить").click()
    expect(row.get_by_text("Название задачи: Правка на сервере")).to_be_visible()
    expect(title).to_have_value("Локальный черновик")
    expect(assignee).to_have_value("Исполнитель QA")
    expect(row.get_by_role("button", name="Сохранить")).to_be_disabled()
    page.locator("#include-completed").check()
    expect(title).to_have_value("Локальный черновик")
    page.locator("#tasks-tab").click()
    page.locator("#protocols-tab").click()
    expect(title).to_have_value("Локальный черновик")
    row.get_by_role("button", name="Продолжить с актуальной версией").click()
    expect(row.locator('[name="due"]')).to_have_value("2026-12-10")
    page.route("**/api/workspace/edit", lambda route: route.abort())
    row.get_by_role("button", name="Сохранить").click()
    expect(row.get_by_role("status")).not_to_be_empty()
    expect(title).to_have_value("Локальный черновик")
    expect(assignee).to_have_value("Исполнитель QA")
    page.unroute("**/api/workspace/edit")
    row.get_by_role("button", name="Сохранить").click()
    expect(row).to_have_count(0)
    block = page.locator("#protocol-groups tr").filter(has_text="Локальный черновик")
    expect(block.locator("td").nth(2)).to_have_text("Исполнитель QA")
    expect(block.locator("td").nth(3)).to_have_text("10 декабря")
    page.locator("#tasks-tab").click()
    page.locator('[data-task-tab="all"]').click()
    block = page.locator("#task-groups tr").filter(has_text="Локальный черновик")
    expect(block.get_by_text("Поручитель QA")).to_be_visible()
    expect(block.get_by_role("button", name="Удалить")).to_be_visible()
    block.get_by_text("Локальный черновик").dblclick()
    row = page.locator("#task-groups tr[data-editing]")
    row.get_by_role("textbox", name="Название задачи").fill("Правка для отмены")
    row.get_by_role("button", name="Отмена").click()
    expect(block).to_be_visible()

    label = "Выполнено: Локальный черновик"
    with page.expect_response(lambda response: response.url.endswith("/api/workspace/status")) as done:
        block.get_by_role("checkbox", name=label).check()
    assert done.value.status == 200
    page.locator("#protocols-tab").click()
    checkbox = page.locator("#protocol-groups").get_by_role("checkbox", name=label)
    expect(checkbox).to_be_checked()
    with page.expect_response(lambda response: response.url.endswith("/api/workspace/status")) as reopened:
        checkbox.uncheck()
    assert reopened.value.status == 200
    expect(checkbox).not_to_be_checked()


def check_calendar_regressions(browser, origin, mailbox):
    page = sign_in(browser, origin, mailbox)
    check_large_day_on_mobile(page, origin)
    check_google_calendar_projection(page, origin)
    check_production_calendar(page, origin)


def check_assignments_ui(browser, origin, mailbox):
    page = sign_in(browser, origin, mailbox)
    page.locator("#assignments-tab").click()
    expect(page.locator("#workspace-heading")).to_have_text("Мои поручения")
    page.get_by_role("button", name="Добавить поручение").click()
    form = page.get_by_role("dialog", name="Новое поручение")
    form.get_by_label("Название").fill("Проверить поставку")
    form.get_by_label("Исполнитель").fill("Синтетический исполнитель")
    form.get_by_label("Срок исполнения").fill("2026-12-20")
    form.get_by_role("button", name="Сохранить").click()
    row = page.locator("#assignment-rows tr").filter(has_text="Проверить поставку")
    expect(row).to_contain_text("Синтетический исполнитель")
    row.get_by_role("button", name="Редактировать").click()
    form = page.get_by_role("dialog", name="Редактирование поручения")
    form.get_by_label("Исполнитель").fill("Новый исполнитель")
    form.get_by_role("button", name="Сохранить").click()
    expect(row).to_contain_text("Новый исполнитель")
    row.get_by_role("checkbox").check()
    expect(row).to_contain_text("Выполнено")
    page.reload()
    page.locator("#assignments-tab").click()
    expect(row).to_contain_text("Выполнено")
    expect(row).to_contain_text("Новый исполнитель")


def check_google_tasks_ui(browser, origin, mailbox):
    page = sign_in(browser, origin, mailbox)
    data = page.request.get(origin + "/api/workspace").json()
    data.update(googleTasksSync=True, googleTasksCreate=True,
                googleTaskLists=[{"id": "tasks", "title": "Синтетический список"},
                                 {"id": "empty", "title": "Пустой список"}])
    data["googleTaskCreateLists"] = data["googleTaskLists"]
    data["tasks"].append({
        "id": 1001, "version": 1, "title": "Синтетическая задача Google", "due": "2026-04-20",
        "status": "В работе", "source": "Google Tasks", "visibility": "personal",
        "googleTask": {"list_id": "tasks", "list_title": "Синтетический список",
                       "notes": "Описание Google", "editable": False},
    })
    data["tasks"].insert(0, {
        "id": 1003, "version": 1, "title": "Подзадача Google", "due": "",
        "status": "В работе", "source": "Google Tasks", "visibility": "personal",
        "googleTask": {"list_id": "tasks", "list_title": "Синтетический список",
                       "parent_id": 1001, "editable": False},
    })
    page.route("**/api/workspace", lambda route: route.fulfill(json=data))
    sent = []
    def create(route):
        sent.append(route.request.post_data_json)
        route.fulfill(json={"id": 1002, "replay": False})
    page.route("**/api/integrations/google-tasks/task", create)
    page.clock.set_fixed_time(datetime(2026, 4, 21, 12, tzinfo=timezone.utc))
    page.locator("#home-tab").click()
    expect(page.locator("#day-tasks")).to_contain_text("Синтетическая задача Google")
    page.locator("#tasks-tab").click()
    page.locator('[data-task-tab="all"]').click()
    row = page.get_by_role("row").filter(has_text="Синтетическая задача Google")
    expect(row.locator("xpath=following-sibling::tr[1]")).to_contain_text("Подзадача Google")
    page.locator("#task-filters summary").click()
    page.locator("#task-grouping").select_option("source")
    expect(row.locator("xpath=following-sibling::tr[1]")).to_contain_text("Подзадача Google")
    page.locator("#task-filters summary").click()
    page.locator("#task-search").fill("Подзадача Google")
    expect(row).to_have_count(0)
    expect(page.get_by_role("row").filter(has_text="Подзадача Google")).to_be_visible()
    page.locator("#task-search").clear()
    page.locator("#task-filters summary").click()
    expect(row).to_contain_text("Описание Google")
    expect(row.get_by_role("checkbox")).to_be_disabled()
    expect(row.get_by_role("button", name="Удалить")).to_have_count(0)
    page.locator("#task-filters summary").click()
    page.locator("#google-task-list").select_option("empty")
    expect(row).to_have_count(0)
    page.locator("#task-filters summary").click()
    page.locator("#google-task-list").select_option("tasks")
    expect(row).to_be_visible()
    page.set_viewport_size({"width": 390, "height": 844})
    page.get_by_role("button", name="Создать в Google Tasks", exact=True).click()
    form = page.get_by_role("dialog", name="Создание задачи в Google Tasks")
    form.locator('[name="listId"]').select_option("tasks")
    form.get_by_label("Название").fill("Тестовая задача")
    form.locator('[name="parentId"]').select_option("1001")
    form.get_by_role("button", name="Создать в Google Tasks").click()
    expect(form).to_be_hidden()
    assert len(sent) == 1 and sent[0]["parentId"] == 1001 and sent[0]["listId"] == "tasks"
    assert sent[0]["action"] == "create" and sent[0]["requestId"]


def check_meeting_editor(browser, origin, mailbox):
    page = sign_in(browser, origin, mailbox)
    page.clock.set_fixed_time(datetime(2090, 5, 4, 8, tzinfo=timezone.utc))
    page.locator("#schedule-tab").click()
    page.locator("#calendar-today").click()
    day = page.locator('.calendar-timeline[data-date="2090-05-04"]')
    day.click(position={"x": 12, "y": 126})
    modal = page.get_by_role("dialog")
    start = modal.locator('[name="starts_at"]')
    end = modal.locator('[name="ends_at"]')
    expect(start).to_have_value("2090-05-04T10:30")
    expect(end).to_have_value("2090-05-04T11:30")
    end.fill("2090-05-04T12:15")
    modal.get_by_role("combobox", name="Выбрать время: начало").select_option("23:45")
    expect(end).to_have_value("2090-05-05T00:45")
    start.fill("2090-05-04T11:07")
    expect(end).to_have_value("2090-05-04T12:07")
    modal.get_by_label("Название встречи").fill("Проверка перемещения")
    capture_timezone(page, "01-meeting-editor")
    modal.get_by_role("button", name="Сохранить").click()
    card = page.locator(".calendar-event").filter(has_text="Проверка перемещения")
    expect(card).to_have_count(1)

    next_day = page.locator('.calendar-timeline[data-date="2090-05-05"]')
    page.route("**/api/workspace/move_meeting", lambda route: route.fulfill(
        status=409, json={"error": "Встреча уже изменилась."}))
    card.drag_to(next_day, target_position={"x": 12, "y": 150})
    expect(page.locator("#notice")).to_contain_text("Не удалось переместить встречу")
    expect(day.locator(".calendar-event").filter(has_text="Проверка перемещения")).to_have_count(1)
    page.unroute("**/api/workspace/move_meeting")
    card.drag_to(next_day, target_position={"x": 12, "y": 150})
    moved = next_day.locator(".calendar-event").filter(has_text="Проверка перемещения")
    expect(moved).to_contain_text("11:00")
    capture_timezone(page, "02-meeting-moved")
    moved.click()
    expect(modal).to_contain_text("2090-05-05 12:00")
    modal.get_by_role("button", name="Отменить встречу", exact=True).click()
    capture_timezone(page, "03-meeting-cancel")
    modal.get_by_role("button", name="Подтвердить отмену").click()
    expect(card).to_have_count(0)
    page.locator("#cancelled-meetings summary").click()
    page.get_by_role("button", name=re.compile("Проверка перемещения")).click()
    expect(modal).to_contain_text("Встреча отменена")
    modal.get_by_role("button", name="Закрыть").click()

    page.set_viewport_size({"width": 390, "height": 844})
    page.locator("#create-meeting").click()
    expect(modal.get_by_role("combobox", name="Выбрать время: окончание")).to_be_visible()
    capture_timezone(page, "04-meeting-mobile")


def request_code(page, origin, mailbox, email):
    response = page.request.post(origin + "/api/email/code", headers={"Origin": origin}, data={"email": email})
    assert response.status == 200
    return {"email": email, "challenge": response.json()["challenge"],
            "code": next(mailbox.glob(email + "-*.txt")).read_text().strip()}


def wait_until(page, expression):
    """page.wait_for_function() polls with eval(), which the policy of the page forbids."""
    deadline = time.monotonic() + 10
    while not page.evaluate(expression):
        assert time.monotonic() < deadline, expression
        page.wait_for_timeout(50)


def check_session_change(browser, origin, mailbox):
    """The account changes in another tab: the open page must not keep or mix its data."""
    notice = "Прежняя сессия завершена"
    page = sign_in(browser, origin, mailbox)
    email = "workflow-regression"
    csrf = page.request.get(origin + "/api/session").json()["csrf"]
    assert page.request.post(origin + "/api/workspace/create", headers={"Origin": origin, "X-CSRF-Token": csrf},
                             data={"title": "Личное первого", "assignee": "Исполнитель первого"}).status == 200
    for number, leave in enumerate((
            lambda: page.locator("#tasks-tab").click(), lambda: page.locator("#contacts-tab").click(),
            lambda: page.locator("#logout").click())):
        page.locator("#assignments-tab").click()
        expect(page.locator("#workspace-heading")).to_have_text("Мои поручения")
        other = f"other{number}"
        # page.request shares cookies with the page, as a second tab of the same browser does.
        code = request_code(page, origin, mailbox, other + "@neuroday.test")
        assert page.request.post(origin + "/api/email/verify", headers={"Origin": origin}, data=code).status == 200
        expect(page.locator("#account-name")).to_have_text(email)
        leave()
        expect(page.locator("#account-name")).to_have_text(other)
        expect(page.locator("#notice")).to_contain_text(notice)
        assert "первого" not in page.locator("body").text_content()
        email = other
        page.get_by_role("button", name="Выбрать внешность").click()
        page.get_by_role("button", name="Продолжить").click()
        page.get_by_role("button", name="Готово").click()
        expect(page.locator("#workspace-heading")).to_have_text("Мой день")
    page.locator("#logout").click()
    expect(page.locator("#landing")).to_be_visible()
    expect(page.locator("#account")).to_be_hidden()
    expect(page.locator("#notice")).to_be_hidden()

    # A request still running at the logout fails before the logout is answered. The page must hide its data
    # at once, and warn only if somebody else is signed in now: otherwise the user simply left.
    for number, next_email in enumerate(("", "successor@neuroday.test")):
        code = request_code(page, origin, mailbox, f"leaver{number}@neuroday.test")
        assert page.request.post(origin + "/api/email/verify", headers={"Origin": origin}, data=code).status == 200
        page.reload()
        page.get_by_role("button", name="Выбрать внешность").click()
        page.get_by_role("button", name="Продолжить").click()
        page.get_by_role("button", name="Готово").click()
        expect(page.locator("#workspace-heading")).to_have_text("Мой день")
        # Held inside the page: a reload drops it, and the browser itself handles the cookies.
        page.evaluate("""() => {
            const send = window.fetch;
            window.fetch = async (path, options) => {
                if (path.startsWith("/api/contacts")) await new Promise((go) => { window.release = go; });
                const response = await send(path, options);
                if (path !== "/api/logout") return response;
                window.loggedOut = response.status;
                return new Promise(() => {});  // the page never gets the answer
            };
        }""")
        page.locator("#contacts-tab").click()
        wait_until(page, "Boolean(window.release)")
        page.locator("#logout").click()
        wait_until(page, "window.loggedOut === 200")
        if next_email:
            code = request_code(page, origin, mailbox, next_email)
            assert page.request.post(origin + "/api/email/verify", headers={"Origin": origin}, data=code).status == 200
        with page.expect_event("load"):
            page.evaluate("() => { window.release(); }")
        expect(page.locator("#account-name" if next_email else "#landing")).to_be_visible()
        wait_until(page, "sessionStorage.getItem('neuroday-session-ended') === null")
        if next_email:
            expect(page.locator("#account-name")).to_have_text("successor")
            expect(page.locator("#notice")).to_contain_text(notice)
        else:
            expect(page.locator("#notice")).to_be_hidden()
    assert page.request.post(origin + "/api/logout", headers={
        "Origin": origin, "X-CSRF-Token": page.request.get(origin + "/api/session").json()["csrf"]}).status == 200
    page.reload()
    expect(page.locator("#landing")).to_be_visible()

    # Another tab signs in after this page got its code accepted, but before it read the session.
    held = []
    page.get_by_role("button", name="Начать работу").click()
    page.locator("#entry-email").fill("late@neuroday.test")
    page.get_by_role("button", name="Получить код").click()
    expect(page.locator("#entry-code")).to_be_visible()
    page.locator("#entry-code").fill(next(mailbox.glob("late@neuroday.test-*.txt")).read_text().strip())
    page.route("**/api/session", lambda route: route.continue_() if held else held.append(route))
    with page.expect_request("**/api/session"):
        page.locator("#verify-code button[type=submit]").click()
    page.wait_for_timeout(100)
    code = request_code(page, origin, mailbox, "faster@neuroday.test")
    assert page.request.post(origin + "/api/email/verify", headers={"Origin": origin}, data=code).status == 200
    held[0].continue_()
    expect(page.locator("#account-name")).to_have_text("faster")
    expect(page.locator("#notice")).to_contain_text(notice)


def check_slow_scripts(browser, origin, mailbox):
    """The session answer may come before the last script: the page still has to be set up."""
    page = sign_in(browser, origin, mailbox)
    session = page.request.get(origin + "/api/session").json()

    held, asked = [], []

    # Requests of the previous page do not count: its last one may be sent right before the reload.
    page.on("framenavigated", lambda frame: asked.clear())
    page.on("request", lambda request: asked.append(request.url) if request.url.endswith("/api/session") else None)
    page.route("**/api/session", lambda route: route.fulfill(json={**session, "voiceFixture": True}))
    page.add_init_script("window.MediaRecorder ||= class { static isTypeSupported() { return true; } };")
    for script in ("voice.js", "entry.js", "workflow.js"):
        page.route("**/" + script, lambda route: held.append(route))
        with page.expect_request("**/" + script):
            page.reload(wait_until="commit")
        page.wait_for_timeout(500)
        assert held, f"{script} was not requested"
        assert not asked, f"session requested before {script} has loaded"
        held.pop().continue_()
        expect(page.locator("#workspace")).to_be_visible()
        assert asked, "the session request is not seen at all"
        expect(page.locator("#account-name")).to_have_text(session["name"])
        expect(page.locator("#assistant-speak")).to_be_enabled()
        page.unroute("**/" + script)


def check_provider_workflows(browser, origin, _mailbox, session):
    page = browser.new_page(ignore_https_errors=True, timezone_id="UTC", viewport={"width": 1648, "height": 928})
    page.context.add_cookies([{"name": "__Host-zina_session", "value": session, "url": origin,
                               "secure": True, "httpOnly": True, "sameSite": "Strict"}])
    page.clock.set_fixed_time(datetime(2090, 5, 4, 8, tzinfo=timezone.utc))
    page.goto(origin)
    expect(page.locator("#workspace-heading")).to_have_text("Мой день")
    inbox = page.locator("#reminder-inbox")
    inbox.locator("summary").click()
    reminder = inbox.locator("article").filter(has_text="План на день · 07.12.2026")
    expect(reminder).to_contain_text("Синтетическое напоминание")
    reminder.get_by_role("button", name="Прочитано").click()
    expect(reminder).to_have_count(0)

    page.locator("#schedule-tab").click()
    calendar = page.locator("#calendar-grid")
    page.get_by_role("button", name="Создать в тестовом календаре").click()
    modal = page.get_by_role("dialog")
    modal.get_by_label("Название встречи").fill("Тестовая встреча")
    modal.get_by_role("button", name="Сохранить").click()
    calendar.get_by_role("button", name=re.compile("Тестовая встреча")).click()
    modal.get_by_role("button", name="Редактировать").click()
    modal.get_by_label("Название встречи").fill("Уточнённая тестовая встреча")
    modal.get_by_role("button", name="Сохранить").click()
    calendar.get_by_role("button", name=re.compile("Уточнённая тестовая встреча")).click()
    modal.get_by_role("button", name="Пригласить тестовых участников").click()
    modal.get_by_label("Адреса .test через запятую").fill("guest@example.test")
    modal.get_by_role("button", name="Подтвердить имитацию отправки").click()
    calendar.get_by_role("button", name=re.compile("Уточнённая тестовая встреча")).click()
    expect(modal).to_contain_text("guest@example.test")
    modal.get_by_role("button", name="Закрыть").click()

    page.locator("#tasks-tab").click()
    page.get_by_role("button", name="Обновить тестовые списки").click()
    page.get_by_role("button", name="Создать список").click()
    modal.get_by_label("Название списка").fill("Список приёмки")
    modal.get_by_role("button", name="Сохранить").click()
    def task(title, parent=None):
        page.get_by_role("button", name="Создать в Google Tasks", exact=True).click()
        modal.locator('[name="listId"]').select_option(label="Список приёмки")
        modal.get_by_label("Название").fill(title)
        if parent:
            modal.locator('[name="parentId"]').select_option(label=parent)
        modal.get_by_role("button", name="Создать в Google Tasks").click()
        expect(modal).to_be_hidden()
    task("Родитель приёмки")
    task("Дочерняя задача", "Родитель приёмки")
    parent = page.locator("#task-groups tr").filter(has_text="Родитель приёмки")
    child = page.locator("#task-groups tr").filter(has_text="Дочерняя задача")
    expect(parent.locator("xpath=following-sibling::tr[1]")).to_contain_text("Дочерняя задача")
    child.get_by_role("button", name="Переместить").click()
    modal.locator('[name="listId"]').select_option(label="Рабочий список")
    modal.get_by_role("button", name="Переместить").click()
    expect(child).to_contain_text("Рабочий список")
    page.locator("#task-filters summary").click()
    page.locator("#google-task-list").select_option(label="Рабочий список")
    page.get_by_role("button", name="Переименовать список").click()
    modal.get_by_label("Название списка").fill("Другой список")
    modal.get_by_role("button", name="Сохранить").click()
    expect(child).to_contain_text("Другой список")
    child.get_by_role("button", name="Удалить тестовую задачу").click()
    modal.get_by_role("button", name="Подтвердить удаление").click()
    expect(child).to_have_count(0)
    rows = page.request.get(origin + "/api/workspace").json()["tasks"]
    assert next(item for item in rows if item["title"] == "Дочерняя задача")["status"] == "Отменено"
    page.reload(wait_until="networkidle")  # the inbox has been read again
    expect(inbox.locator("article").filter(has_text="План на день · 07.12.2026")).to_have_count(0)


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def run_synthetic(browser, check_scenario, *, providers=False):
    repo = Path(__file__).resolve().parent.parent
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        mailbox = root / "mail"
        mailbox.mkdir(mode=0o700)
        cert, key = root / "test.crt", root / "test.key"
        db = root / "test.sqlite"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
        subprocess.run([sys.executable, "-m", "saas_demo", "init", "--db", str(db), "--allow-fixtures"],
                       cwd=repo, check=True)
        if providers:
            sys.path.insert(0, str(repo))
            from demo_core import Workspace
            import demo_otp
            import demo_workflows
            import neuroday_preferences
            from neuroday_daily_notifications import prepare_inbox, deliver_inbox
            workspace = Workspace(db)
            demo_otp.prepare(workspace)
            demo_otp.save_assistant(workspace, 1, "female", "Зиночка")
            demo_workflows.prepare(workspace)
            neuroday_preferences.prepare(workspace)
            demo_workflows.task(workspace, 1, "create", {"title": "Синтетическое напоминание"})
            prepare_inbox(workspace)
            deliver_inbox(workspace, 1, "morning", now=datetime(2026, 12, 7, 9, tzinfo=timezone.utc))
            with workspace.connect(write=True) as db_connection:
                fixture_session = workspace.issue_session(db_connection, 1)
        port = free_port()
        origin = f"https://127.0.0.1:{port}"
        serve_flags = ["--synthetic-workflows"] if providers else []
        with subprocess.Popen([sys.executable, "-m", "saas_demo", "serve", "--db", str(db),
                               "--cert", str(cert), "--key", str(key), "--port", str(port),
                               "--test-mailbox", str(mailbox), *serve_flags], cwd=repo, stdout=subprocess.DEVNULL) as server:
            try:
                context = ssl.create_default_context(cafile=str(cert))
                for _ in range(100):
                    try:
                        with urllib.request.urlopen(origin + "/api/session", context=context, timeout=1):
                            break
                    except urllib.error.URLError:
                        if server.poll() is not None:
                            raise
                        time.sleep(0.05)
                else:
                    raise RuntimeError("Synthetic server did not start")
                if providers:
                    check_scenario(browser, origin, mailbox, fixture_session)
                else:
                    check_scenario(browser, origin, mailbox)
            finally:
                try:
                    for context in browser.contexts:
                        context.close()
                finally:
                    server.terminate()


SCENARIOS = {
    "timezone": check_timezone_only,
    "integrations": check_integration_regressions,
    "workspace": check,
    "calendar": check_calendar_regressions,
    "google-tasks": check_google_tasks_ui,
    "assignments": check_assignments_ui,
    "meetings": check_meeting_editor,
    "providers": check_provider_workflows,
    "sessions": check_session_change,
    "slow-scripts": check_slow_scripts,
}


def run_scenarios(names):
    faulthandler.dump_traceback_later(LIMIT - 10)  # show where it hangs before supervise stops it
    failed = False
    # One browser for all scenarios, a separate empty profile for each.
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.environ.get("NEURODAY_BROWSER_CHANNEL") or None)
        for name in names:
            start = time.monotonic()
            try:
                run_synthetic(browser, SCENARIOS[name], providers=name == "providers")
            except Exception:
                failed = True
                traceback.print_exc()
                result = "FAIL"
            else:
                result = "PASS"
            print(f"{result} {name} ({time.monotonic() - start:.0f} s)", flush=True)
        browser.close()
    return failed


def main():
    worker = sys.argv[1:2] == [WORKER]
    names = sys.argv[2:] if worker else sys.argv[1:] or list(SCENARIOS)
    if not names:
        sys.exit("No scenario to run.")
    unknown = [name for name in names if name not in SCENARIOS]
    if unknown:
        sys.exit(f"Unknown scenario: {', '.join(unknown)}")
    if worker:
        sys.exit(run_scenarios(names))
    # Not every Playwright call has a time limit. The browser and the stand are stopped together with the worker.
    sys.exit(supervise.run([sys.executable, "-m", "staging.check_browser", WORKER, *names], LIMIT,
                           cwd=Path(__file__).resolve().parent.parent))


if __name__ == "__main__":
    main()
