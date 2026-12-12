"use strict";

const regionalZones = [
  ["Москва", "Europe/Moscow"], ["Саратов", "Europe/Saratov"],
  ["Мурманск", "Europe/Moscow"], ["Норильск", "Asia/Krasnoyarsk"],
  ["Чукотка", "Asia/Anadyr"], ["Березники", "Asia/Yekaterinburg"],
];
const regionalClocks = regionalZones.map(([label, timeZone]) => {
  const item = document.createElement("div");
  const title = document.createElement("dt");
  title.textContent = label;
  const value = document.createElement("dd");
  const time = document.createElement("time");
  const sun = document.createElement("img");
  sun.src = "/workday/clock-sun.svg";
  sun.alt = "День";
  sun.width = 20;
  sun.height = 20;
  const moon = document.createElement("span");
  moon.className = "clock-moon";
  moon.setAttribute("role", "img");
  moon.setAttribute("aria-label", "Ночь");
  moon.textContent = "☾";
  sun.hidden = moon.hidden = true;
  value.append(time, sun, moon);
  const pick = document.createElement("button");
  pick.type = "button";
  pick.setAttribute("aria-label", "Выбрать часовой пояс: " + label);
  pick.setAttribute("aria-pressed", "false");
  pick.disabled = true;
  pick.addEventListener("click", () => void selectTimezone("manual", timeZone));
  item.append(title, value, pick);
  byId("regional-clock-list").append(item);
  return {time, sun, moon, pick, timeZone, formatter: new Intl.DateTimeFormat("ru-RU", {
    timeZone, hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  })};
});

function renderRegionalClocks(now = new Date()) {
  for (const {time, sun, moon, formatter} of regionalClocks) {
    const value = formatter.format(now);
    const hour = Number(value.slice(0, 2));
    const daytime = hour >= 6 && hour < 18;
    time.textContent = value;
    time.dateTime = value;
    sun.hidden = !daytime;
    moon.hidden = daytime;
  }
}

function browserTimezone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch {
    return "";
  }
}

function normalizedTimezone(zone) {
  try {
    return new Intl.DateTimeFormat("ru", {timeZone: zone}).resolvedOptions().timeZone;
  } catch {
    return zone;
  }
}

function scheduleZone() {
  return workspacePreferences?.effectiveTimezone || workspacePreferences?.timezone || browserTimezone() || "UTC";
}

function timezoneOffset(zone, now = new Date()) {
  const part = new Intl.DateTimeFormat("en", {timeZone: zone, timeZoneName: "shortOffset"})
    .formatToParts(now).find(part => part.type === "timeZoneName");
  return part?.value.replace("GMT", "UTC") || "UTC";
}

function updateTimezoneLabels(now = new Date(), deviceChanged = false) {
  const zone = scheduleZone();
  const mode = workspacePreferences?.timezoneMode || "auto";
  const canonical = normalizedTimezone(zone);
  const city = regionalZones.find(([, key]) => normalizedTimezone(key) === canonical)?.[0];
  const offset = timezoneOffset(zone, now);
  for (const id of ["regional-zone", "day-zone", "calendar-zone"]) {
    byId(id).textContent = "Расписание: " + offset;
  }
  byId("regional-mode").textContent = mode === "auto" ? "Автоматически" : "Вручную";
  for (const {pick, timeZone} of regionalClocks) {
    pick.disabled = !workspacePreferences;
    pick.setAttribute("aria-pressed", String(Boolean(city) && normalizedTimezone(timeZone) === canonical));
  }
  for (const button of document.querySelectorAll("[data-clock-mode]")) {
    button.disabled = !workspacePreferences;
    button.setAttribute("aria-pressed", String(button.dataset.clockMode === mode));
  }
  const status = byId("regional-clock-status");
  const zoneLabel = zone === "Europe/Paris" ? "Париж" : zone.split("/").at(-1).replaceAll("_", " ");
  const message = workspacePreferences?.timezoneFallback ? "Пояс устройства недоступен · " + zone
    : deviceChanged ? "Пояс устройства изменился: " + offset
    : mode === "manual" ? (city || zone) + " · выбран вручную"
    : city ? "" : (zoneLabel + " · по настройкам устройства");
  status.textContent = message;
  status.hidden = !message;
}

let workspacePreferences = null;
let preferencePending = false;
let formRevision = null;
const preferenceForm = byId("preferences-form");
const navToggle = byId("toggle-workspace-nav");
const zoneField = preferenceForm.elements.timezone;
for (const [city, zone] of regionalZones) zoneField.add(new Option(city, zone));
let previousDeviceZone = "";

function setZoneFields(value) {
  const effective = value.effectiveTimezone || value.timezone;
  preferenceForm.elements.timezoneMode.value = value.timezoneMode;
  zoneField.querySelector("[data-other-zone]")?.remove();
  if (![...zoneField.options].some(option => option.value === effective)) {
    const other = new Option(effective, effective);
    other.dataset.otherZone = "";
    zoneField.add(other);
  }
  zoneField.value = effective;
  zoneField.disabled = value.timezoneMode !== "manual";
  byId("profile-timezone").textContent = "Часовой пояс: " + effective + " · " + timezoneOffset(effective);
}

async function selectTimezone(mode, timezone) {
  if (!workspacePreferences) return;
  const feedback = state.section === "settings" ? byId("preferences-feedback") : byId("regional-clock-status");
  await changeWorkspacePreferences(mode === "manual"
    ? {timezoneMode: mode, timezone}
    : {timezoneMode: mode, browserTimezone: browserTimezone() || null}, feedback, false, workspacePreferences.revision);
  if (state.section === "settings" && workspacePreferences) {
    setZoneFields(workspacePreferences);
    formRevision = workspacePreferences.revision;
  }
}

for (const button of document.querySelectorAll("[data-clock-mode]")) {
  button.addEventListener("click", () => {
    const menu = button.closest("details");
    if (button.dataset.clockMode === "manual" && workspacePreferences?.timezoneMode !== "manual") {
      showNotice("Выберите город нажатием на часы", byId("regional-clock-status"));
    } else if (button.dataset.clockMode === "auto") {
      void selectTimezone("auto");
    }
    menu.open = false;
  });
}

function applyWorkspacePreferences(value, fill = false) {
  const previousZone = scheduleZone();
  const previousHours = workspacePreferences && (workspacePreferences.workStart + workspacePreferences.workEnd);
  const changedDevice = Boolean(workspacePreferences?.timezoneMode === "auto" && value.timezoneMode === "auto"
    && previousZone !== (value.effectiveTimezone || value.timezone));
  workspacePreferences = value;
  updateTimezoneLabels(new Date(), changedDevice);
  if ((previousZone !== scheduleZone() || (previousHours !== value.workStart + value.workEnd))
      && typeof refreshScheduleTimezone === "function") refreshScheduleTimezone();
  byId("workspace").classList.toggle("workspace-nav-collapsed", value.navCollapsed);
  navToggle.setAttribute("aria-expanded", String(!value.navCollapsed));
  navToggle.title = value.navCollapsed ? "Показать меню" : "Свернуть меню";
  navToggle.setAttribute("aria-label", navToggle.title);
  byId("account-name").textContent = value.name;
  if (!fill) return;
  formRevision = value.revision;
  for (const field of ["name", "workStart", "workEnd"]) {
    preferenceForm.elements[field].value = value[field];
  }
  setZoneFields(value);
}

function resetWorkspacePreferences() {
  workspacePreferences = null;
  previousDeviceZone = "";
  updateTimezoneLabels();
  formRevision = null;
  byId("workspace").classList.remove("workspace-nav-collapsed");
  navToggle.setAttribute("aria-expanded", "true");
  navToggle.title = "Свернуть меню";
  navToggle.setAttribute("aria-label", navToggle.title);
  navToggle.disabled = true;
  preferenceForm.reset();
  byId("profile-timezone").textContent = "";
  showNotice("", byId("preferences-feedback"));
}

async function loadWorkspacePreferences({ sync = false, fill = false } = {}) {
  const csrf = state.csrf;
  if (!csrf || preferencePending) return;
  try {
    const deviceZone = sync && !document.hidden ? browserTimezone() : "";
    const value = await request("/api/preferences", deviceZone
      ? { method: "POST", data: { browserTimezone: deviceZone }, csrf: true } : { csrf: true });
    if (csrf === state.csrf && !preferencePending) {
      if (workspacePreferences && workspacePreferences.revision > value.revision) return;
      applyWorkspacePreferences(value, fill);
      if (sync) previousDeviceZone = deviceZone;
      navToggle.disabled = false;
    }
  } catch (error) {
    if (fill && state.csrf === csrf) showNotice(error.message, byId("preferences-feedback"));
  }
}

async function changeWorkspacePreferences(changes, feedback, fill, revision = workspacePreferences?.revision) {
  if (!workspacePreferences || preferencePending || revision === null) return;
  const csrf = state.csrf;
  preferencePending = true;
  try {
    const value = await request("/api/preferences", { method: "POST", csrf: true,
      data: { ...changes, revision } });
    if (csrf === state.csrf) {
      applyWorkspacePreferences(value, fill);
      if (fill) showNotice("Настройки сохранены.", feedback);
    }
  } catch (error) {
    if (csrf === state.csrf) {
      if (error.status === 409) {
        const latest = await request("/api/preferences", { csrf: true }).catch(() => null);
        if (latest && csrf === state.csrf) applyWorkspacePreferences(latest);
      }
      if (csrf === state.csrf) showNotice(error.message, feedback);
    }
  } finally {
    preferencePending = false;
  }
}

navToggle.addEventListener("click", () => {
  if (workspacePreferences) {
    void changeWorkspacePreferences({ navCollapsed: !workspacePreferences.navCollapsed }, byId("notice"), false);
  }
});
preferenceForm.elements.timezoneMode.addEventListener("change", () => {
  if (preferenceForm.elements.timezoneMode.value === "auto") void selectTimezone("auto");
  else zoneField.disabled = false;
});
zoneField.addEventListener("change", () => void selectTimezone("manual", zoneField.value));
preferenceForm.addEventListener("submit", event => {
  event.preventDefault();
  const fields = Object.fromEntries(new FormData(preferenceForm));
  fields.timezone ??= workspacePreferences?.timezone ?? "";
  void changeWorkspacePreferences(fields, byId("preferences-feedback"), true, formRevision);
});

const updateDeviceTime = () => {
  if (document.hidden) return;
  const now = new Date();
  renderRegionalClocks(now);
  for (const id of ["regional-zone", "day-zone", "calendar-zone"]) {
    byId(id).textContent = "Расписание: " + timezoneOffset(scheduleZone(), now);
  }
  if (state.csrf && (state.section === "home" || state.section === "schedule")
      && state.scheduleDate && calendarDateKey(now, scheduleZone()) !== state.scheduleDate) {
    refreshScheduleTimezone();
  } else if (state.section === "schedule" && typeof updateCalendarTimeLine === "function") {
    updateCalendarTimeLine(byId("calendar-grid"), now);
  }
  if (state.csrf && workspacePreferences?.timezoneMode !== "manual" && browserTimezone() !== previousDeviceZone) {
    void loadWorkspacePreferences({sync: true});
  }
};
document.addEventListener("visibilitychange", updateDeviceTime);
window.addEventListener("focus", updateDeviceTime);
window.addEventListener("pageshow", updateDeviceTime);
window.setInterval(updateDeviceTime, 30_000);
renderRegionalClocks();
updateTimezoneLabels();
