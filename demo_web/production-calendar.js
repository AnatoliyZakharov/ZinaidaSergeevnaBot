"use strict";

function productionDate(value) {
  return localTimestamp(value).slice(0, 10);
}

function productionRange(start, days) {
  const params = new URLSearchParams({ start: productionDate(start), days });
  return request("/api/production-calendar?" + params);
}

function calendarLabel(day) {
  return day.kind === "working_weekend" && !day.shortened_hours ? "Рабочий выходной" : day.label;
}

async function addProductionToday(start) {
  const target = byId("production-today");
  target.hidden = true;
  const version = state.dayVersion;
  try {
    const result = await productionRange(start, 1);
    if (version !== state.dayVersion || state.section !== "home") return;
    const day = result.days[0];
    target.hidden = day.kind === "work" && !result.coverage;
    target.textContent = [day.kind !== "work" && calendarLabel(day), result.coverage].filter(Boolean).join(" · ");
  } catch {
    if (version !== state.dayVersion || state.section !== "home") return;
    target.hidden = false;
    target.textContent = "Производственный календарь временно недоступен.";
  }
}

async function addProductionWeek(start, grid) {
  const headers = [...grid.querySelectorAll("[data-production-date]")];
  const coverage = byId("production-coverage");
  coverage.hidden = true;
  const current = () => state.section === "schedule" && headers[0]?.isConnected;
  try {
    const result = await productionRange(start, 7);
    if (!current()) return;
    coverage.textContent = result.coverage;
    coverage.hidden = !result.coverage;
    const days = new Map(result.days.map(day => [day.date, day]));
    for (const header of headers) {
      const day = days.get(header.dataset.productionDate);
      if (!day || day.kind === "work") continue;
      header.parentElement.classList.toggle("calendar-day-off", !day.working);
      header.dataset.dayKind = day.kind;
      const annotation = element("span", day.kind === "shortened" ? "−1 ч" : calendarLabel(day));
      annotation.className = "production-day-label";
      annotation.title = day.label + (day.source ? " · " + day.source : "");
      if (day.kind === "shortened") annotation.setAttribute("aria-label", day.label);
      header.append(annotation);
    }
  } catch {
    if (!current()) return;
    coverage.hidden = false;
    coverage.textContent = "Производственный календарь временно недоступен.";
  }
}

async function loadCalendarSettings() {
  const select = byId("calendar-region");
  const save = byId("save-calendar-region");
  const feedback = byId("calendar-settings-feedback");
  select.disabled = save.disabled = true;
  feedback.textContent = "";
  try {
    const result = await request("/api/calendar-settings");
    select.replaceChildren(...result.regions.map(region => new Option(region, region)));
    select.value = result.region;
    select.disabled = save.disabled = false;
  } catch (error) {
    feedback.textContent = error.message;
  }
}

byId("settings-tab").addEventListener("click", () => void setSection("settings"));
byId("calendar-settings-form").addEventListener("submit", async event => {
  event.preventDefault();
  const select = byId("calendar-region");
  const save = byId("save-calendar-region");
  const feedback = byId("calendar-settings-feedback");
  select.disabled = save.disabled = true;
  try {
    const result = await request("/api/calendar-settings",
      { method: "POST", csrf: true, data: { region: select.value } });
    select.value = result.region;
    feedback.textContent = "Регион сохранён.";
  } catch (error) {
    feedback.textContent = error.message;
  } finally {
    select.disabled = save.disabled = false;
  }
});
