"use strict";

const byId = (id) => document.getElementById(id);
const state = {
  csrf: "",
  section: "home",
  dayVersion: 0,
  editing: null,
  loadVersion: 0,
  leaving: false,
  sessionLost: false,
};

function showNotice(message, target = byId("notice")) {
  target.textContent = message;
  target.hidden = !message;
}

// Data of one session is spread over lists, dialogs and hidden sections. Loading the page
// again is the only cleanup that cannot miss any of it when the session ends or changes.
function restartPage(ended) {
  if (ended && state.leaving) {
    // The user is signing out: requests still running may fail first. The answer to the logout decides.
    state.sessionLost = true;
    return new Promise(() => {});
  }
  document.body.hidden = true;
  try {
    if (ended) sessionStorage.setItem("neuroday-session-ended", "1");
  } catch { /* storage may be blocked: only the notice is lost */ }
  location.reload();
  return new Promise(() => {}); // nothing after this may touch the old page
}

async function request(path, { method = "GET", data, csrf = false, calendarView, calendarWeek } = {}) {
  const headers = { Accept: "application/json" };
  const zone = typeof browserTimezone === "function" ? browserTimezone() : "";
  if (zone) headers["X-Neuroday-Timezone"] = zone;
  if (calendarView) headers["X-Neuroday-Calendar-View"] = calendarView;
  if (calendarWeek) headers["X-Neuroday-Calendar-Week"] = calendarWeek;
  if (data !== undefined) headers["Content-Type"] = "application/json";
  // Reads carry the proof too: if another tab changed the account, the server answers 401
  // instead of data that this page would show under the previous name.
  if (csrf || state.csrf && path !== "/api/session") headers["X-CSRF-Token"] = state.csrf;
  const response = await fetch(path, {
    method,
    headers,
    credentials: "same-origin",
    cache: "no-store",
    body: data === undefined ? undefined : JSON.stringify(data),
  });
  if (response.status === 401 && path === "/api/logout") state.leaving = false; // another session had ended
  if (response.status === 401 && state.csrf) return restartPage(true);
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(result.error || "Запрос завершился ошибкой.");
    error.status = response.status;
    throw error;
  }
  return result;
}

async function showSession(session) {
  if (state.csrf && state.csrf !== (session.linked ? session.csrf : "")) return restartPage(true);
  const returnUrl = new URL(location.href);
  const returnedToIntegrations = Boolean(byId("integrations-view")
    && returnUrl.searchParams.get("section") === "integrations");
  const googleResult = returnedToIntegrations ? returnUrl.searchParams.get("google") : null;
  if (returnedToIntegrations) {
    returnUrl.searchParams.delete("section");
    returnUrl.searchParams.delete("google");
    history.replaceState(null, "", returnUrl);
  }
  if (typeof configureSignIn === "function" && "signIn" in session) configureSignIn(session.signIn);
  showNotice("");
  const nextCsrf = session.linked ? session.csrf : "";
  if (state.csrf !== nextCsrf) {
    if (typeof resetWorkspacePreferences === "function") resetWorkspacePreferences();
    if (typeof clearContacts === "function") clearContacts();
    clearAssistantDialog();
    if (typeof cancelVoice === "function") cancelVoice();
    if (typeof clearAdminAnalytics === "function") clearAdminAnalytics();
  }
  if (session.linked && state.csrf !== nextCsrf) {
    state.loadVersion++;
    byId("integration-cards")?.replaceChildren();
  }
  state.csrf = nextCsrf;
  state.reminderFixture = Boolean(session.reminderFixture);
  state.calendarFixture = Boolean(session.calendarFixture);
  state.tasksFixture = Boolean(session.tasksFixture);
  if (byId("fixture-calendar-create")) byId("fixture-calendar-create").hidden = !state.calendarFixture;
  if (state.reminderFixture) void loadReminderInbox();
  else if (byId("reminder-inbox")) {
    byId("reminder-inbox").replaceChildren();
    byId("reminder-inbox").hidden = true;
  }
  if (typeof configureVoice === "function") configureVoice(session);
  state.adminAnalytics = Boolean(session.adminAnalytics);
  if (byId("analytics-tab")) byId("analytics-tab").hidden = !(session.adminFixture || state.adminAnalytics);
  byId("link-screen").hidden = Boolean(session.linked);
  byId("workspace").hidden = !session.linked;
  byId("account").hidden = !session.linked;
  byId("account-name").textContent = session.linked ? session.name || "" : "";
  if (session.linked) {
    restoreSpaceFilters();
    if (typeof loadWorkspacePreferences === "function") void loadWorkspacePreferences({ sync: true });
    if (typeof applyEntryProfile === "function" && applyEntryProfile(session)) return;
    if (returnedToIntegrations) {
      const csrf = state.csrf;
      await setSection("integrations");
      if (state.section === "integrations" && state.csrf === csrf) {
        if (googleResult === "failed") {
          showNotice("Ошибка подключения Google. Попробуйте ещё раз.");
        } else if (googleResult === "missing_refresh") {
          showNotice("Google не выдал доступ для фонового обновления календаря. Повторите подключение и подтвердите запрошенный доступ.");
        } else if (googleResult === "mismatch") {
          showNotice("Выберите тот же аккаунт Google для Calendar и Tasks. Чтобы сменить аккаунт, отключите оба сервиса.");
        }
      }
    } else {
      await setSection("home");
    }
  } else {
    state.loadVersion++;
    state.dayVersion++;
    state.calendarSync = false;
    state.calendarTimezone = undefined;
    calendarDay = null;
    if (typeof clearWorkflow === "function") clearWorkflow();
    byId("integration-cards")?.replaceChildren();
    byId("day-events").replaceChildren();
    byId("day-tasks").replaceChildren();
    showTodayBirthdays([], calendarDateKey(new Date()));
    if (byId("day-summary")) byId("day-summary").textContent = "";
    byId("next-meeting").textContent = "";
    state.editing = null;
    if (byId("editor").open) byId("editor").close();
    byId("rows").replaceChildren();
    byId("search").value = "";
    byId("status-filter").value = "";
    if (googleResult) showNotice("Войдите в Neuroday и начните подключение Google заново.");
  }
}

function renderRows(items) {
  const rows = document.createDocumentFragment();
  for (const item of items) {
    const row = document.createElement("tr");
    const title = document.createElement("td");
    title.textContent = item.title;
    const detail = document.createElement("td");
    if (state.section === "tasks") {
      const tag = document.createElement("span");
      tag.className = "tag";
      tag.dataset.status = item.status;
      tag.textContent = item.status;
      detail.append(tag);
    } else {
      const time = document.createElement("time");
      time.dateTime = item.starts_at;
      time.textContent = item.starts_at.replace("T", " ");
      detail.append(time);
    }
    const actions = document.createElement("td");
    const edit = document.createElement("button");
    edit.className = "quiet";
    edit.type = "button";
    edit.textContent = "Изменить";
    edit.setAttribute("aria-label", `Изменить: ${item.title}`);
    edit.addEventListener("click", () => openEditor(item));
    actions.append(edit);
    row.append(title, detail, actions);
    rows.append(row);
  }
  byId("rows").replaceChildren(rows);
  byId("empty").hidden = items.length > 0;
}

async function loadRows() {
  const version = ++state.loadVersion;
  if (typeof loadWorkflowSection === "function" && ["schedule", "tasks", "assignments", "protocols"].includes(state.section)) {
    return loadWorkflowSection(state.section, version);
  }
  if (state.section === "schedule" && byId("calendar-view")) {
    try {
      const result = await request("/api/schedule");
      if (version === state.loadVersion) renderCalendar(result.items);
    } catch (error) {
      if (version !== state.loadVersion) return;
      if (error.status === 401) await showSession({ linked: false });
      showNotice("Не удалось загрузить календарь.");
    }
    return;
  }
  const filters = new URLSearchParams({ q: byId("search").value.trim() });
  if (state.section === "tasks" && byId("status-filter").value) {
    filters.set("status", byId("status-filter").value);
  }
  byId("rows").replaceChildren();
  byId("empty").hidden = true;
  try {
    const result = await request(`/api/${state.section}?${filters}`);
    if (version === state.loadVersion) renderRows(result.items);
  } catch (error) {
    if (version !== state.loadVersion) return;
    if (error.status === 401) {
      await showSession({ linked: false });
      showNotice("Сессия истекла. Подтвердите вход заново.");
    } else {
      showNotice("Не удалось загрузить список.");
    }
  }
}

const fullDay = new Intl.DateTimeFormat("ru", { weekday: "long", day: "numeric", month: "long" });
const eventTime = new Intl.DateTimeFormat("ru", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });

async function changeDayTask(item, checkbox) {
  checkbox.disabled = true;
  try {
    const status = checkbox.checked ? "Выполнено" : "В работе";
    if (item.googleTask) await sendGoogleTask({action: "patch", requestId: crypto.randomUUID(),
      id: item.id, version: item.version, status});
    else await request("/api/tasks/" + item.id, {method: "PATCH", csrf: true,
      data: {version: item.version, status}});
  } catch (error) {
    showNotice(error.status === 409 ? "Поручение уже изменилось. Обновили список." : "Не удалось изменить поручение.");
  }
  if (state.section === "home" && state.csrf) await loadDay();
}

function visibleSpace(item) {
  const category = item.visibility === "work" ? "work" : "personal";
  return byId("space-" + category)?.checked ?? true;
}

const spaceFilterIds = ["space-work", "space-personal"];

function restoreSpaceFilters() {
  for (const id of spaceFilterIds) {
    const filter = byId(id);
    if (!filter) continue;
    try {
      const saved = localStorage.getItem("neuroday:show:" + id);
      if (saved === "true" || saved === "false") filter.checked = saved === "true";
    } catch {
      // The filter remains usable if browser storage is disabled.
    }
  }
}

for (const id of spaceFilterIds) {
  const filter = byId(id);
  if (!filter) continue;
  const key = "neuroday:show:" + id;
  filter.addEventListener("change", () => {
    try {
      localStorage.setItem(key, String(filter.checked));
    } catch {
      // Keep the current selection even if it cannot be saved.
    }
    if (state.section === "home") void loadDay();
    else void loadRows();
  });
}

function birthdayName(item) {
  return [item.first_name, item.last_name].filter(Boolean).join(" ");
}

function birthdaysOn(items, date) {
  const [, month, day] = date.split("-").map(Number);
  return items.filter(item => visibleSpace(item) && item.birth_day === day && item.birth_month === month);
}

function showTodayBirthdays(items, day) {
  const panel = byId("day-birthdays");
  if (!panel) return;
  const rows = birthdaysOn(items, day).map(item => {
    const row = document.createElement("li");
    const name = document.createElement("span");
    name.textContent = birthdayName(item) + (item.visibility === "work" ? " · Рабочее" : " · Личное");
    const label = document.createElement("label");
    const mark = document.createElement("input");
    mark.type = "checkbox";
    mark.checked = item.greeted === day;
    mark.setAttribute("aria-label", "Поздравили: " + birthdayName(item));
    mark.addEventListener("change", async () => {
      mark.disabled = true;
      try {
        await request("/api/contacts/" + item.id + "/birthday-greeting", {
          method: "POST", csrf: true, data: {day, greeted: mark.checked},
        });
      } catch {
        mark.checked = !mark.checked;
        showNotice("Не удалось сохранить отметку о поздравлении.");
      } finally {
        mark.disabled = false;
      }
    });
    label.append(mark, "Поздравил");
    row.append(name, label);
    return row;
  });
  byId("day-birthday-list").replaceChildren(...rows);
  panel.hidden = !rows.length;
}

byId("show-birthdays")?.addEventListener("change", () => void loadRows());

function dayTableRow(values) {
  const row = document.createElement("tr");
  for (const value of values) {
    const cell = row.insertCell();
    cell.append(value);
  }
  return row;
}

function meetingDuration(item) {
  if (item.all_day) return "Весь день";
  if (!item.ends_at) return "—";
  const start = new Date(item.canonical_start || item.starts_at);
  const end = new Date(item.canonical_end || item.ends_at);
  const minutes = Math.round((end - start) / 60000);
  if (!Number.isFinite(minutes) || minutes <= 0) return "—";
  const hours = Math.floor(minutes / 60);
  return [hours ? hours + " ч" : "", minutes % 60 ? minutes % 60 + " мин" : ""].filter(Boolean).join(" ");
}


function meetingClock(item, formatter) {
  return byId("workspace-portrait") ? item.starts_at.slice(11, 16) : formatter.format(new Date(item.starts_at));
}

function calendarDateKey(instant, zone) {
  const parts = new Intl.DateTimeFormat("en", {timeZone: zone, year: "numeric",
    month: "2-digit", day: "2-digit"}).formatToParts(instant);
  const fields = Object.fromEntries(parts.map(({type, value}) => [type, value]));
  return `${fields.year}-${fields.month}-${fields.day}`;
}

function calendarClock(instant, zone) {
  return new Intl.DateTimeFormat("en-GB", {timeZone: zone, hour: "2-digit",
    minute: "2-digit", second: "2-digit", hourCycle: "h23"}).format(instant);
}

function calendarActiveZone() {
  return typeof scheduleZone === "function" ? scheduleZone() || undefined : state.calendarTimezone;
}

function calendarCivilDate(date) {
  // A UTC Date is used only for calendar arithmetic, never as the event instant.
  return new Date(date + "T00:00:00Z");
}

function calendarShiftDate(date, days) {
  const value = calendarCivilDate(date);
  value.setUTCDate(value.getUTCDate() + days);
  return value.toISOString().slice(0, 10);
}

function setScheduleZoneLabel(id, zone, now) {
  const target = byId(id);
  if (!target) return;
  target.textContent = "Расписание: " + timezoneOffset(zone, now);
}

function refreshScheduleTimezone() {
  if (!state.csrf) return;
  if (state.section === "home") void loadDay();
  if (state.section === "schedule" || state.section === "tasks") void loadRows();
}

function conferenceLink(value) {
  if (typeof value !== "string" || !value) return null;
  try {
    const url = new URL(value);
    const host = url.hostname;
    const telemost = ["telemost.yandex.ru", "telemost.yandex.com", "telemost.yandex.net",
      "telemost.360.yandex.ru", "telemost.360.yandex.com"].includes(host) &&
      /^[/]j[/][0-9]{1,40}$/.test(url.pathname) && !url.search;
    const meet = host === "meet.google.com" && /^[/][a-z]{3}-[a-z]{4}-[a-z]{3}$/.test(url.pathname) && !url.search;
    const zoom = /^(?:[a-z0-9-]+[.])*zoom[.]us$/.test(host) && /^[/]j[/][0-9]{1,20}$/.test(url.pathname)
      && (!url.search || /^[?]pwd=[a-zA-Z0-9._~-]{1,256}$/.test(url.search));
    if (url.protocol !== "https:" || url.username || url.password || url.port || url.hash
        || !(telemost || meet || zoom)) return null;
    const link = document.createElement("a");
    link.href = url.href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    // The real address stays visible: a caption in the event may name another meeting.
    // The query is left out because it can carry a Zoom password.
    link.textContent = "Подключиться: " + url.host + url.pathname;
    return link;
  } catch {
    return null;
  }
}

async function loadDay() {
  const version = ++state.dayVersion;
  try {
    const [calendar, tasks, birthdays = []] = byId("workspace-portrait")
      ? await request("/api/workspace", {calendarView: "day"}).then(({ schedule, tasks, birthdays, calendarTimezone, calendarSync, googleTasksSync }) =>
        [{ items: schedule.filter(visibleSpace), timezone: calendarTimezone, sync: calendarSync }, { items: tasks.filter(visibleSpace), sync: googleTasksSync }, birthdays])
      : await Promise.all([request("/api/schedule"), request("/api/tasks")]);
    if (version !== state.dayVersion) return;
    state.calendarSync = Boolean(calendar.sync);
    state.googleTasksSync = Boolean(tasks.sync);
    state.calendarTimezone = calendar.timezone;
    const instant = new Date();
    const zone = calendar.timezone;
    const localDate = calendarDateKey(instant, zone);
    state.scheduleDate = localDate;
    showTodayBirthdays(birthdays, localDate);
    const day = zone ? new Intl.DateTimeFormat("ru", { timeZone: zone, weekday: "long",
      day: "numeric", month: "long" }).format(instant) : fullDay.format(instant);
    byId("today-label").textContent = day.charAt(0).toUpperCase() + day.slice(1);
    setScheduleZoneLabel("day-zone", zone, instant);
    if (typeof addProductionToday === "function") void addProductionToday(localDate);
    const nowWall = localDate + "T" + calendarClock(instant, zone);
    const afterNow = item => item.canonical_start
      ? Date.parse(item.canonical_start) >= instant.getTime()
      : item.starts_at >= nowWall;
    const before = (item, other) => item.canonical_start && other.canonical_start
      ? Date.parse(item.canonical_start) < Date.parse(other.canonical_start)
      : item.starts_at < other.starts_at;
    const upcoming = calendar.items.reduce((nearest, item) =>
      !item.all_day && afterNow(item) && (!nearest || before(item, nearest)) ? item : nearest, null);
    const nextMeeting = byId("next-meeting");
    nextMeeting.textContent = upcoming
      ? meetingClock(upcoming, eventTime) + " · " + upcoming.title
      : "Предстоящих встреч нет.";
    const join = conferenceLink(upcoming?.join_url);
    if (join) nextMeeting.append(" · ", join);
    const scheduledToday = byId("workspace-portrait")
      ? calendar.items.filter(item => item.all_day
        ? item.canonical_start <= localDate && localDate < item.canonical_end
        : item.ends_at
          ? item.starts_at < localDate + "T24:00" && item.ends_at > localDate + "T00:00"
          : item.starts_at.slice(0, 10) === localDate)
      : calendar.items;
    const tableLayout = byId("day-events").tagName === "TBODY";
    const events = scheduledToday.map((item) => {
      const row = document.createElement("li");
      const time = document.createElement("time");
      time.dateTime = item.starts_at;
      time.textContent = item.all_day ? "Весь день" : meetingClock(item, tableLayout ? calendarHour : eventTime);
      if (tableLayout) return dayTableRow([time, item.all_day ? "—" : meetingDuration(item), item.title, item.organizer || "—"]);
      const title = document.createElement("span");
      title.textContent = item.title;
      row.append(time, title);
      return row;
    });
    byId("day-events").replaceChildren(...events);
    byId("day-events-empty").hidden = events.length > 0;
    if (tableLayout) byId("day-events-columns").hidden = !events.length;
    const taskRows = tasks.items.filter(item => !item.googleTask ||
      item.status === "В работе" && item.due && item.due <= localDate).map((item) => {
      const row = document.createElement("li");
      const label = document.createElement("label");
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.setAttribute("aria-label", item.title);
      checkbox.checked = item.status === "Выполнено";
      checkbox.disabled = (item.googleTask && !item.googleTask.editable) || ["Отменено", "Требует верификации"].includes(item.status);
      checkbox.addEventListener("change", () => void changeDayTask(item, checkbox));
      if (tableLayout) return dayTableRow([checkbox, item.title, item.assigner || "—"]);
      const title = document.createElement("span");
      title.textContent = item.title;
      label.append(checkbox, title);
      row.append(label);
      return row;
    });
    byId("day-tasks").replaceChildren(...taskRows);
    byId("day-tasks-empty").hidden = taskRows.length > 0;
    if (tableLayout) byId("day-task-scroll").hidden = !taskRows.length;
    const open = tasks.items.filter((item) => item.status === "В работе").length;
    if (byId("day-summary")) byId("day-summary").textContent = `Событий в расписании — ${events.length}. Поручений в работе — ${open}.`;
    if (byId("day-attention")) byId("day-attention").textContent = open ? `Открытые поручения — ${open}.` : "Открытых поручений нет.";
  } catch (error) {
    if (version !== state.dayVersion) return;
    if (error.status === 401) await showSession({ linked: false });
    showNotice("Не удалось загрузить сводку.");
  }
}

let calendarDay = null;
const calendarDate = new Intl.DateTimeFormat("ru", { timeZone: "UTC", day: "numeric", month: "short" });
const calendarColumn = new Intl.DateTimeFormat("ru", { timeZone: "UTC", weekday: "short", day: "numeric" });
const calendarHour = new Intl.DateTimeFormat("ru", { hour: "2-digit", minute: "2-digit" });

function calendarMinute(timestamp) {
  return Number(timestamp.slice(11, 13)) * 60 + Number(timestamp.slice(14, 16))
    + (Number(timestamp.slice(17, 19)) || 0) / 60;
}

function calendarSegments(items, date) {
  const segments = [];
  for (const item of items) {
    const startDate = item.starts_at.slice(0, 10);
    const endDate = item.ends_at?.slice(0, 10) || startDate;
    if (date < startDate || date > endDate) continue;
    const start = date === startDate ? calendarMinute(item.starts_at) : 0;
    let end = date < endDate ? 1440 : item.ends_at ? calendarMinute(item.ends_at) : start + 15;
    if (date === startDate && end <= start && item.canonical_end && item.canonical_start) {
      end = start + (Date.parse(item.canonical_end) - Date.parse(item.canonical_start)) / 60000;
    }
    end = Math.min(end, 1440);
    if (end > start) segments.push({item, start, end});
  }
  return segments.sort((a, b) => a.start - b.start || b.end - a.end);
}

function layoutCalendarSegments(segments) {
  let group = [];
  let lanes = [];
  for (const segment of segments) {
    if (lanes.every(end => end <= segment.start)) {
      for (const member of group) member.width = lanes.length;
      group = [];
      lanes = [];
    }
    const free = lanes.findIndex(end => end <= segment.start);
    segment.lane = free < 0 ? lanes.length : free;
    lanes[segment.lane] = segment.end;
    group.push(segment);
  }
  for (const member of group) member.width = lanes.length;
}

function calendarMonday(zone = calendarActiveZone()) {
  const day = calendarDay || calendarDateKey(new Date(), zone);
  return calendarShiftDate(day, -((calendarCivilDate(day).getUTCDay() + 6) % 7));
}

function updateCalendarTimeLine(grid, instant = new Date()) {
  const zone = state.calendarTimezone;
  const date = calendarDateKey(instant, zone);
  state.scheduleDate = date;
  const [hour, mins] = calendarClock(instant, zone).split(":").map(Number);
  const minute = hour * 60 + mins;
  for (const timeline of grid.querySelectorAll(".calendar-timeline")) {
    const isToday = timeline.dataset.date === date;
    timeline.parentElement.classList.toggle("calendar-today", isToday);
    const heading = timeline.parentElement.querySelector("h2");
    if (isToday) heading.setAttribute("aria-current", "date");
    else heading.removeAttribute("aria-current");
    const start = Number(timeline.dataset.start);
    const span = Number(timeline.dataset.span);
    const line = timeline.querySelector(".calendar-current-time");
    line.hidden = !isToday || minute < start || minute >= start + span;
    if (!line.hidden) line.style.top = `${(minute - start) / span * 100}%`;
  }
}

function meetingSlotTime(minutes) {
  return [Math.floor(minutes / 60), minutes % 60].map(value => String(value).padStart(2, "0")).join(":");
}

let draggedMeeting;
let meetingMovePending = false;

function setupCalendarTimeline(timeline, dateKey, firstMinute, span, zone) {
  const slot = event => {
    const rect = timeline.getBoundingClientRect();
    const relative = Math.floor((event.clientY - rect.top) / rect.height * span / 15) * 15;
    return dateKey + "T" + meetingSlotTime(firstMinute + Math.max(0, Math.min(span - 15, relative)));
  };
  timeline.addEventListener("click", event => {
    if (!meetingMovePending && !draggedMeeting && !event.target.closest("button")
        && typeof showMeetingEditor === "function") showMeetingEditor(null, slot(event));
  });
  timeline.addEventListener("dragover", event => {
    if (!draggedMeeting || meetingMovePending) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    timeline.classList.add("calendar-drop-target");
  });
  timeline.addEventListener("dragleave", event => {
    if (!timeline.contains(event.relatedTarget)) timeline.classList.remove("calendar-drop-target");
  });
  timeline.addEventListener("drop", async event => {
    timeline.classList.remove("calendar-drop-target");
    if (!draggedMeeting || meetingMovePending) return;
    event.preventDefault();
    const item = draggedMeeting;
    draggedMeeting = null;
    const starts = slot(event);
    if (starts === item.starts_at.slice(0, 16)) return;
    meetingMovePending = true;
    const csrf = state.csrf;
    try {
      await request("/api/workspace/move_meeting", {method: "POST", csrf: true,
        data: {id: item.id, version: item.version, starts_at: starts, displayTimezone: zone}});
      if (state.section === "schedule" && state.csrf === csrf) await loadRows();
    } catch (error) {
      if (state.section === "schedule" && state.csrf === csrf) {
        showNotice("Не удалось переместить встречу. " + error.message);
      }
    } finally {
      meetingMovePending = false;
    }
  });
}

function renderCalendar(items, birthdays = [], zone) {
  state.calendarTimezone = zone;
  const monday = calendarMonday(zone);
  const grid = byId("calendar-grid");
  grid.replaceChildren();
  const visible = items.filter(item => !item.all_day && visibleSpace(item));
  const allDayMeetings = items.filter(item => item.all_day && visibleSpace(item));
  const dayDetails = Array.from({length: 7}, (_, index) => {
    const dateKey = calendarShiftDate(monday, index);
    return {
      dateKey,
      birthdays: byId("show-birthdays")?.checked ? birthdaysOn(birthdays, dateKey) : [],
      segments: calendarSegments(visible, dateKey),
      meetings: allDayMeetings.filter(item => item.canonical_start <= dateKey && dateKey < item.canonical_end),
    };
  });
  const showAllDay = dayDetails.some(({birthdays, meetings}) => birthdays.length || meetings.length);
  grid.classList.toggle("calendar-has-birthdays", showAllDay);
  const slotStart = showAllDay ? 3 : 2;
  const segments = dayDetails.flatMap(details => details.segments);
  const firstHour = Math.floor(segments.reduce((start, segment) => Math.min(start, segment.start), 8 * 60) / 60);
  const lastHour = Math.ceil(segments.reduce((end, segment) => Math.max(end, segment.end), 18 * 60) / 60);
  const span = (lastHour - firstHour) * 60;
  grid.style.setProperty("--calendar-slots", (lastHour - firstHour) * 4);
  const rail = document.createElement("section");
  rail.className = "calendar-hours";
  rail.append(document.createElement("h2"));
  for (let hour = firstHour; hour < lastHour; hour++) {
    const label = document.createElement("span");
    label.style.gridRow = slotStart + (hour - firstHour) * 4;
    label.textContent = String(hour).padStart(2, "0") + ":00";
    rail.append(label);
  }
  if (showAllDay) {
    const allDay = document.createElement("small");
    allDay.className = "calendar-birthdays";
    allDay.textContent = "Весь день";
    rail.append(allDay);
  }
  grid.append(rail);
  for (const {dateKey, birthdays: dailyBirthdays, meetings, segments} of dayDetails) {
    const dates = calendarCivilDate(dateKey);
    const panel = document.createElement("section");
    const title = document.createElement("h2");
    title.textContent = calendarColumn.format(dates);
    title.dataset.productionDate = dateKey;
    panel.append(title);
    if (showAllDay) {
      const strip = document.createElement("div");
      strip.className = "calendar-birthdays";
      for (const birthday of dailyBirthdays) {
        const detail = document.createElement("button");
        detail.type = "button";
        detail.textContent = birthdayName(birthday);
        detail.setAttribute("aria-label", "День рождения: " + birthdayName(birthday));
        detail.addEventListener("click", () => {
          byId("birthday-details").textContent = birthdayName(birthday) + " · " + calendarDate.format(dates)
            + (birthday.visibility === "work" ? " · Рабочее" : " · Личное");
          byId("birthday-dialog").showModal();
        });
        strip.append(detail);
      }
      for (const meeting of meetings) {
        const detail = document.createElement("button");
        detail.type = "button";
        detail.textContent = meeting.title;
        detail.addEventListener("click", () => openMeeting(meeting));
        strip.append(detail);
      }
      panel.append(strip);
    }
    const timeline = document.createElement("div");
    timeline.className = "calendar-timeline";
    timeline.style.gridRow = slotStart + " / -1";
    timeline.dataset.date = dateKey;
    timeline.dataset.start = firstHour * 60;
    timeline.dataset.span = span;
    setupCalendarTimeline(timeline, dateKey, firstHour * 60, span, zone);
    const prefs = typeof workspacePreferences !== "undefined" && workspacePreferences;
    if (prefs?.workStart && prefs.workEnd) {
      const [fromHour, fromMinute] = prefs.workStart.split(":").map(Number);
      const [toHour, toMinute] = prefs.workEnd.split(":").map(Number);
      const workStart = Math.max(firstHour * 60, fromHour * 60 + fromMinute);
      const workEnd = Math.min(lastHour * 60, toHour * 60 + toMinute);
      if (workStart < workEnd) {
        const workingTime = document.createElement("span");
        workingTime.className = "calendar-working-time";
        workingTime.style.top = `${(workStart - firstHour * 60) / span * 100}%`;
        workingTime.style.height = `${(workEnd - workStart) / span * 100}%`;
        workingTime.setAttribute("aria-hidden", "true");
        timeline.append(workingTime);
      }
    }
    const currentTime = document.createElement("span");
    currentTime.className = "calendar-current-time";
    currentTime.setAttribute("aria-hidden", "true");
    timeline.append(currentTime);
    layoutCalendarSegments(segments);
    for (const {item, start, end, lane, width} of segments) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "calendar-event";
      button.style.top = `${(start - firstHour * 60) / span * 100}%`;
      button.style.height = `${(end - start) / span * 100}%`;
      button.style.left = `${lane / width * 100}%`;
      button.style.width = `${100 / width}%`;
      const time = document.createElement("time");
      time.dateTime = item.starts_at;
      time.textContent = meetingClock(item, calendarHour);
      button.title = `${time.textContent} · ${item.title}`;
      button.draggable = !item.read_only && Number.isInteger(item.id);
      if (button.draggable) {
        button.addEventListener("dragstart", event => {
          if (meetingMovePending) {
            event.preventDefault();
            return;
          }
          draggedMeeting = item;
          event.dataTransfer.effectAllowed = "move";
          event.dataTransfer.setData("text/plain", String(item.id));
        });
        button.addEventListener("dragend", () => {
          draggedMeeting = null;
          grid.querySelectorAll(".calendar-drop-target").forEach(node => node.classList.remove("calendar-drop-target"));
        });
      }
      const eventTitle = document.createElement("span");
      eventTitle.textContent = item.title;
      button.append(time, eventTitle);
      button.addEventListener("click", () => {
        if (typeof openMeeting === "function") openMeeting(item);
        else openEditor(item);
      });
      timeline.append(button);
    }
    panel.append(timeline);
    grid.append(panel);
  }
  const lastDay = calendarCivilDate(calendarShiftDate(monday, 6));
  byId("calendar-range").textContent = `${calendarDate.format(calendarCivilDate(monday))} — ${calendarDate.format(lastDay)} ${lastDay.getUTCFullYear()}`;
  updateCalendarTimeLine(grid);
  setScheduleZoneLabel("calendar-zone", zone, new Date());
  if (typeof addProductionWeek === "function") void addProductionWeek(monday, grid);
}

for (const [id, delta] of [["calendar-today", 0], ["calendar-prev", -7], ["calendar-next", 7]]) {
  byId(id)?.addEventListener("click", () => {
    calendarDay = delta ? calendarShiftDate(calendarDay || calendarDateKey(new Date(), calendarActiveZone()), delta) : null;
    void loadRows();
  });
}

if (byId("calendar-grid")) {
  setInterval(() => {
    if (!state.csrf || document.hidden || document.querySelector("dialog[open]")) return;
    if (state.reminderFixture) void loadReminderInbox();
    if (state.section === "tasks") {
      if (workflow.data?.googleTasksSync && !byId("task-groups").querySelector("[data-editing]")) void loadRows();
      return;
    }
    if (state.section !== "home" && state.section !== "schedule") return;
    const today = calendarDateKey(new Date(), state.calendarTimezone);
    const changedDay = today !== state.scheduleDate;
    if (state.calendarSync || changedDay || state.section === "home" && state.googleTasksSync) refreshScheduleTimezone();
    else if (state.section === "schedule") updateCalendarTimeLine(byId("calendar-grid"));
  }, 60000);
}

function setSection(section) {
  state.loadVersion++;
  state.dayVersion++;
  state.section = section;
  if (byId("show-birthdays-label")) byId("show-birthdays-label").hidden = section !== "schedule";
  const home = section === "home";
  const tasks = section === "tasks";
  const assignments = section === "assignments";
  const settings = section === "settings";
  const integrations = section === "integrations";
  const contacts = section === "contacts";
  const analytics = section === "analytics";
  byId("home-tab").setAttribute("aria-pressed", String(home));
  byId("tasks-tab").setAttribute("aria-pressed", String(tasks));
  byId("schedule-tab").setAttribute("aria-pressed", String(section === "schedule"));
  byId("workspace-heading").textContent = home ? "Мой день" : tasks ? "Поручения" : "Календарь";
  byId("day-overview").hidden = !home;
  if (byId("workspace-filters")) {
    byId("workspace-filters").hidden = settings || integrations || contacts || analytics || section === "protocols";
    byId("create-task").hidden = !tasks;
    byId("today-label").hidden = !home;
    if (byId("day-zone")) byId("day-zone").hidden = !home;
  }
  const calendar = byId("calendar-view");
  if (calendar) calendar.hidden = section !== "schedule";
  if (byId("task-view")) {
    byId("task-view").hidden = !tasks;
    byId("assignments-view").hidden = !assignments;
    byId("assignments-tab").setAttribute("aria-pressed", String(assignments));
    byId("settings-view").hidden = !settings;
    byId("contacts-view").hidden = !contacts;
    byId("admin-view").hidden = !analytics;
    byId("analytics-tab").setAttribute("aria-pressed", String(analytics));
    byId("contacts-tab").setAttribute("aria-pressed", String(contacts));
    byId("integrations-view").hidden = !integrations;
    byId("integrations-tab").setAttribute("aria-pressed", String(integrations));
    byId("settings-tab").setAttribute("aria-pressed", String(settings));
    byId("protocol-view").hidden = section !== "protocols";
    byId("protocol-navigation").hidden = section !== "protocols";
    byId("protocols-tab").setAttribute("aria-pressed", String(section === "protocols"));
    byId("workspace-heading").textContent = home ? "Мой день" : tasks ? "Мои задачи" : assignments ? "Мои поручения" :
      settings ? "Настройки" : integrations ? "Интеграции" : contacts ? "Контакты" : analytics ? "Аналитика" : section === "protocols" ? "Протоколы" : "Календарь";
  }
  byId("records").hidden = home || settings || integrations || contacts || analytics || Boolean(calendar && ["schedule", "tasks", "assignments", "protocols"].includes(section));
  byId("detail-heading").textContent = tasks ? "Статус" : "Начало";
  byId("status-field").hidden = !tasks;
  showNotice("");
  if (integrations) return loadIntegrations();
  if (contacts) return loadContacts();
  if (analytics) return loadAdminAnalytics();
  if (settings) return loadWorkspacePreferences({ fill: true });
  return home ? loadDay() : loadRows();
}

const integrationServices = [
  ["google-calendar", "Google Calendar", "Встречи, расписание и приглашения участников."],
  ["google-tasks", "Google Tasks", "Синхронизация задач и статусов выполнения."],
  ["mymeet", "MYmeet", "Получение протоколов совещаний и поручений."],
];
const integrationDate = new Intl.DateTimeFormat("ru", { dateStyle: "short", timeStyle: "short" });

function integrationViewIsCurrent(version) {
  return version === state.loadVersion && state.section === "integrations" && Boolean(state.csrf);
}

async function integrationSessionExpired() {
  await showSession({ linked: false });
  if (typeof showEntry === "function") showEntry("email");
  showNotice("Сессия изменилась или истекла. Подтвердите вход заново.");
}

function integrationElement(tag, className, message) {
  const element = document.createElement(tag);
  element.className = className;
  element.textContent = message;
  return element;
}

async function changeIntegration(id, action, feedback) {
  const version = state.loadVersion;
  const buttons = [...byId("integration-cards").querySelectorAll("button:enabled")];
  buttons.forEach(button => { button.disabled = true; });
  showNotice("", feedback);
  try {
    const result = await request(`/api/integrations/${id}/${action}`, { method: "POST", csrf: true });
    if (!integrationViewIsCurrent(version)) return;
    if (action === "connect") {
      const target = new URL(result.url);
      if (!id.startsWith("google-") || target.origin !== "https://accounts.google.com"
          || target.pathname !== "/o/oauth2/v2/auth" || target.username || target.password) {
        throw new Error("Не удалось открыть страницу подключения.");
      }
      location.assign(target.href);
      return;
    }
    const message = {check: "Доступ подтверждён.",
      sync: id === "mymeet" ? "Протоколы обновлены." : id === "google-tasks" ? "Задачи обновлены." : "Календарь обновлён.",
      disconnect: "Подключение в Neuroday отключено."}[action];
    await loadIntegrations({ id, action, message }, result);
  } catch (error) {
    if (!integrationViewIsCurrent(version)) return;
    if (error.status === 401) {
      await integrationSessionExpired();
    } else if (action === "check" || action === "sync") {
      const message = action === "sync"
        ? (id === "google-calendar" ? "Не удалось обновить календарь." : error.message)
        : "Ошибка проверки доступа. Попробуйте ещё раз.";
      await loadIntegrations({ id, action, message });
    } else {
      showNotice(action === "connect" ? "Ошибка подключения. Попробуйте ещё раз." :
        "Ошибка отключения. Попробуйте ещё раз.", feedback);
    }
  } finally {
    if (integrationViewIsCurrent(version)) buttons.forEach(button => { button.disabled = false; });
  }
}

function renderIntegrationCard(service, connection, result) {
  const [id, title, description] = service;
  const labels = new Map([
    ["not_configured", "Не подключена · подключение на стенде недоступно"],
    ["disconnected", "Не подключена"],
    ["connected", "Доступ подтверждён"],
    ["reauth_required", "Требуется повторная авторизация"],
  ]);
  const status = connection?.status;
  const card = document.createElement("article");
  card.className = "integration-card";
  const heading = integrationElement("h2", "", title);
  heading.id = `integration-${id}`;
  card.setAttribute("aria-labelledby", heading.id);
  const footer = integrationElement("div", "integration-card-footer", "");
  const details = document.createElement("div");
  details.append(integrationElement("p", "integration-status", labels.get(status) || "Статус недоступен"));
  const checked = connection?.lastChecked && new Date(connection.lastChecked);
  if (checked && Number.isFinite(checked.getTime())) {
    details.append(integrationElement("p", "integration-last-sync", `Последняя проверка: ${integrationDate.format(checked)}`));
  }
  if (id === "google-tasks" || id === "google-calendar") {
    const lastSync = connection?.lastSync && new Date(connection.lastSync);
    const message = lastSync && Number.isFinite(lastSync.getTime())
      ? `Последняя синхронизация: ${integrationDate.format(lastSync)}`
      : id === "google-calendar" && status === "connected" && connection.syncEnabled
        ? "Ожидается первая загрузка календаря."
        : connection?.syncEnabled ? "Синхронизация ещё не выполнялась." : "Синхронизация выключена.";
    details.append(integrationElement("p", "integration-last-sync", message));
    if (connection?.syncFailed) {
      details.append(integrationElement("p", "integration-last-sync", lastSync
        ? (id === "google-calendar"
          ? "Последнее обновление не удалось. Показаны сохранённые встречи."
          : "Последнее обновление не удалось. Показаны сохранённые задачи.")
        : "Первая загрузка не удалась. Можно повторить обновление."));
    }
  }
  const actions = integrationElement("div", "integration-actions", "");
  const feedback = integrationElement("p", "integration-card-feedback", result?.message || "");
  feedback.setAttribute("role", "status");
  feedback.hidden = !result?.message;
  const addAction = (action, label, disabled = false) => {
    const button = integrationElement("button", "quiet", label);
    button.type = "button";
    button.disabled = disabled;
    button.dataset.action = action;
    button.setAttribute("aria-label", `${label} ${title}`);
    button.addEventListener("click", () => void changeIntegration(id, action, feedback));
    actions.append(button);
  };
  if (connection?.mymeetRead) {
    if (connection.syncEnabled) addAction("sync", "Обновить протоколы");
    else details.append(integrationElement("p", "integration-last-sync", "Подключите Google Calendar организатора."));
  } else if (status === "connected") {
    addAction("check", "Проверить доступ");
    if (connection.syncEnabled && id === "google-calendar") addAction("sync", "Обновить календарь");
    if (connection.syncEnabled && id === "google-tasks") addAction("sync", "Обновить задачи");
  } else {
    addAction("connect", status === "reauth_required" ? "Подключить заново" : "Подключить",
      status !== "disconnected" && status !== "reauth_required");
  }
  if (!connection?.mymeetRead && (status === "connected" || status === "reauth_required")) addAction("disconnect", "Отключить");
  footer.append(details, actions);
  card.append(heading, integrationElement("p", "integration-description", description), footer, feedback);
  return card;
}

async function loadIntegrations(result, snapshot) {
  const version = ++state.loadVersion;
  const cards = byId("integration-cards");
  const feedback = byId("integrations-feedback");
  const retry = byId("reload-integrations");
  cards.replaceChildren();
  cards.setAttribute("aria-busy", "true");
  retry.hidden = true;
  showNotice("Проверяем подключения…", feedback);
  try {
    const data = snapshot || await request("/api/integrations", { csrf: true });
    if (!integrationViewIsCurrent(version)) return;
    const connections = new Map(data.integrations.map(item => [item.id, item]));
    for (const service of integrationServices) {
      cards.append(renderIntegrationCard(service, connections.get(service[0]), result?.id === service[0] ? result : null));
    }
    if (result) {
      const card = byId(`integration-${result.id}`).parentElement;
      (card.querySelector(`button[data-action="${result.action}"]:enabled`) ||
        card.querySelector("button:enabled"))?.focus();
    }
    showNotice("", feedback);
  } catch (error) {
    if (!integrationViewIsCurrent(version)) return;
    if (error.status === 401 || error.status === 403) {
      await integrationSessionExpired();
    } else {
      showNotice("Не удалось загрузить подключения.", feedback);
      retry.hidden = false;
    }
  } finally {
    if (integrationViewIsCurrent(version)) cards.setAttribute("aria-busy", "false");
  }
}

function openEditor(item) {
  const tasks = state.section === "tasks";
  state.editing = { item, section: state.section };
  byId("editor-heading").textContent = tasks ? "Изменить задачу" : "Изменить событие";
  byId("edit-title").value = item.title;
  byId("edit-status-field").hidden = !tasks;
  byId("edit-time-field").hidden = tasks;
  byId("edit-time").required = !tasks;
  if (tasks) {
    byId("edit-status").value = item.status;
  } else {
    byId("edit-time").value = item.starts_at;
  }
  showNotice("", byId("edit-notice"));
  byId("editor").showModal();
}

async function saveEdit(event) {
  event.preventDefault();
  if (!state.editing) return;
  const { item, section } = state.editing;
  const data = { title: byId("edit-title").value.trim(), version: item.version };
  const button = event.submitter || byId("edit-form").querySelector("button[type=submit]");
  if (!data.title) {
    showNotice("Введите название.", byId("edit-notice"));
    return;
  }
  if (section === "tasks") {
    data.status = byId("edit-status").value;
  } else {
    data.starts_at = byId("edit-time").value.trim();
  }
  button.disabled = true;
  try {
    await request(`/api/${section}/${encodeURIComponent(item.id)}`, { method: "PATCH", data, csrf: true });
    byId("editor").close();
    showNotice("");
    await loadRows();
  } catch (error) {
    if (error.status === 401) {
      await showSession({ linked: false });
      showNotice("Сессия истекла. Подтвердите вход заново.");
    } else if (error.status === 409) {
      showNotice("Запись изменилась. Закройте окно и откройте обновлённую запись.", byId("edit-notice"));
      await loadRows();
    } else {
      showNotice("Изменения не сохранены. Проверьте введённые данные.", byId("edit-notice"));
    }
  } finally {
    button.disabled = false;
  }
}

async function logout() {
  const button = byId("logout");
  button.disabled = true;
  state.leaving = true;
  state.sessionLost = false;
  try {
    await request("/api/logout", { method: "POST", csrf: true });
    await restartPage(false);
  } catch {
    state.leaving = false;
    if (state.sessionLost) return restartPage(true);
    showNotice("Не удалось выйти. Попробуйте ещё раз.");
  } finally {
    button.disabled = false;
  }
}

byId("home-tab").addEventListener("click", () => setSection("home"));
byId("open-tasks")?.addEventListener("click", () => setSection("tasks"));
byId("open-schedule").addEventListener("click", () => setSection("schedule"));
byId("tasks-tab").addEventListener("click", () => setSection("tasks"));
byId("schedule-tab").addEventListener("click", () => setSection("schedule"));
byId("integrations-tab")?.addEventListener("click", () => void setSection("integrations"));
byId("reload-integrations")?.addEventListener("click", () => void loadIntegrations());
byId("filters").addEventListener("submit", (event) => {
  event.preventDefault();
  showNotice("");
  void loadRows();
});
byId("logout").addEventListener("click", logout);
byId("edit-form").addEventListener("submit", saveEdit);
byId("cancel-edit").addEventListener("click", () => byId("editor").close());
byId("editor").addEventListener("close", () => { state.editing = null; });
// Deferred scripts run one by one: start only when voice.js, entry.js and the rest are ready.
document.addEventListener("DOMContentLoaded", () => {
  request("/api/session").then(showSession).then(() => {
    try {
      if (!sessionStorage.getItem("neuroday-session-ended")) return;
      sessionStorage.removeItem("neuroday-session-ended");
    } catch { return; }
    showNotice("Прежняя сессия завершена. Проверьте, под каким аккаунтом вы вошли.");
  }).catch(() => {
    showNotice("Не удалось проверить сессию. Проверьте локальный сервер и обновите страницу.");
  });
});

byId("contacts-tab")?.addEventListener("click", () => void setSection("contacts"));

let reminderVersion = 0;

async function loadReminderInbox(receipt) {
  const version = ++reminderVersion;
  const panel = byId("reminder-inbox");
  const session = state.csrf;
  try {
    const {items} = await request("/api/fixture/reminders", receipt
      ? {method: "POST", data: {receipt}, csrf: true} : undefined);
    if (session !== state.csrf || !state.reminderFixture || version !== reminderVersion) return;
    if (!items.length) {
      panel.replaceChildren();
      panel.hidden = true;
      return;
    }
    const summary = document.createElement("details");
    const title = document.createElement("summary");
    title.textContent = "Напоминания (" + items.length + ")";
    summary.append(title);
    summary.open = panel.querySelector("details")?.open ?? false;
    for (const reminder of items) {
      const row = document.createElement("article");
      const text = document.createElement("pre");
      text.className = "reminder-text";
      text.textContent = reminder.text;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "quiet";
      button.textContent = "Прочитано";
      button.addEventListener("click", async () => {
        button.disabled = true;
        await loadReminderInbox(reminder.receipt);
        button.disabled = false;
      });
      row.append(text, button);
      summary.append(row);
    }
    panel.replaceChildren(summary);
    panel.hidden = false;
  } catch (error) {
    if (receipt && session === state.csrf) showNotice(error.message, byId("assistant-command-status"));
  }
}

let pendingAssistantCommand;

function clearAssistantDialog() {
  pendingAssistantCommand = null;
  const log = byId("assistant-dialog-log");
  if (!log) return;
  const empty = byId("assistant-dialog-empty");
  empty.hidden = false;
  log.replaceChildren(empty);
  byId("assistant-dialog-form").reset();
  showNotice("", byId("assistant-command-status"));
}

byId("assistant-dialog-form")?.addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const input = byId("assistant-command");
  const button = form.querySelector("button");
  const csrf = state.csrf;
  const command = input.value.trim();
  if (!command || !csrf || button.disabled) return;
  button.disabled = true;
  const status = byId("assistant-command-status");
  showNotice("Выполняю команду…", status);
  if (pendingAssistantCommand?.command !== command) {
    pendingAssistantCommand = {command, requestId: crypto.randomUUID()};
  }
  try {
    const result = await request("/api/assistant/command", {
      method: "POST", csrf: true, data: pendingAssistantCommand
    });
    if (state.csrf !== csrf) return;
    const log = byId("assistant-dialog-log");
    byId("assistant-dialog-empty").hidden = true;
    for (const [label, value] of [["Вы", command], ["Зиночка", result.message]]) {
      const row = document.createElement("p");
      row.className = label === "Вы" ? "assistant-user-turn" : "assistant-reply-turn";
      const speaker = document.createElement("strong");
      speaker.textContent = label;
      const message = document.createElement("span");
      message.textContent = value;
      row.append(speaker, message);
      log.append(row);
    }
    while (log.childElementCount > 41) log.children[1].remove();
    log.scrollTop = log.scrollHeight;
    pendingAssistantCommand = null;
    showNotice("", status);
    if (input.value.trim() === command) input.value = "";
    if ((result.created || result.meeting) && state.section === "home") void loadDay();
    if ((result.created && state.section === "tasks") || (result.meeting && state.section === "schedule")) void loadRows();
  } catch (error) {
    if (state.csrf === csrf) showNotice(error.message, status);
  } finally {
    button.disabled = false;
  }
});

byId("analytics-tab")?.addEventListener("click", event => {
  if (!event.currentTarget.hidden) void setSection("analytics");
});


document.querySelectorAll(".neuroday-help-link").forEach(link => {
  link.addEventListener("click", event => {
    event.preventDefault();
    byId("neuroday-help").showModal();
  });
});
