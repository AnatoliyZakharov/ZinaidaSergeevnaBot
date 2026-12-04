"use strict";

const byId = (id) => document.getElementById(id);
const state = {
  csrf: "",
  section: "home",
  dayVersion: 0,
  editing: null,
  loadVersion: 0,
};

function showNotice(message, target = byId("notice")) {
  target.textContent = message;
  target.hidden = !message;
}

async function request(path, { method = "GET", data, csrf = false } = {}) {
  const headers = { Accept: "application/json" };
  if (data !== undefined) headers["Content-Type"] = "application/json";
  if (csrf) headers["X-CSRF-Token"] = state.csrf;
  const response = await fetch(path, {
    method,
    headers,
    credentials: "same-origin",
    cache: "no-store",
    body: data === undefined ? undefined : JSON.stringify(data),
  });
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(result.error || "Запрос завершился ошибкой.");
    error.status = response.status;
    throw error;
  }
  return result;
}

async function showSession(session) {
  if (session.passwordLogin) enablePreviewPassword();
  showNotice("");
  if (byId("email-password")) byId("email-password").value = "";
  state.csrf = session.linked ? session.csrf : "";
  byId("link-screen").hidden = Boolean(session.linked);
  byId("workspace").hidden = !session.linked;
  byId("account").hidden = !session.linked;
  byId("account-name").textContent = session.linked ? session.name || "" : "";
  if (session.linked) {
    if (typeof applyEntryProfile === "function" && applyEntryProfile(session)) return;
    await setSection("home");
  } else {
    state.loadVersion++;
    state.dayVersion++;
    if (typeof clearWorkflow === "function") clearWorkflow();
    byId("day-events").replaceChildren();
    byId("day-tasks").replaceChildren();
    byId("day-summary").textContent = "";
    byId("next-meeting").textContent = "";
    state.editing = null;
    if (byId("editor").open) byId("editor").close();
    byId("rows").replaceChildren();
    byId("search").value = "";
    byId("status-filter").value = "";
  }
}

async function submitEmail(event) {
  event.preventDefault();
  const mode = event.submitter?.value === "register" ? "register" : "login";
  const buttons = [...event.currentTarget.querySelectorAll("button")];
  buttons.forEach((button) => { button.disabled = true; });
  try {
    showNotice("");
    await request("/api/email/" + mode, {
      method: "POST",
      data: { email: byId("email").value, password: byId("email-password").value },
    });
    await showSession(await request("/api/session"));
  } catch (error) {
    showNotice(error.message);
  } finally {
    buttons.forEach((button) => { button.disabled = false; });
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
  if (typeof loadWorkflowSection === "function" && ["schedule", "tasks", "protocols"].includes(state.section)) {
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
    await request("/api/tasks/" + item.id, { method: "PATCH", csrf: true,
      data: { version: item.version, status: checkbox.checked ? "Выполнено" : "В работе" } });
  } catch (error) {
    showNotice(error.status === 409 ? "Поручение уже изменилось. Обновили список." : "Не удалось изменить поручение.");
  }
  if (state.section === "home" && state.csrf) await loadDay();
}

function visibleSpace(item) {
  const category = item.visibility === "work" ? "work" : "personal";
  return byId("space-" + category)?.checked ?? true;
}

for (const id of ["space-work", "space-personal"]) {
  byId(id)?.addEventListener("change", () => {
    if (state.section === "home") void loadDay();
    else void loadRows();
  });
}

async function loadDay() {
  const version = ++state.dayVersion;
  try {
    const [calendar, tasks] = byId("workspace-portrait")
      ? await request("/api/workspace").then(({ schedule, tasks }) => [{ items: schedule.filter(visibleSpace) }, { items: tasks.filter(visibleSpace) }])
      : await Promise.all([request("/api/schedule"), request("/api/tasks")]);
    if (version !== state.dayVersion) return;
    const instant = new Date();
    const day = fullDay.format(instant);
    byId("today-label").textContent = day.charAt(0).toUpperCase() + day.slice(1);
    if (typeof addProductionToday === "function") void addProductionToday(instant);
    const upcoming = calendar.items.find((item) => new Date(item.starts_at) >= instant);
    byId("next-meeting").textContent = upcoming
      ? eventTime.format(new Date(upcoming.starts_at)) + " · " + upcoming.title
      : "Предстоящих встреч нет.";
    const events = calendar.items.map((item) => {
      const row = document.createElement("li");
      const time = document.createElement("time");
      time.dateTime = item.starts_at;
      time.textContent = eventTime.format(new Date(item.starts_at));
      const title = document.createElement("span");
      title.textContent = item.title;
      row.append(time, title);
      return row;
    });
    byId("day-events").replaceChildren(...events.slice(0, 5));
    byId("day-events-empty").hidden = events.length > 0;
    const taskRows = tasks.items.map((item) => {
      const row = document.createElement("li");
      const label = document.createElement("label");
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = item.status === "Выполнено";
      checkbox.disabled = ["Отменено", "Требует верификации"].includes(item.status);
      checkbox.addEventListener("change", () => void changeDayTask(item, checkbox));
      const title = document.createElement("span");
      title.textContent = item.title;
      label.append(checkbox, title);
      row.append(label);
      return row;
    });
    byId("day-tasks").replaceChildren(...taskRows.slice(0, 5));
    byId("day-tasks-empty").hidden = taskRows.length > 0;
    const open = tasks.items.filter((item) => item.status === "В работе").length;
    byId("day-summary").textContent = `Событий в расписании — ${events.length}. Поручений в работе — ${open}.`;
    byId("day-attention").textContent = open ? `Открытые поручения — ${open}.` : "Открытых поручений нет.";
  } catch (error) {
    if (version !== state.dayVersion) return;
    if (error.status === 401) await showSession({ linked: false });
    showNotice("Не удалось загрузить сводку.");
  }
}

let calendarDay = new Date();
const calendarDate = new Intl.DateTimeFormat("ru", { day: "numeric", month: "short" });
const calendarColumn = new Intl.DateTimeFormat("ru", { weekday: "short", day: "numeric" });
const calendarHour = new Intl.DateTimeFormat("ru", { hour: "2-digit", minute: "2-digit" });

function renderCalendar(items) {
  const monday = new Date(calendarDay);
  monday.setHours(0, 0, 0, 0);
  monday.setDate(monday.getDate() - ((monday.getDay() + 6) % 7));
  const grid = byId("calendar-grid");
  grid.replaceChildren();
  const day = new Date(monday);
  const weekEnd = new Date(monday);
  weekEnd.setDate(weekEnd.getDate() + 7);
  const visible = items.filter(item => {
    const start = new Date(item.starts_at);
    return visibleSpace(item) && start >= monday && start < weekEnd;
  });
  const firstHour = Math.min(8, ...visible.map(item => new Date(item.starts_at).getHours()));
  const lastHour = Math.max(18, ...visible.map(item => new Date(item.starts_at).getHours() + 1));
  grid.style.setProperty("--calendar-slots", (lastHour - firstHour) * 4);
  const rail = document.createElement("section");
  rail.className = "calendar-hours";
  rail.append(document.createElement("h2"));
  for (let hour = firstHour; hour < lastHour; hour++) {
    const label = document.createElement("span");
    label.style.gridRow = 2 + (hour - firstHour) * 4;
    label.textContent = String(hour).padStart(2, "0") + ":00";
    rail.append(label);
  }
  grid.append(rail);
  for (let column = 0; column < 7; column++, day.setDate(day.getDate() + 1)) {
    const dates = new Date(day);
    const panel = document.createElement("section");
    const title = document.createElement("h2");
    title.textContent = calendarColumn.format(dates);
    if (typeof productionDate === "function") title.dataset.productionDate = productionDate(dates);
    panel.append(title);
    const slots = new Map();
    for (const item of visible) {
      const event = new Date(item.starts_at);
      if (event.toDateString() !== dates.toDateString()) continue;
      const slot = (event.getHours() - firstHour) * 4 + Math.floor(event.getMinutes() / 15) + 2;
      if (!slots.has(slot)) {
        const group = document.createElement("div");
        group.className = "calendar-slot";
        group.style.gridRow = slot + " / span 4";
        slots.set(slot, group);
        panel.append(group);
      }
      const button = document.createElement("button");
      button.type = "button";
      const time = document.createElement("time");
      time.dateTime = item.starts_at;
      time.textContent = calendarHour.format(event);
      const eventTitle = document.createElement("span");
      eventTitle.textContent = item.title;
      button.append(time, eventTitle);
      button.addEventListener("click", () => {
        if (typeof openMeeting === "function") openMeeting(item);
        else openEditor(item);
      });
      slots.get(slot).append(button);
    }
    grid.append(panel);
  }
  day.setDate(day.getDate() - 1);
  byId("calendar-range").textContent = `${calendarDate.format(monday)} — ${calendarDate.format(day)} ${day.getFullYear()}`;
  if (typeof addProductionWeek === "function") void addProductionWeek(monday, grid);
}

for (const [id, delta] of [["calendar-today", 0], ["calendar-prev", -7], ["calendar-next", 7]]) {
  byId(id)?.addEventListener("click", () => {
    if (delta) calendarDay.setDate(calendarDay.getDate() + delta);
    else calendarDay = new Date();
    void loadRows();
  });
}

function setSection(section) {
  state.loadVersion++;
  state.dayVersion++;
  state.section = section;
  const home = section === "home";
  const tasks = section === "tasks";
  const settings = section === "settings";
  byId("home-tab").setAttribute("aria-pressed", String(home));
  byId("tasks-tab").setAttribute("aria-pressed", String(tasks));
  byId("schedule-tab").setAttribute("aria-pressed", String(section === "schedule"));
  byId("workspace-heading").textContent = home ? "Мой день" : tasks ? "Поручения" : "Календарь";
  byId("day-overview").hidden = !home;
  if (byId("workspace-filters")) {
    byId("workspace-filters").hidden = settings || section === "protocols";
    byId("create-task").hidden = !tasks;
    byId("today-label").hidden = !home;
  }
  const calendar = byId("calendar-view");
  if (calendar) calendar.hidden = section !== "schedule";
  if (byId("task-view")) {
    byId("task-view").hidden = !tasks;
    byId("settings-view").hidden = !settings;
    byId("settings-tab").setAttribute("aria-pressed", String(settings));
    byId("protocol-view").hidden = section !== "protocols";
    byId("protocol-navigation").hidden = section !== "protocols";
    byId("protocols-tab").setAttribute("aria-pressed", String(section === "protocols"));
    byId("workspace-heading").textContent = home ? "Мой день" : tasks ? "Мои задачи" :
      settings ? "Настройки" : section === "protocols" ? "Протоколы" : "Календарь";
  }
  byId("records").hidden = home || settings || Boolean(calendar && ["schedule", "tasks", "protocols"].includes(section));
  byId("detail-heading").textContent = tasks ? "Статус" : "Начало";
  byId("status-field").hidden = !tasks;
  showNotice("");
  return settings ? loadCalendarSettings() : home ? loadDay() : loadRows();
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
  try {
    await request("/api/logout", { method: "POST", csrf: true });
    await showSession({ linked: false });
    if (typeof showEntry === "function") showEntry("landing");
  } catch {
    showNotice("Не удалось выйти. Попробуйте ещё раз.");
  } finally {
    button.disabled = false;
  }
}

byId("email-form")?.addEventListener("submit", submitEmail);
byId("home-tab").addEventListener("click", () => setSection("home"));
byId("open-tasks").addEventListener("click", () => setSection("tasks"));
byId("open-schedule").addEventListener("click", () => setSection("schedule"));
byId("tasks-tab").addEventListener("click", () => setSection("tasks"));
byId("schedule-tab").addEventListener("click", () => setSection("schedule"));
byId("filters").addEventListener("submit", (event) => {
  event.preventDefault();
  showNotice("");
  void loadRows();
});
byId("logout").addEventListener("click", logout);
byId("edit-form").addEventListener("submit", saveEdit);
byId("cancel-edit").addEventListener("click", () => byId("editor").close());
byId("editor").addEventListener("close", () => { state.editing = null; });
request("/api/session").then(showSession).catch(() => {
  showNotice("Не удалось проверить сессию. Проверьте локальный сервер и обновите страницу.");
});
