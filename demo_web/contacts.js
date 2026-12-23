"use strict";

const contactFields = [
  ["first_name", "Имя", "text", "given-name", true, 120],
  ["last_name", "Фамилия", "text", "family-name", false, 120],
  ["email", "Email", "email", "email", true, 254],
  ["phone", "Телефон", "tel", "tel", false, 64],
  ["telegram", "Telegram", "text", "off", false, 120],
];

function contactElement(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function contactButton(text, label, action, className) {
  const button = contactElement("button", text, className);
  button.type = "button";
  if (label) button.setAttribute("aria-label", label);
  if (action) button.addEventListener("click", action);
  return button;
}

function clearContacts() {
  const view = byId("contacts-view");
  view?.querySelector("dialog[open]")?.close();
  view?.replaceChildren();
}

async function loadContacts() {
  const view = byId("contacts-view");
  const session = state.csrf;
  const current = () => state.section === "contacts" && state.csrf === session && view.contains(search);
  const toolbar = contactElement("div", undefined, "contacts-toolbar");
  const search = contactElement("input");
  search.type = "search";
  search.placeholder = "Поиск по имени, email, телефону, Telegram";
  search.setAttribute("aria-label", "Поиск контактов");
  search.maxLength = 120;
  search.autocomplete = "off";
  const add = contactButton("+ Добавить контакт", "Добавить контакт", () => startEdit(), "quiet");
  toolbar.append(search, add);

  const wrap = contactElement("div", undefined, "contacts-table-scroll");
  const table = contactElement("table", undefined, "contacts-table");
  table.setAttribute("aria-label", "Список контактов");
  const header = table.createTHead().insertRow();
  for (const title of [...contactFields.map(([, label]) => label), "Действия"]) {
    const cell = contactElement("th", title);
    cell.scope = "col";
    header.append(cell);
  }
  const body = table.createTBody();
  wrap.append(table);
  const empty = contactElement("p", undefined, "contacts-empty");
  const notice = contactElement("p", undefined, "contacts-notice");
  notice.setAttribute("role", "status");
  notice.hidden = true;
  const dialog = contactElement("dialog", undefined, "contacts-delete-dialog");
  dialog.setAttribute("aria-labelledby", "contacts-delete-title");
  const editForm = contactElement("form");
  editForm.id = "contacts-edit-form";
  view.replaceChildren(toolbar, wrap, empty, notice, editForm, dialog);

  let generation = 0;
  let results = [];
  let editing = null;
  let saving = false;
  let searchTimer;
  const nameOf = (contact) => [contact.first_name, contact.last_name].filter(Boolean).join(" ");
  const feedback = (message) => showNotice(message, notice);

  function render() {
    body.replaceChildren();
    let focusInput;
    for (const contact of results) {
      if (editing?.contact?.id === contact.id) {
        focusInput = renderEditor();
      } else {
        renderContact(contact);
      }
    }
    if (editing && !editing.contact) focusInput = renderEditor();
    empty.hidden = Boolean(results.length || editing);
    empty.textContent = search.value.trim() ? "Контакты не найдены" : "У вас пока нет контактов";
    search.disabled = Boolean(editing);
    add.disabled = Boolean(editing);
    if (focusInput) focusInput.focus();
  }

  function renderContact(contact) {
    const row = body.insertRow();
    for (const [key] of contactFields) row.insertCell().textContent = contact[key] || "—";
    const actions = row.insertCell();
    actions.className = "contacts-actions";
    const pencil = contactButton("", `Редактировать контакт ${nameOf(contact)}`,
      () => startEdit(contact), "contacts-action");
    const icon = contactElement("img");
    icon.src = "/workday/contact-edit.svg";
    icon.alt = "";
    icon.width = 18;
    icon.height = 18;
    pencil.append(icon);
    const remove = contactButton("Удалить", `Удалить контакт ${nameOf(contact)}`,
      () => confirmDelete(contact, remove), "contacts-action");
    pencil.disabled = remove.disabled = Boolean(editing);
    actions.append(pencil, remove);
  }

  function renderEditor() {
    const row = body.insertRow();
    row.className = "contacts-edit-row";
    let first;
    for (const [key, label, type, autocomplete, required, maxLength] of contactFields) {
      const input = contactElement("input");
      Object.assign(input, { name: key, type, autocomplete, required, maxLength });
      input.setAttribute("form", editForm.id);
      input.setAttribute("aria-label", label);
      input.placeholder = key === "telegram" ? "@username" : label;
      input.value = editing.contact?.[key] || "";
      row.insertCell().append(input);
      first ??= input;
    }
    const actions = row.insertCell();
    actions.className = "contacts-actions";
    const save = contactButton("✓", "Сохранить контакт", undefined, "contacts-action");
    save.type = "submit";
    save.setAttribute("form", editForm.id);
    const cancel = contactButton("×", "Отменить редактирование", () => {
      if (saving) return;
      editing = null;
      feedback("");
      render();
      add.focus();
      void fetchContacts();
    }, "contacts-action");
    actions.append(save, cancel);
    const profileRow = body.insertRow();
    profileRow.className = "contacts-profile-row";
    const cell = profileRow.insertCell();
    cell.colSpan = contactFields.length + 1;
    const birthday = contactElement("fieldset");
    birthday.append(contactElement("legend", "Дата рождения (необязательно)"));
    for (const [key, label, min, max] of [
      ["birth_day", "День", 1, 31], ["birth_month", "Месяц", 1, 12], ["birth_year", "Год", 1, 9999],
    ]) {
      const field = contactElement("label", label);
      const input = contactElement("input");
      Object.assign(input, {name: key, type: "number", min, max, value: editing.contact?.[key] ?? ""});
      input.setAttribute("form", editForm.id);
      field.append(input);
      birthday.append(field);
    }
    const category = contactElement("fieldset");
    category.append(contactElement("legend", "Категория контакта"));
    for (const [value, caption] of [["work", "Рабочее"], ["personal", "Личное"]]) {
      const label = contactElement("label");
      const radio = contactElement("input");
      Object.assign(radio, {name: "category", type: "radio", value,
        checked: (editing.contact?.category ?? "personal") === value});
      radio.setAttribute("form", editForm.id);
      label.append(radio, caption);
      category.append(label);
    }
    cell.append(birthday, category);
    return first;
  }

  function startEdit(contact = null) {
    if (!current() || editing) return;
    clearTimeout(searchTimer);
    generation++;
    editing = { contact };
    feedback("");
    render();
  }

  async function fetchContacts() {
    const requestGeneration = ++generation;
    try {
      const data = await request(`/api/contacts?q=${encodeURIComponent(search.value.trim())}`, { csrf: true });
      if (!current() || requestGeneration !== generation) return;
      results = data.contacts;
      feedback("");
      render();
    } catch {
      if (!current() || requestGeneration !== generation) return;
      empty.hidden = true;
      feedback("Не удалось загрузить контакты. Повторите запрос.");
    }
  }

  editForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!editing || saving || !current()) return;
    saving = true;
    const fields = Object.fromEntries(new FormData(editForm));
    for (const key of ["birth_day", "birth_month", "birth_year"]) {
      fields[key] = fields[key] ? Number(fields[key]) : null;
    }
    const contact = editing.contact;
    const row = body.querySelector(".contacts-edit-row");
    const controls = [...row.querySelectorAll("input, button"), ...row.nextElementSibling.querySelectorAll("input")];
    controls.forEach((control) => { control.disabled = true; });
    feedback("");
    try {
      const result = await request(contact ? `/api/contacts/${contact.id}` : "/api/contacts", {
        method: contact ? "PATCH" : "POST",
        data: contact ? { ...fields, version: contact.version } : fields,
        csrf: true,
      });
      if (!current()) return;
      if (!contact) search.value = "";
      results = contact ? results.map((item) => item.id === contact.id ? result.contact : item)
        : [...results, result.contact];
      editing = null;
      render();
      await fetchContacts();
      if (current()) add.focus();
    } catch (error) {
      if (!current()) return;
      feedback(error.status === 409
        ? "Контакт изменился. Скопируйте свои изменения, отмените редактирование и откройте контакт снова."
        : "Не удалось сохранить контакт. Проверьте поля и повторите.");
    } finally {
      saving = false;
      controls.forEach((control) => { control.disabled = false; });
    }
  });

  function confirmDelete(contact, opener) {
    if (!current() || editing || dialog.open) return;
    const title = contactElement("h2", "Удалить контакт?");
    title.id = "contacts-delete-title";
    const description = contactElement("p", "Существующие встречи сохранятся.");
    const actions = contactElement("div", undefined, "contacts-delete-actions");
    const cancel = contactButton("Отмена", "", () => dialog.close(), "contacts-action");
    const remove = contactButton("Удалить", "", async () => {
      remove.disabled = cancel.disabled = true;
      try {
        await request(`/api/contacts/${contact.id}`, {
          method: "DELETE", data: { version: contact.version }, csrf: true,
        });
        if (!current()) return;
        dialog.close();
        results = results.filter((item) => item.id !== contact.id);
        render();
        await fetchContacts();
        if (current()) add.focus();
      } catch (error) {
        if (!current()) return;
        dialog.close();
        if (error.status === 409 || error.status === 404) await fetchContacts();
        if (current()) feedback("Не удалось удалить контакт. Проверьте список и повторите.");
      }
    }, "contacts-action");
    actions.append(remove, cancel);
    dialog.replaceChildren(title, description, actions);
    dialog.addEventListener("close", () => opener.focus(), { once: true });
    dialog.showModal();
    cancel.focus();
  }

  search.addEventListener("input", () => {
    clearTimeout(searchTimer);
    generation++;
    searchTimer = setTimeout(() => { if (current()) void fetchContacts(); }, 180);
  });
  await fetchContacts();
}
