"use strict";

const byId = (id) => document.getElementById(id);
const state = {
  csrf: "",
  link: null,
  section: "tasks",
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
    const error = new Error("Запрос завершился ошибкой.");
    error.status = response.status;
    throw error;
  }
  return result;
}

function resetLink() {
  state.link = null;
  byId("command-value").textContent = "";
  byId("cli-command").textContent = "";
  byId("link-code").hidden = true;
  byId("actor-field").hidden = false;
  byId("start-link").hidden = false;
  byId("copy-command").textContent = "Копировать";
}

async function showSession(session) {
  showNotice("");
  resetLink();
  state.csrf = session.linked ? session.csrf : "";
  byId("link-screen").hidden = Boolean(session.linked);
  byId("workspace").hidden = !session.linked;
  byId("account").hidden = !session.linked;
  byId("account-name").textContent = session.linked ? session.name || "" : "";
  if (session.linked) {
    await loadRows();
  } else {
    state.loadVersion++;
    state.editing = null;
    if (byId("editor").open) byId("editor").close();
    byId("rows").replaceChildren();
    byId("search").value = "";
    byId("status-filter").value = "";
  }
}

async function startLink() {
  const actor = Number(byId("actor").value);
  if (actor !== 1 && actor !== 2) {
    showNotice("Сначала выберите демонстрационную учётную запись.");
    byId("actor").focus();
    return;
  }
  const button = byId("start-link");
  button.disabled = true;
  try {
    showNotice("");
    const link = await request("/api/link/start", { method: "POST", data: { actor } });
    state.link = link;
    const command = `/web_link ${link.code}`;
    byId("command-value").textContent = command;
    byId("cli-command").textContent =
      `python -m saas_demo telegram --db <путь_к_базе> --actor ${actor} --text '${command}'`;
    button.hidden = true;
    byId("actor-field").hidden = true;
    byId("link-code").hidden = false;
    byId("finish-link").focus();
  } catch {
    showNotice("Не удалось получить команду. Попробуйте ещё раз.");
  } finally {
    button.disabled = false;
  }
}

async function finishLink() {
  if (!state.link) return;
  const button = byId("finish-link");
  const link = state.link;
  button.disabled = true;
  byId("restart-link").disabled = true;
  try {
    showNotice("");
    await request("/api/link/finish", {
      method: "POST",
      data: { code: link.code, browser_secret: link.browser_secret },
    });
    await showSession(await request("/api/session"));
  } catch (error) {
    showNotice(error.status
      ? "Вход не подтверждён. Проверьте профиль и команду в симуляторе или получите новую команду."
      : "Соединение прервано. Проверьте локальный сервер.");
  } finally {
    button.disabled = false;
    byId("restart-link").disabled = false;
  }
}

async function copyCommand() {
  try {
    await navigator.clipboard.writeText(byId("command-value").textContent);
    byId("copy-command").textContent = "Скопировано";
  } catch {
    showNotice("Скопируйте команду вручную.");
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

function setSection(section) {
  const tasks = section === "tasks";
  state.section = section;
  byId("tasks-tab").setAttribute("aria-pressed", String(tasks));
  byId("schedule-tab").setAttribute("aria-pressed", String(!tasks));
  byId("detail-heading").textContent = tasks ? "Статус" : "Начало";
  byId("status-field").hidden = !tasks;
  showNotice("");
  void loadRows();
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
  } catch {
    showNotice("Не удалось выйти. Попробуйте ещё раз.");
  } finally {
    button.disabled = false;
  }
}

byId("start-link").addEventListener("click", startLink);
byId("finish-link").addEventListener("click", finishLink);
byId("restart-link").addEventListener("click", () => {
  resetLink();
  byId("actor").focus();
});
byId("copy-command").addEventListener("click", copyCommand);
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
