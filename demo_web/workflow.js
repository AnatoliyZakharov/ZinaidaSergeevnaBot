"use strict";

const workflow = { data: null, tab: "current", protocol: "", collapsed: new Set() };
const pendingStatus = "Требует верификации";
const doneStatus = "Выполнено";
const workflowDialog = byId("workflow-dialog");
const taskDate = new Intl.DateTimeFormat("ru", { day: "numeric", month: "long", timeZone: "UTC" });

function displayTaskDate(value) {
  return value ? taskDate.format(new Date(value + "T00:00:00Z")) : "—";
}

function clearWorkflow() {
  workflow.data = null;
  workflow.protocol = "";
  workflow.collapsed.clear();
  byId("space-work").checked = byId("space-personal").checked = true;
  for (const id of ["task-groups", "protocol-groups", "protocol-filters", "calendar-grid"]) {
    byId(id).replaceChildren();
  }
  if (workflowDialog.open) workflowDialog.close();
}

function element(tag, value) {
  const node = document.createElement(tag);
  if (value !== undefined) node.textContent = value;
  return node;
}

function control(label, callback, options = {}) {
  const button = element("button", label);
  button.className = "quiet";
  button.type = options.submit ? "submit" : "button";
  if (callback) button.addEventListener("click", callback);
  return button;
}

function field(label, name, value = "", type = "text", required = false) {
  const wrapping = element("label", label);
  wrapping.className = "field";
  const input = element(type === "textarea" ? "textarea" : "input");
  if (type !== "textarea") input.type = type;
  input.name = name;
  input.required = required;
  if (type === "checkbox") input.checked = value;
  else input.value = value ?? "";
  wrapping.append(input);
  return wrapping;
}

function dialog(title, fields, actions, submit) {
  byId("workflow-dialog-title").textContent = title;
  byId("workflow-fields").replaceChildren(...fields);
  byId("workflow-actions").replaceChildren(...actions, control("Закрыть", () => workflowDialog.close()));
  showNotice("", byId("workflow-error"));
  byId("workflow-form").onsubmit = async (event) => {
    event.preventDefault();
    if (!submit) return;
    if (event.submitter) event.submitter.disabled = true;
    try {
      await submit(Object.fromEntries(new FormData(event.currentTarget)));
      await loadRows();
      workflowDialog.close();
    } catch (error) {
      showNotice(error.message, byId("workflow-error"));
    } finally {
      if (event.submitter) event.submitter.disabled = false;
    }
  };
  if (!workflowDialog.open) workflowDialog.showModal();
}

function sendWorkflow(action, data) {
  return request("/api/workspace/" + action, { method: "POST", data, csrf: true });
}

function meetingAttendees(initial = "") {
  const workspaceSession = state.csrf;
  const box = element("fieldset");
  box.className = "meeting-attendees";
  box.append(element("legend", "Участники"));
  const value = element("input");
  value.type = "hidden";
  value.name = "attendees";
  value.value = initial;
  const addresses = new Map(initial.split(/[,;\n]+/).map((entry) => entry.trim()).filter(Boolean)
    .map((entry) => [entry.toLowerCase(), entry]));
  const emailRule = /^[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+$/u;
  const search = element("input");
  search.type = "search";
  search.maxLength = 254;
  search.placeholder = "Найти контакт или ввести email";
  search.setAttribute("aria-label", search.placeholder);
  const picker = element("div");
  const choices = element("div");
  choices.className = "meeting-contact-choices";
  const feedback = element("p");
  feedback.setAttribute("role", "status");
  const summary = element("p");
  summary.className = "meeting-contact-summary";
  const change = control("Изменить участников", () => {
    picker.hidden = false;
    change.hidden = true;
    search.focus();
  });
  change.hidden = true;
  let fetched = [];
  let queryVersion = 0;
  let searchTimer;
  const current = () => workspaceSession === state.csrf && box.isConnected && workflowDialog.open;

  function update() {
    value.value = [...addresses.values()].join(", ");
    summary.textContent = value.value;
  }

  function refreshChoices() {
    choices.replaceChildren();
    const contacts = new Map();
    for (const contact of fetched) {
      const name = [contact.first_name, contact.last_name].filter(Boolean).join(" ");
      contacts.set(contact.email.toLowerCase(), { email: contact.email, label: name + " · " + contact.email });
    }
    for (const [key, email] of addresses) {
      if (!contacts.has(key)) contacts.set(key, { email, label: email });
    }
    for (const [key, { email, label }] of contacts) {
      const row = element("label");
      const checkbox = element("input");
      checkbox.type = "checkbox";
      checkbox.checked = addresses.has(key);
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) addresses.set(key, email);
        else addresses.delete(key);
        update();
      });
      row.append(checkbox, element("span", label));
      choices.append(row);
    }
  }

  async function loadMeetingContacts() {
    const version = ++queryVersion;
    try {
      const query = search.value.trim().slice(0, 120);
      const data = await request(`/api/contacts?q=${encodeURIComponent(query)}`, { csrf: true });
      if (!current() || version !== queryVersion) return;
      fetched = data.contacts;
      refreshChoices();
    } catch {
      if (!current() || version !== queryVersion) return;
      fetched = [];
      refreshChoices();
      feedback.textContent = "Не удалось загрузить контакты. Email можно ввести вручную.";
    }
  }

  const add = control("+ Добавить участника по email", () => {
    const email = search.value.trim();
    if (!emailRule.test(email)) {
      feedback.textContent = "Введите email участника.";
      search.focus();
      return;
    }
    addresses.set(email.toLowerCase(), email);
    update();
    search.value = "";
    feedback.textContent = "";
    refreshChoices();
    void loadMeetingContacts();
  });
  search.addEventListener("input", () => {
    clearTimeout(searchTimer);
    queryVersion++;
    feedback.textContent = "";
    searchTimer = setTimeout(() => { if (current()) void loadMeetingContacts(); }, 180);
  });
  search.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      add.click();
    }
  });
  const done = control("Готово", () => {
    picker.hidden = true;
    change.hidden = false;
    change.focus();
  });
  done.className = "meeting-contact-done quiet";
  picker.append(search, choices, add, feedback, done);
  summary.textContent = initial;
  box.append(value, picker, summary, change);
  queueMicrotask(() => { if (current()) void loadMeetingContacts(); });
  return box;
}

function meetingTimeField(label, name, value) {
  const wrapper = element("div");
  const inputField = field(label, name, value, "datetime-local", true);
  const input = inputField.querySelector("input");
  const picker = element("select");
  picker.setAttribute("aria-label", "Выбрать время: " + label.toLowerCase());
  const prompt = element("option", "Выбрать время");
  prompt.value = "";
  picker.append(prompt);
  for (let minutes = 0; minutes < 1440; minutes += 15) {
    const clock = meetingSlotTime(minutes);
    const option = element("option", clock);
    option.value = clock;
    picker.append(option);
  }
  const sync = () => {
    picker.value = input.value.slice(11, 16);
    if (picker.selectedIndex < 0) picker.value = "";
  };
  picker.addEventListener("change", () => {
    if (!picker.value) return;
    input.value = (input.value.slice(0, 10) || value.slice(0, 10)) + "T" + picker.value;
    input.dispatchEvent(new Event("input", {bubbles: true}));
  });
  input.addEventListener("input", sync);
  sync();
  wrapper.className = "meeting-time-field";
  wrapper.append(inputField, picker);
  return {wrapper, input, sync};
}

function showMeetingEditor(item = null, slot = "") {
  const zone = state.calendarTimezone || calendarActiveZone();
  const day = calendarDay || calendarDateKey(new Date(), zone);
  const start = item ? item.starts_at.slice(0, 16) : slot || day + "T10:00";
  const wallHour = new Date(Date.parse(start + "Z") + 3600000).toISOString().slice(0, 16);
  const from = meetingTimeField("Начало", "starts_at", start);
  const to = meetingTimeField("Окончание", "ends_at", item?.ends_at?.slice(0, 16) || wallHour);
  const requestId = crypto.randomUUID();
  const feedback = element("p");
  feedback.setAttribute("role", "status");
  feedback.hidden = true;
  let revision = 0;
  let defaultEnd = false;
  let pending = Promise.resolve();
  const adjustEnd = () => {
    const generation = ++revision;
    const value = from.input.value;
    defaultEnd = false;
    to.input.setCustomValidity("");
    showNotice("", feedback);
    if (!value) return;
    pending = request("/api/workspace/meeting_end?" + new URLSearchParams({start: value})).then(({end}) => {
      if (generation !== revision) return;
      to.input.value = end;
      to.sync();
      defaultEnd = true;
    }).catch(error => {
      if (generation !== revision) return;
      to.input.setCustomValidity(error.message);
      showNotice(error.message, feedback);
    });
  };
  from.input.addEventListener("input", adjustEnd);
  to.input.addEventListener("input", () => {
    ++revision;
    defaultEnd = false;
    to.input.setCustomValidity("");
    showNotice("", feedback);
  });
  dialog(item ? "Редактирование встречи" : "Создание встречи", [
    field("Название встречи", "title", item?.title, "text", true),
    from.wrapper, to.wrapper, feedback,
    meetingAttendees(item?.attendees),
    field("Место / сервис", "venue", item?.venue),
    field("Описание", "description", item?.description, "textarea"),
  ], [control("Сохранить", null, {submit: true})], async values => {
    await pending;
    if (!from.input.validity.valid || !to.input.validity.valid) {
      throw new Error(from.input.validationMessage || to.input.validationMessage);
    }
    if (zone !== (calendarActiveZone() || state.calendarTimezone)) {
      throw new Error("Часовой пояс изменился. Откройте редактор снова перед сохранением встречи.");
    }
    return sendWorkflow("meeting", {...values, starts_at: from.input.value, ends_at: to.input.value,
      defaultEnd, requestId: item ? undefined : requestId, id: item?.id, version: item?.version, displayTimezone: zone,
      visibility: !item && byId("space-work").checked && !byId("space-personal").checked ? "work" : undefined});
  });
  if (!item) adjustEnd();
}

function confirmMeetingCancellation(item) {
  const cancel = control("Подтвердить отмену", null, {submit: true});
  cancel.classList.add("meeting-danger");
  dialog("Отменить встречу?", [element("p", item.title), element("p", "Встреча сохранится в истории отменённых.")],
    [cancel], () => sendWorkflow("cancel_meeting", {id: item.id, version: item.version, confirmed: true}));
}

async function fixtureCalendarChange(action, payload) {
  const post = (name, data) => request("/api/fixture/calendar/" + name, {
    method: "POST", csrf: true, data: {...data, confirmed: true},
  });
  await post(action, payload);
  try {
    await post("refresh", {});
  } catch {
    showNotice("Изменения приняты. Повторно откройте календарь, если расписание не обновилось.");
  }
}

function showFixtureMeetingEditor(item = null) {
  const zone = state.calendarTimezone || calendarActiveZone();
  const day = calendarDay || calendarDateKey(new Date(), zone);
  const operationId = crypto.randomUUID();
  dialog(item ? "Редактирование тестовой встречи" : "Новая встреча в тестовом календаре", [
    field("Название встречи", "title", item?.title, "text", true),
    field("Начало", "localStart", item?.starts_at.slice(0, 16) || day + "T10:00", "datetime-local", true),
    field("Окончание", "localEnd", item?.ends_at.slice(0, 16) || day + "T11:00", "datetime-local", true),
  ], [control("Сохранить", null, {submit: true})], data => fixtureCalendarChange(item ? "update" : "create",
     {...data, operationId, displayTimezone: zone, eventId: item?.fixtureEventId, revision: item?.fixtureRevision}));
}

function fixtureMeetingActions(item) {
  const payload = {eventId: item.fixtureEventId, revision: item.fixtureRevision};
  const invite = control("Пригласить тестовых участников", () => {
    dialog("Тестовые приглашения", [field("Адреса .test через запятую", "addresses", "", "text", true)],
      [control("Подтвердить имитацию отправки", null, {submit: true})],
      data => fixtureCalendarChange("invite", {...payload, addresses: data.addresses.split(",").map(value => value.trim())}));
  });
  if (item.attendees) return [invite];
  return [control("Редактировать", () => showFixtureMeetingEditor(item)), invite,
    control("Отменить встречу", () => dialog("Отмена тестовой встречи",
      [element("p", item.title)], [control("Подтвердить отмену", null, {submit: true})],
      () => fixtureCalendarChange("cancel", payload)))];
}

function renderMeetingDetail(target, value) {
  const text = value || "—";
  target.replaceChildren();
  target.classList.add("meeting-detail-text");
  let offset = 0;
  for (const match of text.matchAll(/https:\/\/[^\s<>"']+/g)) {
    const url = match[0].replace(/[.,;:!?)}\]]+$/, "");
    const link = conferenceLink(url);
    if (!link) continue;
    target.append(text.slice(offset, match.index));
    link.textContent = url;
    target.append(link);
    offset = match.index + url.length;
  }
  target.append(text.slice(offset));
}

function openMeeting(item) {
  const now = new Date();
  const zone = state.calendarTimezone;
  const today = calendarDateKey(now, zone);
  const ended = item.all_day
    ? item.canonical_end <= today
    : item.canonical_end ? Date.parse(item.canonical_end) <= now.getTime()
      : (item.ends_at || item.starts_at) <= today + "T" + calendarClock(now, zone);
  const dates = item.all_day
    ? [...new Set([item.canonical_start, calendarShiftDate(item.canonical_end, -1)])].join(" — ")
    : [item.starts_at, item.ends_at].filter(Boolean).map(value => value.replace("T", " ")).join(" — ");
  const content = [element("h3", item.title), element("p", dates)];
  if (item.cancelled) content.push(element("p", "Встреча отменена"));
  if (item.read_only) content.push(element("p", meetingDuration(item)));
  if (item.organizer) content.push(element("p", "Организатор: " + item.organizer));
  const join = conferenceLink(item.join_url);
  if (join) content.push(join);
  const calendarValues = [];
  for (const [label, value] of [["Участники", item.attendees], ["Место / сервис", item.venue],
    ["Описание", item.description], ["Связанные материалы", "Нет связанных материалов"]]) {
    const row = element("div");
    const detail = element("p", value || "—");
    row.append(element("strong", label), detail);
    if (label === "Место / сервис" || label === "Описание") {
      renderMeetingDetail(detail, value);
      calendarValues.push(detail);
    }
    content.push(row);
  }
  const cancel = control("Отменить встречу", () => confirmMeetingCancellation(item));
  cancel.classList.add("meeting-danger");
  dialog(item.cancelled ? "Отменённая встреча" : ended ? "Прошедшая встреча" : "Карточка встречи", content,
         item.cancelled || ended ? [] : item.fixtureEventId && state.calendarFixture && !item.all_day ? fixtureMeetingActions(item)
           : item.read_only ? [] : [control("Редактировать", () => showMeetingEditor(item)), cancel]);
  if (item.source === "Google Calendar" && !item.fixtureEventId) {
    calendarValues.forEach(detail => { detail.textContent = "Загрузка…"; });
    request("/api/workspace/google_calendar_event?" + new URLSearchParams({id: item.id})).then(({venue, description}) => {
      renderMeetingDetail(calendarValues[0], venue);
      renderMeetingDetail(calendarValues[1], description);
    }).catch(error => {
      calendarValues.forEach(detail => { detail.textContent = "Не удалось загрузить из Google Calendar. " + error.message; });
    });
  }
}

function showTaskEditor() {
  dialog("Создание задачи", [
    field("Формулировка задачи", "title", "", "text", true),
    field("Поручитель", "assigner", "Я"),
    field("Срок исполнения", "due", "", "date"),
    field("Личная задача", "personal", true, "checkbox"),
    element("p", "Источник: Neuroday"),
  ], [control("Сохранить", null, { submit: true })],
  (data) => sendWorkflow("create", { title: data.title, assigner: data.assigner,
    due: data.due, visibility: data.personal === "on" ? "personal" : "work" }));
}

function showGoogleTaskEditor() {
  const requestId = crypto.randomUUID();
  const lists = workflow.data.googleTaskCreateLists;
  const listSelect = element("select");
  listSelect.name = "listId";
  listSelect.required = true;
  for (const list of lists) {
    const option = element("option", list.title);
    option.value = list.id;
    listSelect.append(option);
  }
  const listLabel = element("label", "Список Google Tasks");
  listLabel.className = "field";
  listLabel.append(listSelect);
  const parentSelect = element("select");
  parentSelect.name = "parentId";
  const parentLabel = element("label", "Родительская задача");
  parentLabel.className = "field";
  parentLabel.append(parentSelect);
  const tasks = workflow.data.tasks;
  const showParents = () => {
    parentSelect.replaceChildren(element("option", "Без родительской задачи"));
    parentSelect.options[0].value = "";
    for (const task of tasks) {
      if (task.googleTask?.list_id !== listSelect.value
          || task.googleTask.assigned || task.status === "Отменено") continue;
      const option = element("option", task.title);
      option.value = task.id;
      parentSelect.append(option);
    }
  };
  listSelect.addEventListener("change", showParents);
  showParents();
  dialog("Создание задачи в Google Tasks", [listLabel, parentLabel,
    field("Название", "title", "", "text", true), field("Описание", "notes", "", "textarea"),
    field("Срок исполнения", "due", "", "date")], [control("Создать в Google Tasks", null, {submit: true})],
    ({parentId, ...data}) => sendGoogleTask({
      ...data, action: "create", requestId, ...(parentId ? {parentId: Number(parentId)} : {}),
    }));
}

function sendGoogleTask(operation) {
  return request(state.tasksFixture ? "/api/fixture/google-tasks" : "/api/integrations/google-tasks/task", {
    method: "POST", csrf: true, data: operation,
  });
}

function editGoogleTask(item) {
  const requestId = crypto.randomUUID();
  const original = {title: item.title, notes: item.googleTask.notes || "", due: item.due || ""};
  dialog("Редактирование задачи Google Tasks", [field("Название", "title", original.title, "text", true),
    field("Описание", "notes", original.notes, "textarea"),
    field("Срок исполнения", "due", original.due, "date")], [control("Сохранить", null, {submit: true})],
    data => {
      const changes = Object.entries(data).filter(([name, value]) => value !== original[name]);
      if (changes.length) return sendGoogleTask({...Object.fromEntries(changes),
        action: "patch", requestId, id: item.id, version: item.version});
    });
}

function fixtureListPicker(lists, selected) {
  const wrapper = element("label", "Список Google Tasks");
  wrapper.className = "field";
  const select = element("select");
  select.name = "listId";
  select.required = true;
  for (const list of lists) {
    const option = element("option", list.title);
    option.value = list.id;
    select.append(option);
  }
  if (selected) select.value = selected;
  wrapper.append(select);
  return wrapper;
}

function editFixtureTaskList(list) {
  const requestId = crypto.randomUUID();
  dialog(list ? "Переименовать список" : "Новый список Google Tasks",
    [field("Название списка", "title", list?.title, "text", true)],
    [control("Сохранить", null, {submit: true})], data => sendGoogleTask(list
      ? {...data, requestId, action: "rename_list", listId: list.id, revision: list.revision}
      : {...data, requestId, action: "create_list"}));
}

function moveFixtureTask(item) {
  const requestId = crypto.randomUUID();
  const picker = fixtureListPicker(workflow.data.googleTaskLists, item.googleTask.list_id);
  const select = picker.querySelector("select");
  const fieldset = element("label", "Родительская задача");
  fieldset.className = "field";
  const parent = element("select");
  parent.name = "parentId";
  fieldset.append(parent);
  const refreshParents = (selected = "") => {
    const none = element("option", "Без родительской задачи");
    none.value = "";
    parent.replaceChildren(none);
    for (const task of workflow.data.tasks) {
      if (task.id === item.id || task.status === "Отменено" || task.googleTask?.assigned
          || task.googleTask?.list_id !== select.value) continue;
      const option = element("option", task.title);
      option.value = task.id;
      parent.append(option);
    }
    parent.value = [...parent.options].some(option => option.value === selected) ? selected : "";
  };
  select.addEventListener("change", () => refreshParents());
  refreshParents(String(item.googleTask.parent_id ?? ""));
  dialog("Перемещение тестовой задачи", [picker, fieldset],
    [control("Переместить", null, {submit: true})], data => sendGoogleTask({
      listId: data.listId, parentId: data.parentId ? Number(data.parentId) : null,
      action: "move", requestId, id: item.id, version: item.version,
    }));
}

function taskIcon(action, label, callback) {
  const button = control("", callback);
  button.classList.add("task-icon");
  button.setAttribute("aria-label", label);
  button.title = label;
  const icon = element("img");
  icon.alt = "";
  icon.src = "/workday/task-" + action + ".svg";
  button.append(icon);
  return button;
}

function editTaskRow(row, item, { protocol = false, titleOnly = false } = {}) {
  if (document.querySelector(".workflow-table tr[data-editing]")) {
    showNotice("Сохраните или отмените текущее редактирование.");
    return;
  }
  row.dataset.editing = "";
  const cells = Array.from(row.cells);
  const original = cells.map(cell => Array.from(cell.childNodes));
  const status = cells[0].querySelector("input");
  const wasDisabled = status.disabled;
  status.disabled = true;
  const restore = () => {
    cells.forEach((cell, index) => cell.replaceChildren(...original[index]));
    status.disabled = wasDisabled;
    if (verify) {
      cells[0].colSpan = 1;
      for (const cell of cells.slice(1)) cell.hidden = false;
    }
    delete row.dataset.editing;
  };
  const verify = !protocol && !titleOnly && item.status === pendingStatus;
  const form = element("form");
  form.className = "row-actions";
  form.id = "task-row-edit-" + item.id;
  let base = item;
  const entries = new Map();
  const input = (index, label, name, value, type = "text", required = false) => {
    const entry = field(label, name, value, type, required).querySelector("input");
    entry.setAttribute("aria-label", label);
    entry.setAttribute("form", form.id);
    cells[index].replaceChildren(entry);
    entries.set(name, entry);
    return entry;
  };
  const title = input(1, "Название задачи", "title", item.title, "text", true);
  if (!titleOnly) {
    const due = input(protocol ? 3 : 2, "Срок исполнения", "due", item.due, "date");
    if (protocol) input(2, "Исполнитель", "assignee", item.assignee);
    else input(3, "Поручитель", "assigner", item.assigner, "text", verify);
    if (verify) {
      const noDue = field("Подтверждаю отсутствие срока", "no_due", false, "checkbox");
      const box = noDue.querySelector("input");
      box.addEventListener("change", () => { if (box.checked) due.value = ""; });
      due.addEventListener("change", () => { if (due.value) box.checked = false; });
      form.append(noDue);
    }
  }
  const save = control(verify ? "Подтвердить задачу" : "Сохранить", null, { submit: true });
  const refresh = () => {
    if (state.section === "home") return loadDay();
    return loadRows();
  };
  const cancel = control("Отмена", () => {
    restore();
    void refresh();
  });
  const feedback = element("div");
  feedback.setAttribute("role", "status");
  feedback.className = "row-edit-feedback";
  form.append(save, cancel, feedback);
  const noDue = form.querySelector('[name="no_due"]');
  let needsReview = false;
  async function reviewConflict() {
    feedback.textContent = "Задача изменилась. Ваш черновик сохранён. Получаем актуальную версию…";
    try {
      const result = await request("/api/workspace", {calendarView: "none"});
      const latest = result.tasks.find(task => task.id === item.id);
      if (!latest || verify && latest.status !== pendingStatus) {
        feedback.textContent = "Задача недоступна для этого действия. Черновик оставлен в строке.";
        return;
      }
      const summary = element("p", "Актуальная версия на сервере:");
      const values = element("ul");
      for (const [name, entry] of entries) {
        values.append(element("li", entry.getAttribute("aria-label") + ": " + (latest[name] || "—")));
      }
      const continueEditing = control("Продолжить с актуальной версией", () => {
        for (const [name, entry] of entries) {
          if (entry.value === base[name] && !(name === "due" && noDue?.checked)) entry.value = latest[name];
        }
        base = latest;
        needsReview = false;
        save.disabled = false;
        feedback.textContent = "Проверьте черновик и нажмите «Сохранить» или «Отмена».";
      });
      feedback.replaceChildren(summary, values, continueEditing);
    } catch {
      feedback.replaceChildren(element("p", "Не удалось загрузить актуальную версию. Черновик сохранён."),
        control("Повторить загрузку", () => void reviewConflict()));
    }
  }
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (save.disabled || needsReview) return;
    const values = new FormData(form);
    for (const entry of entries.values()) entry.readOnly = true;
    save.disabled = cancel.disabled = true;
    if (noDue) noDue.disabled = true;
    feedback.textContent = "";
    try {
      await sendWorkflow(verify ? "verify" : "edit", {
        id: item.id, version: base.version, title: values.get("title"),
        due: values.get("due") ?? base.due, assigner: values.get("assigner") ?? base.assigner,
        assignee: values.get("assignee") ?? base.assignee, no_due: values.has("no_due"),
      });
      restore();
      await refresh();
    } catch (error) {
      if (error.status === 409) {
        needsReview = true;
        await reviewConflict();
      } else {
        feedback.textContent = error.message;
      }
    } finally {
      for (const entry of entries.values()) entry.readOnly = false;
      save.disabled = needsReview;
      cancel.disabled = false;
      if (noDue) noDue.disabled = false;
    }
  };
  if (verify) {
    form.classList.add("verification-fields");
    const fields = element("div");
    fields.className = "verification-inputs";
    for (const entry of entries.values()) {
      const label = element("label", entry.getAttribute("aria-label"));
      label.className = "field";
      label.append(entry);
      fields.append(label);
    }
    form.prepend(fields);
    cells[0].colSpan = cells.length;
    for (const cell of cells.slice(1)) cell.hidden = true;
    cells[0].replaceChildren(form);
  } else {
    cells.at(-1).replaceChildren(form);
  }
  title.focus();
}

function taskTitle(item, protocol = false, parentTitles) {
  const title = element("span", item.title);
  if (item.googleTask) {
    const detail = element("small", [item.googleTask.list_title, item.googleTask.notes].filter(Boolean).join(" · "));
    const parent = parentTitles?.get(item.googleTask.parent_id);
    if (parent) {
      title.prepend(document.createTextNode("↳ "));
      title.title = "Подзадача: " + parent;
    }
    const summary = element("div");
    summary.append(title);
    if (detail.textContent) summary.append(element("br"), detail);
    return summary;
  }
  title.addEventListener("dblclick", () => editTaskRow(title.closest("tr"), item, { protocol, titleOnly: true }));
  return title;
}

function taskActions(item, protocol = false) {
  const actions = element("div");
  actions.className = "row-actions";
  if (item.googleTask) {
    if (item.googleTask.editable) {
      actions.append(taskIcon("edit", "Редактировать", () => editGoogleTask(item)));
      if (workflow.data?.googleTasksFixture && item.status !== "Отменено") {
        actions.append(control("Переместить", () => moveFixtureTask(item)));
        actions.append(taskIcon("delete", "Удалить тестовую задачу", () => {
          const requestId = crypto.randomUUID();
          dialog("Удаление тестовой задачи", [element("p", item.title)],
            [control("Подтвердить удаление", null, {submit: true})], () => sendGoogleTask({
              action: "delete", requestId, id: item.id, version: item.version, confirmed: true,
            }));
        }));
      }
    }
    return actions;
  }
  const label = !protocol && item.status === pendingStatus ? "Проверить" : "Редактировать";
  actions.append(taskIcon("edit", label, () => editTaskRow(actions.closest("tr"), item, { protocol })));
  if (!protocol) actions.append(taskIcon("delete", "Удалить", () => deleteTask(item)));
  return actions;
}

function deleteTask(item) {
  dialog("Удаление задачи", [element("p", `Удалить задачу «${item.title}»?`),
    element("p", "Это действие нельзя отменить.")], [control("Удалить", null, { submit: true })],
    () => sendWorkflow("delete", { id: item.id, version: item.version }));
}

async function changeTaskStatus(item, checkbox) {
  checkbox.disabled = true;
  try {
    const status = checkbox.checked ? doneStatus : "В работе";
    if (item.googleTask) await sendGoogleTask({action: "patch", requestId: crypto.randomUUID(),
      id: item.id, version: item.version, status});
    else await sendWorkflow("status", {id: item.id, version: item.version, status});
    await loadRows();
  } catch (error) {
    checkbox.checked = !checkbox.checked;
    checkbox.disabled = false;
    showNotice(error.message);
  }
}

function statusCheck(item) {
  const checkbox = element("input");
  checkbox.type = "checkbox";
  checkbox.setAttribute("aria-label", "Выполнено: " + item.title);
  checkbox.checked = item.status === doneStatus;
  checkbox.disabled = (item.googleTask && !item.googleTask.editable) || item.status === pendingStatus || item.status === "Отменено";
  checkbox.addEventListener("change", () => void changeTaskStatus(item, checkbox));
  return checkbox;
}

function table(columns, rows) {
  const wrapper = element("div");
  wrapper.className = "workflow-table";
  wrapper.tabIndex = 0;
  wrapper.setAttribute("role", "region");
  wrapper.setAttribute("aria-label", "Таблица задач. При необходимости прокрутите по горизонтали.");
  const result = element("table");
  const head = element("thead");
  const headerRow = element("tr");
  for (const name of columns) {
    const label = element("th", name);
    label.scope = "col";
    headerRow.append(label);
  }
  head.append(headerRow);
  result.append(head, tableBody(rows));
  wrapper.append(result);
  return wrapper;
}

function tableBody(rows) {
  const body = element("tbody");
  for (const values of rows) {
    const row = element("tr");
    for (const value of values) {
      const cell = element("td");
      cell.append(value instanceof Node ? value : String(value));
      row.append(cell);
    }
    body.append(row);
  }
  return body;
}

function dueGroup(due, today, tomorrow) {
  if (!due) return ["3", "Без срока"];
  if (due < today) return ["0", "Просроченные"];
  if (due === today) return ["1", "Сегодня"];
  if (due === tomorrow) return ["2", "Завтра"];
  return ["2:" + due, displayTaskDate(due)];
}

function taskGroupBody(columns, key, label, rows) {
  const body = tableBody(rows);
  const heading = element("tr");
  heading.className = "task-group-heading";
  const cell = element("th");
  cell.colSpan = columns;
  const update = () => {
    const open = !workflow.collapsed.has(key);
    button.setAttribute("aria-expanded", String(open));
    for (const row of body.rows) if (row !== heading) row.hidden = !open;
  };
  const button = control(label, () => {
    if (!workflow.collapsed.delete(key)) workflow.collapsed.add(key);
    update();
  });
  button.setAttribute("aria-label", label);
  cell.append(button);
  heading.append(cell);
  body.prepend(heading);
  update();
  return body;
}

function renderTasks() {
  const target = byId("task-groups");
  if (target.querySelector("[data-editing]")) return;
  target.replaceChildren();
  if (!workflow.data) return;
  const search = byId("task-search").value.trim().toLowerCase();
  const source = byId("task-source").value;
  const listSelect = byId("google-task-list");
  const selectedList = listSelect.value;
  const lists = workflow.data.googleTaskLists || [];
  listSelect.replaceChildren(element("option", "Все списки"), ...lists.map(list => {
    const option = element("option", list.title);
    option.value = list.id;
    return option;
  }));
  listSelect.options[0].value = "";
  listSelect.value = lists.some(list => list.id === selectedList) ? selectedList : "";
  byId("google-task-list-field").hidden = !lists.length;
  const groups = new Map();
  const bySource = byId("task-grouping").value === "source";
  const today = calendarDateKey(new Date(), calendarActiveZone());
  const tomorrow = calendarShiftDate(today, 1);
  const sourceOrder = ["Google Tasks", "Telegram", "MYmeet", "Neuroday"];
  const titles = new Map(workflow.data.tasks.map(task => [task.id, task.title]));
  const visible = workflow.data.tasks.filter(item =>
    visibleSpace(item) && (!source || item.source === source)
    && (!listSelect.value || item.googleTask?.list_id === listSelect.value)
    && item.title.toLowerCase().includes(search)
    && (workflow.tab !== "current" || item.status === "В работе")
    && (workflow.tab !== "pending" || item.status === pendingStatus)
    && (workflow.tab !== "undated" || !item.due && item.status === "В работе"));
  const visibleById = new Map(visible.map(item => [item.id, item]));
  const children = new Map();
  for (const item of visible) {
    const parent = visibleById.get(item.googleTask?.parent_id);
    if (!parent?.googleTask || parent === item || parent.googleTask.list_id !== item.googleTask.list_id) continue;
    if (!children.has(parent.id)) children.set(parent.id, []);
    children.get(parent.id).push(item);
  }
  const nested = new Set([...children.values()].flat().map(item => item.id));
  const rendered = new Set();
  for (const item of [...visible.filter(item => !nested.has(item.id)), ...visible]) {
    if (rendered.has(item.id)) continue;
    const rank = sourceOrder.indexOf(item.source);
    const [key, label] = bySource
      ? [(rank < 0 ? sourceOrder.length : rank) + ":" + item.source, item.source]
      : dueGroup(item.due, today, tomorrow);
    if (!groups.has(key)) groups.set(key, { label, rows: [] });
    const rows = groups.get(key).rows;
    const pending = [item];
    while (pending.length) {
      const row = pending.pop();
      if (rendered.has(row.id)) continue;
      rendered.add(row.id);
      rows.push([statusCheck(row), taskTitle(row, false, titles), displayTaskDate(row.due),
        row.assigner || "—", row.source, taskActions(row)]);
      const descendants = children.get(row.id) || [];
      for (let index = descendants.length - 1; index >= 0; index--) pending.push(descendants[index]);
    }
  }
  if (workflow.data.googleTasksFixture) {
    const toolbar = element("div");
    toolbar.className = "workflow-toolbar";
    toolbar.append(control("Обновить тестовые списки", async () => {
      try {
        await sendGoogleTask({action: "refresh"});
        await loadRows();
      } catch (error) {
        showNotice(error.message);
      }
    }), control("Создать список", () => editFixtureTaskList()));
    const selected = lists.find(list => list.id === listSelect.value);
    if (selected?.revision) toolbar.append(control("Переименовать список", () => editFixtureTaskList(selected)));
    target.append(toolbar);
  }
  if (workflow.data.googleTasksCreate && workflow.data.googleTaskLists.length) {
    target.append(control("Создать в Google Tasks", showGoogleTaskEditor));
  }
  if (!groups.size) {
    target.append(element("p", "Подходящих задач пока нет."));
    return;
  }
  const columns = ["Статус","Задача","Срок","Поручитель","Источник","Действия"];
  const wrapper = table(columns, []);
  const result = wrapper.querySelector("table");
  result.tBodies[0].remove();
  for (const key of [...groups.keys()].sort()) {
    const { label, rows } = groups.get(key);
    result.append(taskGroupBody(columns.length, (bySource ? "source:" : "due:") + key, label, rows));
  }
  target.append(wrapper);
}

function assignmentEditor(item) {
  const updating = Boolean(item);
  dialog(updating ? "Редактирование поручения" : "Новое поручение", [
    field("Название", "title", item?.title, "text", true),
    field("Исполнитель", "assignee", item?.assignee, "text", !updating),
    field("Поручитель", "assigner", item?.assigner || (updating ? "" : "Я")),
    field("Срок исполнения", "due", item?.due, "date"),
  ], [control("Сохранить", null, {submit: true})], data => sendWorkflow(updating ? "edit" : "create",
    updating ? {...data, id: item.id, version: item.version} : {...data, visibility: "work"}));
}

function renderAssignments() {
  const target = byId("assignment-rows");
  const rows = (workflow.data?.tasks || [])
    .filter(item => visibleSpace(item) && !item.googleTask
      && (item.protocol || item.assignee || item.assigner && item.assigner !== "Я"))
    .map(item => [statusCheck(item), item.title, item.assigner || "—", item.assignee || "—",
      displayTaskDate(item.due), item.status, item.status === pendingStatus
        ? control("Проверить", () => { setSection("tasks"); byId("task-view").querySelector('[data-task-tab="pending"]').click(); })
        : taskIcon("edit", "Редактировать", () => assignmentEditor(item))]);
  target.replaceChildren(rows.length
    ? table(["Готово", "Поручение", "Поручитель", "Исполнитель", "Срок", "Статус", "Действия"], rows)
    : element("p", "Подходящих поручений пока нет."));
}

function renderProtocols() {
  const target = byId("protocol-groups");
  if (target.querySelector("[data-editing]")) return;
  const navigation = byId("protocol-filters");
  target.replaceChildren();
  navigation.replaceChildren();
  if (!workflow.data) return;
  const protocols = workflow.data.protocols;
  const series = [...new Set(protocols.map(item => item.series).filter(Boolean))];
  for (const [label, key] of [["Все совещания", ""], ...series.map(name => [name, "series:" + name]),
                              ["Разовые совещания", "once"]]) {
    const button = control(label, () => { workflow.protocol = key; renderProtocols(); });
    button.setAttribute("aria-pressed", String(workflow.protocol === key));
    navigation.append(button);
  }
  const includeDone = byId("include-completed").checked;
  const shown = protocols.filter(item => !workflow.protocol || workflow.protocol === "id:" + item.id
    || item.series && workflow.protocol === "series:" + item.series || !item.series && workflow.protocol === "once");
  let onceHeading = false;
  for (const protocol of shown) {
    if (!protocol.series && !onceHeading) {
      onceHeading = true;
      target.append(element("h2", "Разовые совещания"));
    }
    const block = element("section");
    block.className = "protocol-block";
    const header = element("header");
    header.className = "protocol-block-heading";
    header.append(element("h3", (protocol.series || protocol.title) + " · " + displayTaskDate(protocol.meeting_date)));
    if (protocol.organizer) header.append(element("p", `Организатор: ${protocol.organizer}`));
    block.append(header);
    const tasks = workflow.data.tasks.filter(item => item.protocol === protocol.id && (includeDone || item.status !== doneStatus));
    if (tasks.length) {
      block.append(table(["","Задача","Исполнитель","Срок","Действия"], tasks.map(item => [
        statusCheck(item), taskTitle(item, true), item.assignee || "—", displayTaskDate(item.due), taskActions(item, true),
      ])));
    } else block.append(element("p", "Задач для этого фильтра нет."));
    target.append(block);
  }
  if (!shown.length) target.append(element("p", "Протоколов пока нет."));
}

async function loadWorkflowSection(section, version) {
  try {
    const current = () => version === state.loadVersion && section === state.section;
    const week = section === "schedule" ? calendarMonday() : null;
    const view = week ? {calendarView: "week", calendarWeek: week} : {calendarView: "none"};
    let data = await request("/api/workspace", view);
    if (!current()) return;
    if (week && data.calendarTimezone) {
      const actualWeek = calendarMonday(data.calendarTimezone);
      if (week !== actualWeek) data = await request("/api/workspace", {...view, calendarWeek: actualWeek});
    }
    if (!current()) return;
    workflow.data = data;
    if (section === "schedule") {
      state.calendarSync = Boolean(data.calendarSync);
      renderCalendar(data.schedule, data.birthdays, data.calendarTimezone);
      const history = byId("cancelled-meetings");
      const entries = (data.cancelledSchedule || []).filter(visibleSpace);
      history.hidden = !entries.length;
      byId("cancelled-meeting-list").replaceChildren(...entries.map(item => {
        const row = element("li");
        row.append(control(item.starts_at.replace("T", " ") + " · " + item.title,
          () => openMeeting({...item, cancelled: true})));
        return row;
      }));
    }
    else if (section === "tasks") renderTasks();
    else if (section === "assignments") renderAssignments();
    else renderProtocols();
  } catch (error) {
    if (version !== state.loadVersion) return;
    if (error.status === 401) await showSession({ linked: false });
    showNotice(error.message);
  }
}

byId("create-meeting").addEventListener("click", () => showMeetingEditor());
byId("fixture-calendar-create").addEventListener("click", () => showFixtureMeetingEditor());
byId("create-task").addEventListener("click", () => showTaskEditor());
byId("assignments-tab").addEventListener("click", () => void setSection("assignments"));
byId("assignment-create").addEventListener("click", () => assignmentEditor());
byId("protocols-tab").addEventListener("click", () => { workflow.protocol = ""; void setSection("protocols"); });
byId("include-completed").addEventListener("change", renderProtocols);
for (const id of ["task-search", "task-source"]) {
  byId(id).addEventListener("input", renderTasks);
}
byId("google-task-list").addEventListener("change", () => {
  byId("task-filters").open = false;
  byId("task-filters").querySelector("summary").focus();
  renderTasks();
});
byId("task-grouping").addEventListener("change", () => {
  byId("task-grouping-label").textContent = byId("task-grouping").value === "source"
    ? "Группировка: по источнику" : "По срокам";
  byId("task-filters").open = false;
  renderTasks();
});
byId("task-filters").addEventListener("keydown", event => {
  if (event.key === "Escape" && byId("task-filters").open) {
    byId("task-filters").open = false;
    byId("task-filters").querySelector("summary").focus();
  }
});
for (const button of document.querySelectorAll("[data-task-tab]")) {
  button.addEventListener("click", () => {
    workflow.tab = button.dataset.taskTab;
    for (const tab of document.querySelectorAll("[data-task-tab]")) tab.setAttribute("aria-pressed", String(tab === button));
    renderTasks();
  });
}
