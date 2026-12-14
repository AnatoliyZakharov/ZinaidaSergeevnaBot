"use strict";

const analyticsCounts = new Intl.NumberFormat("ru");
const analyticsFeatures = [
  ["tasks_used", "Задачи"],
  ["calendar_used", "Календарь"],
];

function analyticsElement(tag, content, className) {
  const node = document.createElement(tag);
  if (content !== undefined) node.textContent = content;
  if (className) node.className = className;
  return node;
}

function clearAdminAnalytics() {
  byId("admin-view")?.replaceChildren();
}

async function loadAdminAnalytics() {
  const view = byId("admin-view");
  const session = state.csrf;
  const label = analyticsElement("label", "Период", "admin-period");
  const period = analyticsElement("select");
  for (const [days, caption] of [[1, "Сегодня"], [7, "Последние 7 дней"], [30, "Последние 30 дней"]]) {
    const option = analyticsElement("option", caption);
    option.value = String(days);
    period.append(option);
  }
  period.value = "7";
  label.append(period);
  const toolbar = analyticsElement("div", undefined, "admin-toolbar");
  toolbar.append(analyticsElement("p", "Neuroday / Администрирование тестового контура"), label);
  const notice = analyticsElement("p");
  notice.setAttribute("role", "status");
  notice.hidden = true;
  const cards = analyticsElement("dl", undefined, "admin-kpis");
  const counts = {};
  for (const [key, caption] of [
    ["registeredAccounts", "Зарегистрированные пользователи"],
    ["activeAccounts", "Активные пользователи"],
    ["firstValue", "Первая польза"],
  ]) {
    const card = analyticsElement("div", undefined, "admin-card");
    counts[key] = analyticsElement("dd", "—");
    card.append(analyticsElement("dt", caption), counts[key]);
    cards.append(card);
  }
  const panels = analyticsElement("div", undefined, "admin-panels");
  const activity = analyticsElement("section", undefined, "admin-card admin-panel");
  const activityRows = analyticsElement("div", undefined, "admin-features");
  activity.append(analyticsElement("h2", "Активность по дням"), activityRows);
  const usage = analyticsElement("section", undefined, "admin-card admin-panel");
  const features = analyticsElement("div", undefined, "admin-features");
  usage.append(analyticsElement("h2", "Использование функций"), features);
  panels.append(activity, usage);
  const value = analyticsElement("section", undefined, "admin-card admin-first-value");
  value.append(analyticsElement("h2", "Получение первой пользы"),
    analyticsElement("p", "Первое успешное создание задачи или встречи командой помощнику."));
  view.replaceChildren(toolbar, notice, cards, panels, value);

  let version = 0;
  const current = () => state.csrf === session && !view.hidden && view.contains(period);
  const count = (value) => Number.isSafeInteger(value) && value >= 0 ? analyticsCounts.format(value) : "—";

  async function refresh() {
    const requestVersion = ++version;
    const days = Number(period.value);
    for (const node of Object.values(counts)) node.textContent = "—";
    features.replaceChildren();
    activityRows.replaceChildren();
    view.setAttribute("aria-busy", "true");
    showNotice("Загружаем данные…", notice);
    try {
      const path = state.adminAnalytics ? "/api/admin/analytics" : "/api/fixture/admin/analytics";
      const report = await request(`${path}?days=${days}`, { csrf: true });
      if (!current() || version !== requestVersion) return;
      if (report.days !== days) throw new Error("Период отчёта изменился.");
      for (const [key, node] of Object.entries(counts)) node.textContent = count(report[key]);
      const rows = analyticsElement("dl");
      for (const [key, caption] of analyticsFeatures) {
        const row = analyticsElement("div");
        row.append(analyticsElement("dt", caption), analyticsElement("dd", count(report.features?.[key])));
        rows.append(row);
      }
      features.replaceChildren(rows);
      const measured = Array.isArray(report.activity) ? report.activity : [];
      if (measured.length) {
        const activityList = analyticsElement("dl");
        for (const point of measured) {
          const row = analyticsElement("div");
          row.append(analyticsElement("dt", point.day), analyticsElement("dd", count(point.accounts)));
          activityList.append(row);
        }
        activityRows.replaceChildren(activityList);
      } else {
        activityRows.replaceChildren(analyticsElement("p", "Нет данных за выбранный период", "admin-empty"));
      }
      showNotice("", notice);
    } catch (error) {
      if (!current() || version !== requestVersion) return;
      showNotice(error.status === 401 || error.status === 403
        ? "Доступ к аналитике недоступен. Войдите в разрешённую учётную запись."
        : "Не удалось загрузить аналитику. Повторите выбор периода.", notice);
    } finally {
      if (current() && version === requestVersion) view.removeAttribute("aria-busy");
    }
  }

  period.addEventListener("change", () => void refresh());
  await refresh();
}
