const API = "smart_heat_optimizer/history";
const COLORS = ["#158879", "#ee8041", "#5577bd", "#a46d94"];
const WINDOWS = [
  ["planning", "Vandaag en morgen"],
  ["1", "Gisteren"],
  ["7", "Afgelopen 7 dagen"],
  ["30", "Afgelopen 30 dagen"],
];
const number = new Intl.NumberFormat("nl-NL", { maximumFractionDigits: 3 });

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function seriesPoints(rows, pick, time = "start_ms") {
  return rows.map((row) => [row[time], pick(row) ?? null]);
}

function grouped(rows, key, pick, sum) {
  const groups = new Map();
  for (const row of rows) {
    const group = key(row);
    if (!groups.has(group)) groups.set(group, [row.start_ms, 0, 0]);
    const entry = groups.get(group);
    const value = pick(row);
    if (value != null) {
      entry[1] += value;
      entry[2]++;
    }
  }
  return [...groups.values()].map(([start, total, count]) => [
    start, count ? (sum ? total : total / count) : null,
  ]);
}

class SmartHeatOptimizerDashboard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.mode = "planning";
    this.charts = [];
    this.request = 0;
  }

  setConfig(config) {
    this.config = config;
    this.renderShell();
    if (this._hass) this.refresh();
  }

  set hass(value) {
    this._hass = value;
    for (const chart of this.charts) chart.hass = value;
    if (this.config && !this.started) this.refresh();
  }

  connectedCallback() {
    this.timer = setInterval(() => { if (!this.pin) this.refresh(); }, 60_000);
    if (this.config && this._hass) this.refresh();
  }

  disconnectedCallback() {
    clearInterval(this.timer);
    this.request++;
  }

  getCardSize() {
    return 12;
  }

  renderShell() {
    const style = element("style");
    style.textContent = `
      :host { display:block; }
      ha-card { padding:18px; margin-bottom:12px; }
      h2 { font-size:1.35rem; margin:0 0 12px; }
      .toolbar { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
      select,button { background:var(--card-background-color); color:var(--primary-text-color);
        border:1px solid var(--divider-color); border-radius:8px; padding:8px 10px;
        font:inherit; }
      select:focus-visible,button:focus-visible { outline:2px solid var(--primary-color); }
      .status { margin:12px 0 0; color:var(--secondary-text-color); }
      .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%, 340px),1fr));
        gap:12px; }
      .table { overflow-x:auto; }
      table { width:100%; border-collapse:collapse; text-align:right; font-variant-numeric:tabular-nums; }
      th,td { padding:6px; border-bottom:1px solid var(--divider-color); white-space:nowrap; }
      th:first-child,td:first-child { text-align:left; }
      .archive { margin-top:10px; }
    `;
    const header = element("ha-card");
    header.append(element("h2", this.config.title || "Smart Heat Optimizer"));
    const toolbar = element("div", null, "toolbar");
    this.picker = element("select");
    this.picker.setAttribute("aria-label", "Periode");
    for (const [value, label] of WINDOWS) {
      const option = element("option", label);
      option.value = value;
      this.picker.append(option);
    }
    this.picker.value = this.mode;
    this.picker.addEventListener("change", () => {
      this.mode = this.picker.value;
      this.refresh();
    });
    const refresh = element("button", "Vernieuwen");
    refresh.type = "button";
    refresh.addEventListener("click", () => this.refresh());
    toolbar.append(this.picker, refresh);
    this.status = element("p", null, "status");
    this.status.setAttribute("role", "status");
    header.append(toolbar, this.status);
    this.archiveInfo = element("div", null, "archive");
    header.append(this.archiveInfo);
    this.summary = element("div");
    this.grid = element("div", null, "grid");
    this.shadowRoot.replaceChildren(style, header, this.summary, this.grid);
  }

  async refresh() {
    if (!this.config || !this._hass || !this.isConnected) return;
    this.started = true;
    this.pin = null;
    const token = ++this.request;
    const mode = this.mode;
    this.status.textContent = "Gegevens laden…";
    try {
      if (!customElements.get("apexcharts-card")) {
        throw new Error("Installeer ApexCharts Card en laad de Lovelace-resource opnieuw.");
      }
      const payload = await this._hass.callWS({
        type: API,
        ...(mode === "planning" ? {} : { mode: "comparison", days: Number(mode) }),
      });
      if (token !== this.request) return;
      this.renderData(payload, mode);
    } catch (error) {
      if (token !== this.request) return;
      this.status.textContent = error.message || "Gegevens ophalen is mislukt.";
      this.charts = [];
      this.archiveInfo.replaceChildren();
      this.grid.replaceChildren();
      this.summary.replaceChildren();
    }
  }

  renderData(data, mode) {
    this.charts = [];
    this.archiveInfo.replaceChildren();
    this.summary.replaceChildren();
    this.grid.replaceChildren();
    if (!data.anchor) {
      this.status.textContent = "Schakel de planningssensor van Smart Heat Optimizer in.";
      return;
    }
    if (!data.rows.length) {
      this.status.textContent = "Voor deze periode zijn nog geen gegevens beschikbaar.";
      return;
    }
    const tz = data.time_zone;
    const format = new Intl.DateTimeFormat("nl-NL", { timeZone: tz, dateStyle: "short", timeStyle: "short" });
    this.status.textContent = `${format.format(data.start_ms)} – ${format.format(data.end_ms)} · ${tz}`;
    if (mode === "planning") {
      const pins = data.references.filter((run) => run.kind.startsWith("day_ahead"));
      if (pins.length) {
        const live = element("button", "Actuele planning");
        live.type = "button";
        live.addEventListener("click", () => this.refresh());
        this.archiveInfo.append(live);
      }
      for (const pin of pins) {
        const button = element("button", `${pin.kind === "day_ahead_partial" ? "Deelplanning" : "Dagplanning"} ${pin.day}`);
        button.type = "button";
        button.addEventListener("click", () => this.pinned(data, pin));
        this.archiveInfo.append(button);
      }
      if (data.min_change_minutes != null) {
        this.status.textContent += ` · Minimaal ${data.min_change_minutes} min per zone`;
      }
      if (data.simulation) this.status.textContent += " · Simulatie";
      if (!data.forecast_steps) {
        this.status.textContent += " · Geen actuele prognose";
      }
      this.planCharts(data);
    } else {
      this.comparisonCharts(data, Number(mode));
    }
  }

  async pinned(context, pin) {
    const token = ++this.request;
    this.pin = pin.id;
    try {
      const run = await this._hass.callWS({ type: API, mode: "run", id_of_run: pin.id });
      if (token !== this.request || !run.steps.length) return;
      const rows = run.steps.map((step) => ({
        ...step,
        zones: Object.fromEntries(run.zones.map((zone, i) => [
          zone.id,
          { temperature: step.rooms[i], target: step.targets[i], lower: zone.lower, upper: zone.upper },
        ])),
      }));
      this.charts = [];
      this.summary.replaceChildren();
      this.grid.replaceChildren();
      const formatter = new Intl.DateTimeFormat("nl-NL", {
        timeZone: context.time_zone, dateStyle: "short", timeStyle: "short",
      });
      this.status.textContent = `${run.kind === "day_ahead_partial" ? "Deelplanning" : "Dagplanning"} ${run.day} · vastgelegd ${formatter.format(run.created_ms)}`;
      this.planCharts({
        ...context, zones: run.zones, rows, tomorrow_ms: null, archived: true,
        start_ms: rows[0].start_ms, end_ms: rows.at(-1).end_ms,
      });
    } catch (error) {
      if (token === this.request) this.status.textContent = error.message;
    }
  }

  chart(data, title, definitions) {
    const chart = document.createElement("apexcharts-card");
    const span = (data.end_ms - data.start_ms) / 60_000;
    const offset = Math.floor(data.start_ms / 60_000) - Math.floor(Date.now() / 60_000);
    const formatDate = new Intl.DateTimeFormat("nl-NL", {
      timeZone: data.time_zone, day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
    });
    const formatTick = (_, timestamp) => Number.isFinite(timestamp) ? formatDate.format(timestamp) : "";
    chart.setConfig({
      type: "custom:apexcharts-card",
      header: { show: true, title },
      graph_span: `${span}min`,
      span: { start: "minute", offset: `${offset}min` },
      apex_config: {
        chart: { height: 245, animations: { enabled: false } },
        legend: { show: true },
        xaxis: { type: "datetime", labels: { formatter: formatTick } },
        tooltip: { x: { formatter: (timestamp) => formatTick(null, timestamp) } },
      },
      series: definitions.map(([name, unit, points, type = "line", curve = "straight"], index) => ({
        entity: data.anchor, name, unit, type,
        color: COLORS[index % COLORS.length],
        ...(type === "line" ? { curve, stroke_width: 2, extend_to: false } : {}),
        data_generator: `return ${JSON.stringify(points)};`,
        show: { legend_value: false },
      })),
    });
    chart.hass = this._hass;
    this.charts.push(chart);
    this.grid.append(chart);
  }

  planCharts(data) {
    const { rows, currency } = data;
    this.chart(data, "Stroomprijs", [
      ["Tarief", `${currency}/kWh`, seriesPoints(rows, (row) => row.price), "column"],
    ]);
    this.chart(data, "Verwacht vermogen", [
      ["Gemiddeld per kwartier", "kW", seriesPoints(rows, (row) => row.power)],
    ]);
    this.chart(data, "Verwacht stroomverbruik", [
      ["Energie per kwartier", "kWh", seriesPoints(rows, (row) => row.energy), "column"],
    ]);
    for (const zone of data.zones) {
      const point = (key, time) => seriesPoints(rows, (row) => row.zones[zone.id]?.[key], time);
      this.chart(data, zone.name, [
        ["Voorspelde temperatuur", "°C", point("temperature", "end_ms")],
        [data.archived ? "Gearchiveerd setpoint" : "Gepland setpoint", "°C", point("target"), "line", "stepline"],
        ...(!data.archived && rows.some((row) => row.zones[zone.id]?.actual_target != null)
          ? [["Gemeten setpoint", "°C", point("actual_target"), "line", "stepline"]]
          : []),
        ["Ondergrens comfort", "°C", point("lower")],
        ["Bovengrens comfort", "°C", point("upper")],
      ]);
    }
  }

  comparisonCharts(data, days) {
    const { rows, currency, metrics } = data;
    const scores = [
      ...Object.entries(metrics.temperature).map(([id, value]) => [
        data.zones.find((zone) => zone.id === id)?.name || id, "°C", value,
      ]),
      ["Stroomverbruik", "kWh", metrics.energy],
      ["Kosten vóór PV-toerekening", currency, metrics.cost],
    ];
    this.summary.append(this.metricsTable(scores));
    for (const [title, metric, unit] of [
      ["Stroomverbruik", "energy", "kWh"], ["Kosten vóór PV-toerekening", "cost", currency],
    ]) {
      const points = (kind) => {
        // For daily totals only sum matched quarters, so both bars have equal coverage.
        const match = (row) => row[`pred_${metric}`] != null && row[`actual_${metric}`] != null;
        return days > 1
          ? grouped(rows, (row) => row.day, (row) => match(row) ? row[`${kind}_${metric}`] : null, true)
          : seriesPoints(rows, (row) => row[`${kind}_${metric}`]);
      };
      this.chart(data, title, [
        ["Voorspeld", unit, points("pred"), "column"],
        ["Gemeten", unit, points("actual"), "column"],
      ]);
    }
    const historicalIds = new Set(rows.flatMap((row) => Object.keys(row.pred_rooms)));
    const zones = [...data.zones];
    for (const id of historicalIds) {
      if (!zones.some((zone) => zone.id === id)) zones.push({ id, name: id });
    }
    for (const zone of zones) {
      const window = (days === 30 ? 3 : 1) * 3_600_000;
      const points = (kind) => days === 1
        ? seriesPoints(rows, (row) => row[`${kind}_rooms`][zone.id], "end_ms")
        : grouped(rows, (row) => Math.floor(row.start_ms / window),
          (row) => row[`${kind}_rooms`][zone.id], false);
      this.chart(data, zone.name, [
        ["Voorspelde temperatuur", "°C", points("pred")],
        ["Gemeten temperatuur", "°C", points("actual")],
      ]);
    }
  }

  metricsTable(scores) {
    const card = element("ha-card", null, "table");
    card.append(element("h2", "Modelvalidatie per kwartier"));
    const table = element("table");
    const head = element("thead");
    const headers = element("tr");
    for (const label of ["Meting", "MAE", "RMSE", "Bias", "Afwijking", "Paren"]) {
      const cell = element("th", label);
      cell.scope = "col";
      headers.append(cell);
    }
    head.append(headers);
    const body = element("tbody");
    for (const [label, unit, score] of scores) {
      const row = element("tr");
      row.append(element("td", `${label} (${unit})`));
      for (const field of ["mae", "rmse", "bias", "percent", "count"]) {
        const value = score[field];
        row.append(element("td", value == null ? "—" : number.format(value) + (field === "percent" ? "%" : "")));
      }
      body.append(row);
    }
    table.append(head, body);
    card.append(table);
    return card;
  }
}

if (!customElements.get("smart-heat-optimizer-dashboard")) {
  customElements.define("smart-heat-optimizer-dashboard", SmartHeatOptimizerDashboard);
}
