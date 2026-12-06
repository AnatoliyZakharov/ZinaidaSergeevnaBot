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
  item.append(title, value);
  byId("regional-clock-list").append(item);
  return [time, sun, moon, new Intl.DateTimeFormat("ru-RU", {
    timeZone, hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  })];
});

function renderRegionalClocks(now = new Date()) {
  for (const [time, sun, moon, formatter] of regionalClocks) {
    const value = formatter.format(now);
    const hour = Number(value.slice(0, 2));
    const daytime = hour >= 6 && hour < 18;
    time.textContent = value;
    time.dateTime = value;
    sun.hidden = !daytime;
    moon.hidden = daytime;
  }
}

let workspacePreferences = null;
let preferencePending = false;
let formRevision = null;
const preferenceForm = byId("preferences-form");
const navToggle = byId("toggle-workspace-nav");

function applyWorkspacePreferences(value, fill = false) {
  workspacePreferences = value;
  byId("workspace").classList.toggle("workspace-nav-collapsed", value.navCollapsed);
  navToggle.setAttribute("aria-expanded", String(!value.navCollapsed));
  navToggle.title = value.navCollapsed ? "Показать меню" : "Свернуть меню";
  navToggle.setAttribute("aria-label", navToggle.title);
  byId("account-name").textContent = value.name;
  if (!fill) return;
  formRevision = value.revision;
  for (const field of ["name", "workStart", "workEnd", "timezoneMode", "timezone"]) {
    preferenceForm.elements[field].value = value[field];
  }
  preferenceForm.elements.timezone.disabled = value.timezoneMode !== "manual";
  byId("profile-timezone").textContent = "Часовой пояс: " + value.timezone;
}

function resetWorkspacePreferences() {
  workspacePreferences = null;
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
    const deviceZone = sync && !document.hidden ? Intl.DateTimeFormat().resolvedOptions().timeZone : "";
    const value = await request("/api/preferences", deviceZone
      ? { method: "POST", data: { browserTimezone: deviceZone }, csrf: true } : { csrf: true });
    if (csrf === state.csrf && !preferencePending) {
      if (workspacePreferences && workspacePreferences.revision > value.revision) return;
      applyWorkspacePreferences(value, fill);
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
  preferenceForm.elements.timezone.disabled = preferenceForm.elements.timezoneMode.value !== "manual";
});
preferenceForm.addEventListener("submit", event => {
  event.preventDefault();
  const fields = Object.fromEntries(new FormData(preferenceForm));
  fields.timezone ??= workspacePreferences?.timezone ?? "";
  void changeWorkspacePreferences(fields, byId("preferences-feedback"), true, formRevision);
});

const updateDeviceTime = () => {
  if (!document.hidden) {
    renderRegionalClocks();
    if (state.csrf) void loadWorkspacePreferences({ sync: true });
  }
};
document.addEventListener("visibilitychange", updateDeviceTime);
window.addEventListener("pageshow", updateDeviceTime);
window.setInterval(updateDeviceTime, 60_000);
renderRegionalClocks();
