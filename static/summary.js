const waitEl = document.querySelector("#wait");
const errorEl = document.querySelector("#error");
const pivotWrap = document.querySelector("#pivot-wrap");
const headEl = document.querySelector("#head");
const bodyEl = document.querySelector("#body");
const metaEl = document.querySelector("#pivot-meta");
const filtersEl = document.querySelector("#filters");
const queryEl = document.querySelector("#query");

const state = {
  data: null,
  airports: new Set(),
  query: "",
  grouped: [],
};

const numberFormat = new Intl.NumberFormat("ru-RU");

queryEl.addEventListener("input", () => {
  state.query = queryEl.value.trim().toLowerCase();
  render();
});

document.querySelector("#csv").addEventListener("click", download);
document.querySelector("#refresh").addEventListener("click", () => load(true));

load(false);

async function load(refresh) {
  waitEl.hidden = false;
  errorEl.hidden = true;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 28000);
  try {
    const response = await fetch("/api/summary" + (refresh ? "?refresh=true" : ""), { signal: controller.signal });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.detail || "Сводка не собралась");
    state.data = payload;
    if (refresh) state.airports = new Set();
    waitEl.hidden = true;
    renderFilters();
    render();
    if (!refresh) watch(payload.built_at);
  } catch (error) {
    waitEl.hidden = true;
    errorEl.hidden = false;
    errorEl.textContent = error.name === "AbortError"
      ? "Сводка не успела загрузиться. Нажмите «Обновить»."
      : (error.message || "Сводка не собралась");
  } finally {
    clearTimeout(timer);
  }
}

function watch(seen) {
  for (const delay of [25000, 50000]) {
    setTimeout(async () => {
      try {
        const response = await fetch("/api/summary");
        if (!response.ok || !state.data) return;
        const payload = await response.json();
        if (!payload.built_at || payload.built_at === seen) return;
        seen = payload.built_at;
        state.data = payload;
        renderFilters();
        render();
      } catch (error) {
        return;
      }
    }, delay);
  }
}

function renderFilters() {
  const data = state.data;
  filtersEl.innerHTML = data.airports.map((airport) => {
    const on = state.airports.size === 0 || state.airports.has(airport.code);
    return `<button type="button" data-code="${airport.code}" class="${on ? "is-on" : ""}">${airport.code}</button>`;
  }).join("");
}

filtersEl.addEventListener("click", (event) => {
  const button = event.target.closest("button");
  if (!button) return;
  const code = button.dataset.code;
  if (state.airports.has(code) && state.airports.size === 1) {
    state.airports.clear();
  } else if (state.airports.size === 0) {
    state.airports = new Set([code]);
  } else if (state.airports.has(code)) {
    state.airports.delete(code);
  } else {
    state.airports.add(code);
  }
  renderFilters();
  render();
});

function render() {
  if (!state.data) return;
  const rows = group(filtered(state.data.rows));
  state.grouped = rows;
  const groups = yearGroups(state.data.months);
  pivotWrap.hidden = false;
  const shown = rows.slice(0, 400);
  const weeks = state.data.weeks || [];
  metaEl.textContent = shown.length === rows.length
    ? numberFormat.format(rows.length)
    : `${numberFormat.format(shown.length)} / ${numberFormat.format(rows.length)}`;
  const top = ["АК", "Направление", "АП", "Всего"]
    .map((title) => `<th rowspan="2">${title}</th>`)
    .join("");
  const yearHeads = groups.map((group) => `<th colspan="${group.months.length + 1}">${group.year}</th>`).join("");
  const weekHead = weeks.length ? `<th colspan="${weeks.length}">Недели</th>` : "";
  const monthHeads = groups.map((group) => {
    const yearCell = `<th>год</th>`;
    const months = group.months.map((month) => `<th>${escapeText(month.label.split(" ")[0])}</th>`).join("");
    return yearCell + months;
  }).join("");
  const weekHeads = weeks.map((week) => `<th>${escapeText(week.label)}</th>`).join("");
  headEl.innerHTML = `<tr>${top}${yearHeads}${weekHead}</tr><tr>${monthHeads}${weekHeads}</tr>`;
  const airlineSpan = spans(shown, airlineKey);
  const citySpan = spans(shown, (row) => `${airlineKey(row)}|${cityKey(row)}`);
  bodyEl.innerHTML = shown.map((row, index) => {
    const airlineCell = airlineSpan[index]
      ? `<td class="merge" rowspan="${airlineSpan[index]}">${escapeText(airlineName(row))}</td>`
      : "";
    const cityCell = citySpan[index]
      ? `<td class="merge" rowspan="${citySpan[index]}">${escapeText(cityName(row))}</td>`
      : "";
    const periodCells = groups.map((group) => {
      const year = yearCount(row, group.year);
      const yearCell = `<td class="num">${year ? numberFormat.format(year) : ""}</td>`;
      const months = group.months.map((month) => countCell((row.months || {})[month.key])).join("");
      return yearCell + months;
    }).join("");
    const weekCells = weeks.map((week) => countCell((row.weeks || {})[week.key])).join("");
    const start = airlineSpan[index] ? ` class="group-start"` : "";
    return `<tr${start}>${airlineCell}${cityCell}<td>${escapeText(airportName(row.airport))}</td><td class="num">${numberFormat.format(row.flights)}</td>${periodCells}${weekCells}</tr>`;
  }).join("");
}

function filtered(rows) {
  return rows.filter((row) => {
    if (state.airports.size && !state.airports.has(row.airport)) return false;
    if (!state.query) return true;
    const haystack = `${row.airport} ${row.airline} ${row.airline_code} ${row.city} ${row.city_code}`.toLowerCase();
    return haystack.includes(state.query);
  });
}

function group(rows) {
  const map = new Map();
  for (const row of rows) {
    const key = groupKey(row);
    let item = map.get(key);
    if (!item) {
      item = {
        ...row,
        flights: 0,
        years: {},
        months: {},
        weeks: {},
      };
      map.set(key, item);
    }
    item.flights += row.flights;
    add(item.months, row.months);
    add(item.years, row.years);
    add(item.weeks, row.weeks);
  }
  return [...map.values()].sort((left, right) => {
    const byAirline = airlineName(left).localeCompare(airlineName(right), "ru");
    if (byAirline) return byAirline;
    const byCity = cityName(left).localeCompare(cityName(right), "ru");
    if (byCity) return byCity;
    return airportName(left.airport).localeCompare(airportName(right.airport), "ru");
  });
}

function groupKey(row) {
  return `${row.airline_code || row.airline}|${row.city_code || row.city}|${row.airport}`;
}

function spans(rows, keyFn) {
  const result = new Array(rows.length).fill(0);
  let index = 0;
  while (index < rows.length) {
    const key = keyFn(rows[index]);
    let next = index + 1;
    while (next < rows.length && keyFn(rows[next]) === key) next += 1;
    result[index] = next - index;
    index = next;
  }
  return result;
}

function airlineKey(row) {
  return row.airline_code || row.airline || "";
}

function cityKey(row) {
  return row.city_code || row.city || "";
}

function countCell(value) {
  return `<td class="num">${value ? numberFormat.format(value) : ""}</td>`;
}

function yearGroups(months) {
  const groups = [];
  for (const month of months || []) {
    const year = month.key.slice(0, 4);
    let group = groups[groups.length - 1];
    if (!group || group.year !== year) {
      group = { year, months: [] };
      groups.push(group);
    }
    group.months.push(month);
  }
  return groups;
}

function yearCount(row, year) {
  if (row.years && row.years[year]) return row.years[year];
  let total = 0;
  for (const [key, value] of Object.entries(row.months || {})) {
    if (key.startsWith(year)) total += value;
  }
  return total;
}

function airportName(code) {
  const airport = (state.data.airports || []).find((item) => item.code === code);
  return airport ? `${code} ${airport.name}` : code;
}

function airlineName(row) {
  return row.airline_code ? `${row.airline} ${row.airline_code}` : row.airline;
}

function cityName(row) {
  return row.city_code ? `${row.city} ${row.city_code}` : row.city;
}

function download() {
  if (!state.grouped.length) return;
  const groups = yearGroups(state.data.months);
  const weeks = state.data.weeks || [];
  const headers = ["АК", "Направление", "АП", "Всего"];
  for (const group of groups) {
    headers.push(group.year);
    for (const month of group.months) headers.push(month.label);
  }
  for (const week of weeks) headers.push(week.label);
  const lines = [headers.join(";")];
  let previousAirline = "";
  let previousCity = "";
  for (const row of state.grouped) {
    const airline = airlineKey(row);
    const city = `${airline}|${cityKey(row)}`;
    const cells = [
      airline === previousAirline ? "" : airlineName(row),
      city === previousCity ? "" : cityName(row),
      airportName(row.airport),
      row.flights,
    ];
    previousAirline = airline;
    previousCity = city;
    for (const group of groups) {
      cells.push(yearCount(row, group.year));
      for (const month of group.months) cells.push((row.months || {})[month.key] || 0);
    }
    for (const week of weeks) cells.push((row.weeks || {})[week.key] || 0);
    lines.push(cells.join(";"));
  }
  const blob = new Blob(["\uFEFF" + lines.join("\n")], { type: "text/csv;charset=utf-8" });
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = "top10-flights.csv";
  link.click();
  URL.revokeObjectURL(link.href);
}

function add(target, source) {
  for (const [key, value] of Object.entries(source || {})) target[key] = (target[key] || 0) + value;
}

function escapeText(value) {
  return String(value || "").replace(/[&<>]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[char]));
}
