const API = "smart_heat_optimizer/history";
const SET_COMFORT = "smart_heat_optimizer/set_comfort";
const COLORS = ["#158879", "#ee8041", "#5577bd", "#a46d94", "#7c96bc", "#988072"];
const WINDOWS = [
  ["planning", "Vandaag en morgen"],
  ["1", "Gisteren"],
  ["7", "Afgelopen 7 dagen"],
  ["30", "Afgelopen 30 dagen"],
];
const number = new Intl.NumberFormat("nl-NL", { maximumFractionDigits: 3 });

const REASONS = {
  comfort: "Het plan houdt de ingestelde comforttemperaturen aan.",
  preheat: "Vóór een dure periode verwarmen kost naar verwachting minder.",
  setback: "Een lager setpoint overbrugt een duurder tijdvak.",
  extreme_pause: "Het tarief ligt boven de extreme prijsgrens. Het plan verlaagt de warmtevraag.",
  safety: "Het setpoint wordt gecorrigeerd naar de ingestelde minimumgrens.",
  simulation: "De planning draait in simulatie.",
  learning: "Er zijn nog geen voldoende betrouwbare zones voor actieve optimalisatie.",
  partial_learning: "De optimizer stuurt de betrouwbare zones aan. De overige zones volgen comfort.",
  manual_override: "De handmatige override houdt de regeling tegen.",
  missing_override: "De override-entiteit is onbereikbaar.",
  missing_thermostat: "Een thermostaat is onbereikbaar of staat buiten de verwarmingsmodus.",
  thermostat_limits: "De ingestelde comfortgrenzen passen buiten het bereik van de thermostaat.",
  missing_prices: "Er zijn geen bruikbare prijzen.",
  missing_weather: "Er is geen bruikbare weersverwachting.",
  missing_forecast: "Er ontbreken gegevens voor de komende prijsperiode.",
  optimizer_error: "De planning kon niet worden berekend.",
  actuation_error: "Een thermostaatcommando is mislukt.",
  waiting_for_thermostat: "De thermostaat moet het laatste commando nog bevestigen.",
  replanning: "De planning wordt bijgewerkt met de nieuwste metingen.",
};
const TRAINING_STATES = {
  trained: "Nieuw model aanvaard",
  retained: "Bestaand model behouden",
  no_improvement: "Bestaand model behouden na validatie",
  awaiting_data: "Wacht op bruikbare nieuwe kwartieren",
  validation_failed: "Nieuwe fit nog onvoldoende betrouwbaar",
  insufficient_history: "Te weinig bruikbare historie",
  insufficient_variation: "Te weinig afwisseling tussen verwarmen en afkoelen",
  no_meter: "Geen elektriciteitsmeter gekoppeld",
  recorder_error: "Recorder-historie kon niet worden verwerkt. Zie het integratielogboek.",
  recorder_timeout: "Recorder-historie ophalen duurde te lang.",
  training_error: "De modeltraining gaf een fout. Zie het integratielogboek.",
  training_storage_error: "De trainingsresultaten konden niet worden opgeslagen.",
};
const PARAMETERS = [
  ["loss", "Warmteverlies", "kW/K"], ["air_capacity", "Snelle thermische capaciteit", "kWh/K"],
  ["mass_capacity", "Langzame thermische capaciteit", "kWh/K"],
  ["mass_link", "Koppeling lucht en massa", "kW/K"], ["delay", "Afgiftevertraging", "u"],
  ["gain", "Afgiftefactor", "×"],
];
const PHASES = {
  preheat: ["Voorverwarmen", "#179b85"],
  setback: ["Verlagen", "#df883b"],
  extreme_pause: ["Extreme prijspauze", "#d24f5b"],
};
const QUARTER = 15 * 60_000;
let nextDashboard = 0;

function showNumber(value, unit = "") {
  return Number.isFinite(value) ? `${number.format(value)} ${unit}`.trim() : "—";
}

function dateFormat(data) {
  return new Intl.DateTimeFormat("nl-NL", {
    timeZone: data.time_zone, dateStyle: "short", timeStyle: "short",
  });
}

function runLabel(run, formatter) {
  const title = { day_ahead: "Dagplanning", day_ahead_partial: "Deelplanning", rolling: "Herberekening" };
  return `${title[run.kind] || "Voorspelling"} · ${formatter.format(run.created_ms)}`;
}

function detailList(details) {
  const list = element("dl", null, "details");
  for (const [label, value] of details) list.append(element("dt", label), element("dd", value));
  return list;
}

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
    this.chartSequence = 0;
    this.request = 0;
    this.learningOpen = new Set();
    this.chartGroup = `sho-${++nextDashboard}`;
    this.addEventListener("sho-chart-range", (event) => this.syncChartRange(event));
  }

  setConfig(config) {
    this.config = config;
    this.clearCharts();
    this.renderShell();
    if (this._hass) this.refresh();
  }

  set hass(value) {
    this._hass = value;
    if (this.config && !this.started) this.refresh();
  }

  connectedCallback() {
    this.timer = setInterval(() => {
      if (this.mode === "planning" && !this.pin
        && !this.archiveInfo?.contains(this.shadowRoot.activeElement)) this.refresh();
    }, 60_000);
    if (this.config && this._hass) this.refresh();
  }

  disconnectedCallback() {
    clearInterval(this.timer);
    this.request++;
    this.clearCharts();
  }

  getCardSize() {
    return 12;
  }

  renderShell() {
    const style = element("style");
    style.textContent = `
      :host { display:block; }
      ha-card { padding:18px; margin-bottom:12px; }
      ha-card[hidden] { display:none; }
      h2 { font-size:1.35rem; margin:0 0 12px; }
      .toolbar { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
      select,button,input { background:var(--card-background-color); color:var(--primary-text-color);
        border:1px solid var(--divider-color); border-radius:8px; padding:8px 10px;
        font:inherit; }
      select:focus-visible,button:focus-visible,input:focus-visible { outline:2px solid var(--primary-color); }
      .setpoints { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%, 220px),1fr));
        gap:10px 24px; }
      .setpoint-heading { margin:0 0 10px; font-size:1.05rem; }
      .zone-label { display:block; font-weight:600; margin-bottom:5px; }
      .setpoint { display:flex; flex-wrap:wrap; align-items:center; gap:6px; }
      .setpoint input { width:5.25rem; box-sizing:border-box; }
      .setpoint-note { color:var(--secondary-text-color); font-size:.86rem; margin-top:5px; }
      button:disabled { opacity:.55; }
      .status { margin:12px 0 0; color:var(--secondary-text-color); }
      .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%, 340px),1fr));
        gap:12px; }
      .table { overflow-x:auto; }
      table { width:100%; border-collapse:collapse; text-align:right; font-variant-numeric:tabular-nums; }
      th,td { padding:6px; border-bottom:1px solid var(--divider-color); white-space:nowrap; }
      th:first-child,td:first-child { text-align:left; }
      .archive { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin-top:10px; }
      .details { display:grid; grid-template-columns: minmax(0,1fr) minmax(0,1.3fr);
        gap:5px 10px; margin:8px 0 0; overflow-wrap:anywhere; }
      .details dt { color:var(--secondary-text-color); }
      .details dd { margin:0; text-align:right; font-variant-numeric:tabular-nums; }
      .panel { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%, 240px),1fr));
        gap:12px 24px; }
      .phase { display:inline-flex; gap:6px; align-items:center; margin:3px 14px 0 0; }
      .phase::before { content:""; width:9px; height:9px; border-radius:3px; background:var(--phase); }
      .wide-chart { grid-column:1 / -1; overflow:hidden; }
      .grid > * { min-width:0; }
      details > summary { cursor:pointer; padding:6px 0; }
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
    this.setpoints = element("ha-card");
    this.setpoints.hidden = true;
    const setpointTitle = element("h3", "Gewenst setpoint per zone", "setpoint-heading");
    this.zoneControls = element("div", null, "setpoints");
    this.setpointFeedback = element("div", null, "setpoint-note");
    this.setpointFeedback.setAttribute("role", "status");
    this.setpoints.append(setpointTitle, this.zoneControls, this.setpointFeedback);
    this.summary = element("div");
    this.grid = element("div", null, "grid");
    this.shadowRoot.replaceChildren(style, header, this.setpoints, this.summary, this.grid);
  }

  async refresh() {
    if (!this.config || !this._hass || !this.isConnected) return;
    this.started = true;
    this.pin = null;
    this.runRequest = (this.runRequest || 0) + 1;
    const token = ++this.request;
    const mode = this.mode;
    this.status.textContent = "Gegevens laden…";
    try {
      const payload = await this._hass.callWS({
        type: API,
        ...(mode === "planning" ? {} : { mode: "comparison", days: Number(mode) }),
      });
      if (token !== this.request) return;
      this.renderData(payload, mode);
    } catch (error) {
      if (token !== this.request) return;
      this.status.textContent = error.message || "Gegevens ophalen is mislukt.";
      this.clearCharts();
      this.archiveInfo.replaceChildren();
      this.summary.replaceChildren();
    }
  }

  renderData(data, mode) {
    this.clearCharts();
    this.archiveInfo.replaceChildren();
    this.summary.replaceChildren();
    this.renderSetpoints(data);
    this.renderArchive(data);
    if (data.summary) this.renderOverview(data);
    this.renderLearning(data);
    if (!customElements.get("apexcharts-card")) {
      this.status.textContent = "Installeer ApexCharts Card en laad de Lovelace-resource opnieuw voor de grafieken.";
      return;
    }
    if (!data.anchor) {
      this.status.textContent = "Schakel de planningssensor van Smart Heat Optimizer in.";
      return;
    }
    if (!data.rows.length) {
      this.status.textContent = "Voor deze periode zijn nog geen gegevens beschikbaar.";
      return;
    }
    const tz = data.time_zone;
    const format = dateFormat(data);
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
      this.trainingCharts(data);
    }
  }

  renderOverview(data) {
    const { summary, currency, simulation } = data;
    const card = element("ha-card");
    card.append(element("h2", simulation ? "Strategie · simulatie" : "Strategie · actieve regeling"));
    card.append(element("p", REASONS[summary.reason] || summary.reason));
    if ((simulation || summary.reason === "partial_learning") && summary.planned_reason) {
      card.append(element("p", REASONS[summary.planned_reason] || summary.planned_reason));
    }
    const next = summary.next_action;
    const target = next ? data.zones.map((zone, index) =>
      `${zone.name} ${showNumber(next.targets[index], "°C")}`).join(" · ") : null;
    const coverage = summary.priced_slots ? ` (${summary.priced_slots}/${summary.elapsed_slots} kwartieren)` : "";
    const details = [
      [simulation ? "Volgende geplande actie" : "Volgende actie",
        next ? `${dateFormat(data).format(next.start_ms)} · ${target}` : "Geen wijziging in het plan"],
      ["Actuele stroomprijs", showNumber(summary.price, `${currency}/kWh`)],
      [summary.power_is_average ? "Gemeten kwartiergemiddelde" : "Actueel gemeten vermogen", showNumber(summary.power, "kW")],
      ["Gemeten COP vandaag", showNumber(summary.cop)],
      ["Gemeten kosten vandaag vóór PV", showNumber(summary.actual_cost, currency) + coverage],
      ["Verwachte kosten over prijshorizon", showNumber(summary.estimated_cost, currency)],
      [simulation ? "Gesimuleerd kostenverschil t.o.v. comfort" : "Geschatte besparing t.o.v. comfort",
        showNumber(simulation ? summary.simulated_savings : summary.estimated_savings, currency)],
    ];
    if (summary.preheat_savings != null) {
      details.push([
        summary.preheat_savings > 0 ? "Verwacht voordeel door voorverwarmen" : "Extra kosten van afgewezen voorverwarming",
        showNumber(Math.abs(summary.preheat_savings), currency),
      ]);
    }
    if (summary.aux_power != null || summary.aux_kwh != null) {
      details.push(["Gemeten elektrische bijverwarming",
        `${showNumber(summary.aux_power, "kW")} · ${showNumber(summary.aux_kwh, "kWh vandaag")}`]);
    }
    card.append(detailList(details));
    this.summary.append(card);
  }

  renderLearning(data) {
    const training = data.training;
    if (!training) return;
    const when = (value) => Number.isFinite(value) ? dateFormat(data).format(value * 1000) : "—";
    const card = element("ha-card");
    card.append(element("h2", "Leerstatus"));
    const relevant = training.running ? "Training draait." : "Modellen worden elk uur gecontroleerd op nieuwe data.";
    card.append(element("p", `${relevant} Recorder-venster ${training.history_days} dagen. Volgende controle ${when(training.next_training)}.`));
    const source = data.zones.find((zone) => zone.id === training.source_zone);
    if (source && !training.active_zones[source.id]) {
      card.append(element("p", `Actieve optimalisatie wacht op ${source.name}: alleen die thermostaat kan warmte aanvragen.`));
    }
    if (data.can_set_comfort) {
      const button = element("button", "Nu trainen");
      const feedback = element("span", null, "setpoint-note");
      feedback.setAttribute("role", "status");
      button.type = "button";
      button.disabled = training.running;
      button.addEventListener("click", async () => {
        button.disabled = true;
        try {
          await this._hass.callService("smart_heat_optimizer", "train");
          if (!this.pin) this.refresh();
        } catch (error) {
          feedback.textContent = error.message || "Training starten is mislukt.";
          button.disabled = false;
        }
      });
      const toolbar = element("div", null, "toolbar");
      toolbar.append(button, feedback);
      card.append(toolbar);
    }
    const models = element("div", null, "panel");
    for (const model of [...data.zones, { id: "electricity", name: "Elektriciteit" }]) {
      const report = training.models[model.id] || {};
      const params = training.parameters[model.id];
      const section = element("details");
      section.open = this.learningOpen.has(model.id);
      section.addEventListener("toggle", () => {
        if (section.open) this.learningOpen.add(model.id);
        else this.learningOpen.delete(model.id);
      });
      section.append(element("summary", model.name));
      const forecastError = training.validation?.temperature?.[model.id] || (params ? null : training.validation?.energy);
      section.append(detailList([
        ["Status", TRAINING_STATES[report.status] || report.status || "Wacht op eerste controle"],
        ...(params ? [["Actieve optimalisatie", training.active_zones[model.id]
          ? "Zone is modelmatig gereed" : "Geblokkeerd · comfortregeling"]] : []),
        ["Modelbetrouwbaarheid", showNumber((report.confidence ?? params?.confidence ?? 0) * 100, "%")],
        ["Samples in actief model", showNumber(report.samples ?? params?.samples)],
        ["Bruikbaar / afgekeurd / nieuw", `${showNumber(report.usable)} / ${showNumber(report.rejected)} / ${showNumber(report.new_samples)}`],
        ["Laatste controle", when(report.last_checked)],
        ["Laatste training", when(report.last_training)],
        ["Laatste aanvaarde training", when(report.last_accepted)],
        ["RMSE op validatiedata", showNumber(report.rmse ?? params?.error, params ? "°C" : "kW")],
        ...(forecastError ? [["Historische MAE / RMSE",
          `${showNumber(forecastError.mae)} / ${showNumber(forecastError.rmse, params ? "°C" : "kWh")}`]] : []),
        ...(params ? PARAMETERS.map(([key, label, unit]) => [label, showNumber(params[key], unit)]) : []),
        ...(params?.coupling || []).flatMap((value, index) => data.zones[index]?.id === model.id
          || !data.zones[index] ? [] : [[`Overdracht naar ${data.zones[index].name}`, showNumber(value, "kW/K")]]),
      ]));
      models.append(section);
    }
    card.append(models);
    this.summary.append(card);
  }

  renderArchive(data) {
    const date = element("input");
    date.type = "date";
    date.setAttribute("aria-label", "Datum opgeslagen voorspelling");
    date.value = this.archiveDay || data.local_day;
    const show = element("button", "Opgeslagen voorspellingen");
    const runs = element("select");
    runs.setAttribute("aria-label", "Opgeslagen voorspelling");
    runs.hidden = true;
    const older = element("button", "Oudere voorspellingen");
    older.hidden = true;
    let lastId;
    async function load(card, append) {
      if (!date.reportValidity() || !date.value) return;
      const request = ++card.runRequest;
      card.archiveDay = date.value;
      if (!append) {
        runs.replaceChildren(element("option", "Kies een opgeslagen voorspelling"));
        runs.options[0].value = "";
      }
      show.disabled = older.disabled = true;
      try {
        const payload = await card._hass.callWS({
          type: API, mode: "runs", day: date.value, ...(append ? { before_id: lastId } : {}),
        });
        if (request !== card.runRequest) return;
        lastId = payload.at(-1)?.id;
        older.hidden = payload.length < 100;
        for (const run of payload.filter((item) => item.kind !== "tariff_publication")) {
          const option = element("option", runLabel(run, dateFormat(data)));
          option.value = run.id;
          runs.append(option);
        }
        runs.hidden = false;
        if (runs.options.length === 1) runs.options[0].text = "Geen opgeslagen voorspellingen";
      } catch (error) {
        if (request === card.runRequest) card.status.textContent = error.message;
      } finally {
        if (request === card.runRequest) show.disabled = older.disabled = false;
      }
    }
    date.required = true;
    date.addEventListener("change", () => load(this, false));
    show.addEventListener("click", () => load(this, false));
    older.addEventListener("click", () => load(this, true));
    runs.addEventListener("change", () => {
      if (runs.value) this.pinned(data, { id: Number(runs.value) });
    });
    this.archiveInfo.append(date, show, runs, older);
  }

  renderSetpoints(data) {
    if (this.zoneControls.contains(this.shadowRoot.activeElement)
      || this.zoneControls.querySelector('[aria-busy="true"]')) return;
    const zones = data.zones.filter((zone) => Number.isFinite(zone.comfort));
    this.setpoints.hidden = zones.length === 0;
    this.zoneControls.replaceChildren(...zones.map((zone, index) => {
      const row = element("div");
      const label = element("label", zone.name, "zone-label");
      const note = element("div", null, "setpoint-note");
      const active = Number.isFinite(zone.active_target)
        ? ` · Thermostaat nu ${number.format(zone.active_target)} °C`
        : "";
      note.textContent = `Comfortgrenzen ${showNumber(zone.lower)}–${showNumber(zone.upper, "°C")}${active}`;
      const state = detailList([
        ["Actuele temperatuur", showNumber(zone.current, "°C")],
        ["Gepland setpoint", showNumber(zone.planned, "°C")],
        ["Thermische autonomie", showNumber(zone.autonomy, "u")],
      ]);
      row.append(label);
      if (!data.can_set_comfort) {
        row.append(element("div", `${number.format(zone.comfort)} °C`), note, state);
        return row;
      }

      const form = element("form", null, "setpoint");
      const input = element("input");
      input.id = `sho-comfort-${index}`;
      input.type = "number";
      input.inputMode = "decimal";
      input.min = String(zone.lower);
      input.max = String(zone.upper);
      input.step = "any";
      input.required = true;
      input.value = String(zone.comfort);
      label.htmlFor = input.id;
      const save = element("button", "Opslaan");
      save.type = "submit";
      form.append(input, element("span", "°C"), save);
      form.addEventListener("submit", (event) => {
        event.preventDefault();
        this.saveComfort(zone, form, input, save);
      });
      row.append(form, note, state);
      return row;
    }));
  }

  async saveComfort(zone, form, input, save) {
    if (save.disabled || !input.reportValidity()) return;
    const temperature = input.valueAsNumber;
    form.setAttribute("aria-busy", "true");
    input.disabled = save.disabled = true;
    this.setpointFeedback.textContent = `${zone.name} opslaan…`;
    try {
      const response = await this._hass.callWS({
        type: SET_COMFORT,
        entity_id: zone.id,
        temperature,
      });
      input.value = String(response.temperature);
      this.setpointFeedback.textContent =
        `${zone.name} · ${number.format(response.temperature)} °C opgeslagen`;
      if (!this.pin) this.refresh();
    } catch (error) {
      this.setpointFeedback.textContent = error.message || "Het setpoint kon niet worden opgeslagen.";
    } finally {
      input.disabled = save.disabled = false;
      form.removeAttribute("aria-busy");
    }
  }

  async pinned(context, pin) {
    const token = ++this.request;
    this.pin = pin.id;
    try {
      const run = await this._hass.callWS({ type: API, mode: "run", id_of_run: pin.id });
      if (token !== this.request) return;
      if (!run.steps?.length || !context.anchor || !customElements.get("apexcharts-card")) {
        this.pin = null;
        this.status.textContent = "Deze voorspelling kan niet worden weergegeven.";
        return;
      }
      const rows = run.steps.map((step) => {
        const measurement = run.observations?.[Math.floor(step.start_ms / QUARTER) * QUARTER / 1000];
        return {
          ...step,
          actual_energy: step.end_ms - step.start_ms === QUARTER ? measurement?.energy : null,
          actual_power: measurement?.energy == null ? null : measurement.energy * 4,
          actual_cost: step.end_ms - step.start_ms === QUARTER ? measurement?.cost : null,
          zones: Object.fromEntries(run.zones.map((zone, i) => [
            zone.id, {
              temperature: step.rooms[i], target: step.targets[i], lower: zone.lower, upper: zone.upper,
              actual_target: measurement?.targets?.[zone.id], actual_temperature: measurement?.rooms?.[zone.id],
            },
          ])),
        };
      });
      this.clearCharts();
      this.status.textContent = `${runLabel(run, dateFormat(context))} · ${run.simulation ? "Simulatie" : "Actieve regeling"}`;
      this.planCharts({
        ...context, zones: run.zones, rows, archived: true,
        start_ms: rows[0].start_ms, end_ms: rows.at(-1).end_ms,
      });
    } catch (error) {
      if (token === this.request) {
        this.pin = null;
        this.status.textContent = error.message;
      }
    }
  }

  clearCharts() {
    for (const id of this.charts) globalThis.ApexCharts?.getChartByID?.(id)?.destroy();
    this.charts = [];
    this.grid?.replaceChildren();
  }

  syncChartRange({ detail: { source, xaxis } }) {
    if (!this.charts.includes(source) || !Number.isFinite(xaxis?.min)
      || !Number.isFinite(xaxis?.max) || xaxis.min >= xaxis.max) return;
    for (const id of this.charts) {
      if (id === source) continue;
      const chart = globalThis.ApexCharts?.getChartByID?.(id);
      chart?.updateOptions({ xaxis: { min: xaxis.min, max: xaxis.max } }, false, false, false);
    }
  }

  chart(data, title, definitions, container = this.grid) {
    const series = definitions.map((definition, index) => ({ definition, index }))
      .filter(({ definition }) => definition[2].some(([, value]) => Number.isFinite(value)));
    if (!series.length) {
      const empty = element("ha-card");
      empty.append(element("h3", title, "setpoint-heading"),
        element("p", "Geen gegevens voor deze periode.", "status"));
      container.append(empty);
      return;
    }
    const chart = document.createElement("apexcharts-card");
    const startMinute = Math.floor(data.start_ms / 60_000);
    const span = Math.ceil(data.end_ms / 60_000) - startMinute;
    const offset = startMinute - Math.floor(Date.now() / 60_000);
    const id = `${this.chartGroup}-${++this.chartSequence}`;
    const tickFormat = `new Intl.DateTimeFormat("nl-NL", {
      timeZone: ${JSON.stringify(data.time_zone)}, day: "numeric", month: "short", hour: "2-digit", minute: "2-digit"
    }).format(timestamp)`;
    const formatter = (args) => `EVAL:function(${args}) {
      return Number.isFinite(timestamp) ? ${tickFormat} : "";
    }`;
    // ApexCharts Card broadcasts complete series updates to native chart groups.
    // Send only the visible time range when the user zooms, pans or resets.
    const dispatchRange = `chart.el.dispatchEvent(new CustomEvent("sho-chart-range", {
      bubbles: true, composed: true, detail: { source: ${JSON.stringify(id)}, xaxis }
    }));`;
    const syncRange = `EVAL:function(chart, { xaxis }) { ${dispatchRange} }`;
    const resetRange = `EVAL:function(chart) {
      const xaxis = { min: ${data.start_ms}, max: ${data.end_ms} };
      ${dispatchRange}
      return { xaxis };
    }`;
    const annotations = [];
    for (const row of data.rows || []) {
      const phase = PHASES[row.reason || row.phase];
      if (!phase) continue;
      const last = annotations.at(-1);
      if (last?.fillColor === phase[1] && last.x2 === row.start_ms) last.x2 = row.end_ms;
      else annotations.push({ x: row.start_ms, x2: row.end_ms, fillColor: phase[1], borderColor: "transparent", opacity: 0.13 });
    }
    const now = data.clock_ms;
    if (now >= data.start_ms && now < data.end_ms) {
      annotations.push({ x: now, borderColor: "#8995a8", strokeDashArray: 4, label: { text: "Nu" } });
    }
    chart.setConfig({
      type: "custom:apexcharts-card",
      header: { show: true, title },
      graph_span: `${span}min`,
      span: { start: "minute", offset: `${offset}min` },
      apex_config: {
        chart: {
          id,
          height: 245, animations: { enabled: false },
          zoom: { enabled: true, type: "x", allowMouseWheelZoom: false },
          toolbar: { show: true, tools: { download: false, selection: false } },
          events: { zoomed: syncRange, scrolled: syncRange, beforeResetZoom: resetRange },
        },
        annotations: { xaxis: annotations },
        noData: { text: "Geen gegevens beschikbaar" },
        legend: { show: true },
        yaxis: { labels: { minWidth: 49 } },
        xaxis: { type: "datetime", labels: { formatter: formatter("value, timestamp") } },
        tooltip: { x: { formatter: formatter("timestamp") } },
      },
      series: series.map(({ definition: [name, unit, points, type = "line", curve = "straight"], index }) => ({
        entity: data.anchor, name, unit, type,
        color: COLORS[index % COLORS.length],
        ...(type === "line" ? { curve, stroke_width: 2, extend_to: false } : {}),
        data_generator: `return ${JSON.stringify(points)};`,
        show: { legend_value: false },
      })),
    });
    chart.hass = this._hass;
    this.charts.push(id);
    container.append(chart);
  }

  planCharts(data) {
    const { rows, currency } = data;
    const legend = element("div", null, "wide-chart");
    for (const [label, color] of Object.values(PHASES)) {
      const phase = element("span", label, "phase");
      phase.style.setProperty("--phase", color);
      legend.append(phase);
    }
    this.grid.append(legend);
    this.chart(data, "Stroomprijs", [
      ["Tarief", `${currency}/kWh`, seriesPoints(rows, (row) => row.price), "column"],
    ]);
    this.chart(data, "Vermogen per kwartier", [
      ["Voorspeld gemiddeld", "kW", seriesPoints(rows, (row) => row.power)],
      ["Gemeten gemiddeld", "kW", seriesPoints(rows, (row) => row.actual_power)],
    ]);
    this.chart(data, "Stroomverbruik per kwartier", [
      ["Voorspeld", "kWh", seriesPoints(rows, (row) => row.energy), "column"],
      ["Gemeten", "kWh", seriesPoints(rows, (row) => row.actual_energy), "column"],
    ]);
    if (data.archived && rows.some((row) => row.actual_cost != null)) {
      this.chart(data, "Kosten vóór PV-toerekening", [
        ["Voorspeld", currency, seriesPoints(rows, (row) => row.tariff_cost), "column"],
        ["Gemeten", currency, seriesPoints(rows, (row) => row.actual_cost), "column"],
      ]);
    }
    for (const zone of data.zones) {
      const point = (key, time) => seriesPoints(rows, (row) => row.zones[zone.id]?.[key], time);
      this.chart(data, zone.name, [
        ["Voorspelde temperatuur", "°C", point("temperature", "end_ms")],
        ["Gemeten temperatuur", "°C", point("actual_temperature", "end_ms")],
        [data.archived ? "Gearchiveerd setpoint" : "Gepland setpoint", "°C", point("target"), "line", "stepline"],
        ["Gemeten setpoint", "°C", point("actual_target"), "line", "stepline"],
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
    const window = (days === 30 ? 3 : 1) * 3_600_000;
    const groupWindow = (row) => Math.floor(row.start_ms / window);
    const pointsAt = (pick, time) => days === 1
      ? seriesPoints(rows, pick, time)
      : grouped(rows, groupWindow, pick, false);
    this.chart(data, "Gearchiveerd tarief", [
      ["Stroomprijs", `${currency}/kWh`, pointsAt((row) => row.price), "column"],
    ]);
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
    const power = (key) => pointsAt((row) => row[key] == null ? null : row[key] * 4);
    this.chart(data, "Gemiddeld vermogen", [
      ["Voorspeld", "kW", power("pred_energy")], ["Gemeten", "kW", power("actual_energy")],
    ]);
    const historicalIds = new Set(rows.flatMap((row) => Object.keys(row.pred_rooms)));
    const zones = [...data.zones];
    for (const id of historicalIds) {
      if (!zones.some((zone) => zone.id === id)) zones.push({ id, name: id });
    }
    for (const zone of zones) {
      const points = (kind, field, time) => pointsAt((row) => row[`${kind}_${field}`][zone.id], time);
      this.chart(data, `${zone.name} · temperatuur`, [
        ["Voorspelde temperatuur", "°C", points("pred", "rooms", "end_ms")],
        ["Gemeten temperatuur", "°C", points("actual", "rooms", "end_ms")],
      ]);
      this.chart(data, days === 1 ? `${zone.name} · setpoints` : `${zone.name} · gemiddelde setpoints`, [
        ["Gepland", "°C", points("pred", "targets"), "line", "stepline"],
        ["Gemeten", "°C", points("actual", "targets"), "line", "stepline"],
      ]);
    }
  }

  trainingCharts(data) {
    const { quality_series: quality, training_series: reports } = data;
    const models = [...data.zones, { id: "electricity", name: "Elektriciteit" }];
    if (quality?.length) {
      for (const model of models) {
        const pick = (row) => model.id === "electricity" ? row.energy : row.temperature[model.id];
        if (!quality.some((row) => pick(row)?.count)) continue;
        const unit = model.id === "electricity" ? "kWh" : "°C";
        this.chart(data, `${model.name} · dagelijkse voorspellingsfout`, [
          ["MAE", unit, seriesPoints(quality, (row) => pick(row)?.mae)],
          ["RMSE", unit, seriesPoints(quality, (row) => pick(row)?.rmse)],
        ]);
      }
    }
    if (!reports?.length) return;
    const field = (source, id, key, scale = 1) => seriesPoints(reports, (row) => {
      const value = row[source]?.[id]?.[key];
      return Number.isFinite(value) ? scale * value : null;
    }, "timestamp_ms");
    this.chart(data, "Ontwikkeling modelbetrouwbaarheid", models.map((model) => [
      model.name, "%", field("models", model.id, "confidence", 100), "line", "stepline",
    ]));
    const parameterCard = element("ha-card", null, "wide-chart");
    const details = element("details");
    details.append(element("summary", "Ontwikkeling thermische modelparameters"));
    parameterCard.append(details);
    this.grid.append(parameterCard);
    details.addEventListener("toggle", () => {
      if (!details.open || details.dataset.drawn) return;
      details.dataset.drawn = "true";
      const grid = element("div", null, "grid");
      details.append(grid);
      for (const [key, label, unit] of PARAMETERS) {
        this.chart(data, label, data.zones.map((zone) => [
          zone.name, unit, field("parameters", zone.id, key), "line", "stepline",
        ]), grid);
      }
    });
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
