"use strict";

const workflow = { data: null, tab: "current", protocol: "" };
const pendingStatus = "Требует верификации";
const doneStatus = "Выполнено";
const workflowDialog = byId("workflow-dialog");

function clearWorkflow() {
  workflow.data = null;
  workflow.protocol = "";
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
      workflowDialog.close();
      await loadRows();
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

function localTimestamp(date) {
  const adjusted = new Date(date.getTime() - date.getTimezoneOffset() * 60000);
  return adjusted.toISOString().slice(0, 16);
}

function showMeetingEditor(item = null) {
  const start = item ? new Date(item.starts_at) : new Date(calendarDay);
  if (!item) start.setHours(10, 0, 0, 0);
  const end = item?.ends_at ? new Date(item.ends_at) : new Date(start.getTime() + 3600000);
  dialog(item ? "Редактирование встречи" : "Создание встречи", [
    field("Название встречи", "title", item?.title, "text", true),
    field("Начало", "starts_at", localTimestamp(start), "datetime-local", true),
    field("Окончание", "ends_at", localTimestamp(end), "datetime-local", true),
    field("Участники", "attendees", item?.attendees),
    field("Место / сервис", "venue", item?.venue),
    field("Описание", "description", item?.description, "textarea"),
  ], [control("Сохранить", null, { submit: true })],
  (values) => sendWorkflow("meeting", { ...values, id: item?.id, version: item?.version }));
}

function openMeeting(item) {
  const ended = new Date(item.ends_at || item.starts_at) <= new Date();
  const content = [
    element("h3", item.title),
    element("p", [item.starts_at, item.ends_at].filter(Boolean).map(x => x.replace("T", " ")).join(" — ")),
  ];
  for (const [label, value] of [["Участники", item.attendees], ["Место / сервис", item.venue],
    ["Описание", item.description], ["Связанные материалы", "Нет связанных материалов"]]) {
    const row = element("div");
    row.append(element("strong", label), element("p", value || "—"));
    content.push(row);
  }
  dialog(ended ? "Прошедшая встреча" : "Карточка встречи", content,
         ended ? [] : [control("Редактировать", () => showMeetingEditor(item))]);
}

function showTaskEditor(item = null) {
  const verify = item?.status === pendingStatus;
  const action = verify ? "verify" : item ? "edit" : "create";
  const fields = [
    field("Формулировка задачи", "title", item?.title, "text", true),
    field("Поручитель", "assigner", item?.assigner || (item ? "" : "Я"), "text", verify),
    field("Срок исполнения", "due", item?.due || "", "date"),
    field("Подтверждаю отсутствие срока", "no_due", false, "checkbox"),
    field("Личная задача", "personal", !item || item.visibility === "personal", "checkbox"),
  ];
  const due = fields[2].querySelector("input");
  const noDue = fields[3].querySelector("input");
  noDue.addEventListener("change", () => { if (noDue.checked) due.value = ""; });
  due.addEventListener("change", () => { if (due.value) noDue.checked = false; });
  if (item?.protocol) {
    fields.push(control("MYmeet · Открыть исходный протокол", () => {
      workflowDialog.close();
      workflow.protocol = "id:" + item.protocol;
      void setSection("protocols");
    }));
  } else {
    fields.push(element("p", "Источник: " + (item?.source || "Neuroday")));
  }
  dialog(verify ? "Верификация задачи" : item ? "Редактирование задачи" : "Создание задачи", fields,
    [control(verify ? "Подтвердить задачу" : "Сохранить", null, { submit: true })],
    (data) => sendWorkflow(action, { title: data.title, assigner: data.assigner, due: data.due,
      no_due: data.no_due === "on", visibility: data.personal === "on" ? "personal" : "work",
      id: item?.id, version: item?.version }));
}

function deleteTask(item) {
  dialog("Удаление задачи", [element("p", `Удалить задачу «${item.title}»?`),
    element("p", "Это действие нельзя отменить.")], [control("Удалить", null, { submit: true })],
    () => sendWorkflow("delete", { id: item.id, version: item.version }));
}

async function changeTaskStatus(item, checkbox) {
  checkbox.disabled = true;
  try {
    await sendWorkflow("status", { id: item.id, version: item.version,
      status: checkbox.checked ? doneStatus : "В работе" });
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
  checkbox.disabled = item.status === pendingStatus || item.status === "Отменено";
  checkbox.addEventListener("change", () => void changeTaskStatus(item, checkbox));
  return checkbox;
}

function table(columns, rows) {
  const wrapper = element("div");
  wrapper.className = "workflow-table";
  const result = element("table");
  const head = element("thead");
  const headerRow = element("tr");
  for (const name of columns) {
    const label = element("th", name);
    label.scope = "col";
    headerRow.append(label);
  }
  head.append(headerRow);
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
  result.append(head, body);
  wrapper.append(result);
  return wrapper;
}

function renderTasks() {
  const target = byId("task-groups");
  target.replaceChildren();
  if (!workflow.data) return;
  const search = byId("task-search").value.trim().toLowerCase();
  const source = byId("task-source").value;
  const groups = new Map();
  for (const item of workflow.data.tasks) {
    if ((!byId("show-personal-tasks").checked && item.visibility === "personal")
        || source && item.source !== source || !item.title.toLowerCase().includes(search)) continue;
    if (workflow.tab === "current" && item.status !== "В работе"
        || workflow.tab === "pending" && item.status !== pendingStatus
        || workflow.tab === "undated" && (item.due || item.status !== "В работе")) continue;
    const group = byId("task-grouping").value === "source" ? item.source : item.due || "Без срока";
    if (!groups.has(group)) groups.set(group, []);
    const actions = element("div");
    actions.className = "row-actions";
    actions.append(control(item.status === pendingStatus ? "Проверить" : "Изменить", () => showTaskEditor(item)),
                   control("Удалить", () => deleteTask(item)));
    groups.get(group).push([statusCheck(item), item.title, item.due || "—",
      item.assigner || "—", item.source, actions]);
  }
  for (const [group, rows] of groups) {
    const details = element("details");
    details.className = "table-group";
    details.open = true;
    details.append(element("summary", group), table(["Статус","Задача","Срок","Поручитель","Источник","Действия"], rows));
    target.append(details);
  }
  if (!groups.size) target.append(element("p", "Подходящих задач пока нет."));
}

function renderProtocols() {
  const target = byId("protocol-groups");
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
    block.append(element("h3", protocol.series || protocol.title),
                 element("p", `Организатор: ${protocol.organizer} · ${protocol.meeting_date}`));
    const tasks = workflow.data.tasks.filter(item => item.protocol === protocol.id && (includeDone || item.status !== doneStatus));
    if (tasks.length) {
      block.append(table(["","Задача","Исполнитель","Срок","Дата встречи"], tasks.map(item => [
        statusCheck(item), item.title, item.assigner || "—", item.due || "—", protocol.meeting_date,
      ])));
    } else block.append(element("p", "Задач для этого фильтра нет."));
    target.append(block);
  }
  if (!shown.length) target.append(element("p", "Протоколов пока нет."));
}

async function loadWorkflowSection(section, version) {
  try {
    const data = await request("/api/workspace");
    if (version !== state.loadVersion || section !== state.section) return;
    workflow.data = data;
    if (section === "schedule") renderCalendar(data.schedule);
    else if (section === "tasks") renderTasks();
    else renderProtocols();
  } catch (error) {
    if (version !== state.loadVersion) return;
    if (error.status === 401) await showSession({ linked: false });
    showNotice(error.message);
  }
}

byId("create-meeting").addEventListener("click", () => showMeetingEditor());
byId("create-task").addEventListener("click", () => showTaskEditor());
byId("protocols-tab").addEventListener("click", () => { workflow.protocol = ""; void setSection("protocols"); });
byId("include-completed").addEventListener("change", renderProtocols);
for (const id of ["show-personal-tasks", "task-search", "task-source", "task-grouping"]) {
  byId(id).addEventListener("input", renderTasks);
}
for (const button of document.querySelectorAll("[data-task-tab]")) {
  button.addEventListener("click", () => {
    workflow.tab = button.dataset.taskTab;
    for (const tab of document.querySelectorAll("[data-task-tab]")) tab.setAttribute("aria-pressed", String(tab === button));
    renderTasks();
  });
}
