"use strict";

if (!globalThis.ReportLabels) {
  throw new Error("report-viewer.js requires labels.js (globalThis.ReportLabels) to be loaded first");
}
const {
  scalarText,
  stageMassQualifier,
  unresolvedVapourNoticeSummary,
  capacitySolveBoundSummary,
  estimatedTransportParametersSummary,
  esc
} = globalThis.ReportLabels;
const RUN_ID = new URLSearchParams(window.location.search).get("run");
const RUN_QUERY = RUN_ID ? `?run=${encodeURIComponent(RUN_ID)}` : "";
const ARTIFACT_URL = RUN_ID
  ? `/api/runs/${encodeURIComponent(RUN_ID)}`
  : "./sample-run-artifact.json";
const SUPPORTED_ARTIFACT_SCHEMA_MAJOR = 0;
const ELLINGHAM_ORDER = ["Na", "K", "Fe", "Cr", "Mn", "Mg", "Si", "Al", "Ti", "Ca"];
const COLORS = ["#e8940f", "#1f7798", "#468466", "#8b63a6", "#a95c43", "#6f8c9e"];

const $ = (selector, root = document) => root.querySelector(selector);
const isRecord = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
const isFiniteNumber = (value) => typeof value === "number" && Number.isFinite(value);
const isUnavailableQuantity = (value) => isRecord(value) && value.status === "unavailable";
const unavailableText = (value) => {
  if (!isUnavailableQuantity(value)) return null;
  const reason = typeof value.reason === "string" && value.reason.trim() ? value.reason.trim() : "unspecified";
  return `unavailable · ${reason}`;
};
// Accept ONLY a real finite number — never coerce. JS Number() turns true→1, false→0, []→0,
// "  "→0, "12"→12, so the old gate fabricated kg/energy values.
const hasNumber = (value) => typeof value === "number" && Number.isFinite(value);
const n = (value) => hasNumber(value) ? value : null;
const sourceSideO2 = (row) => {
  const canonical = row?.O2_source_side_potential_kg_cumulative;
  if (hasNumber(canonical)) return canonical;
  const legacy = row?.O2_yield_kg_cumulative;
  return hasNumber(legacy) ? legacy : null;
};
const sourceSideO2Field = (row) => hasNumber(row?.O2_source_side_potential_kg_cumulative)
  ? "O2_source_side_potential_kg_cumulative"
  : hasNumber(row?.O2_yield_kg_cumulative) ? "O2_yield_kg_cumulative" : "O2_source_side_potential_kg_cumulative";
const sum = (values) => values.reduce((total, value) => total + (n(value) ?? 0), 0);
const sumPresent = (values) => values.length && values.every(hasNumber) ? sum(values) : null;
const sumObject = (object) => {
  if (object === null || object === undefined || typeof object !== "object") return null;
  let total = 0;
  for (const value of Object.values(object)) {
    const amount = typeof value === "object" && value !== null ? sumObject(value) : n(value);
    if (amount === null) return null;
    total += amount;
  }
  return total;
};
const maxPresent = (values) => {
  const emitted = values.map(n).filter((value) => value !== null);
  return emitted.length ? Math.max(...emitted) : null;
};
const minPresent = (values) => {
  const emitted = values.map(n).filter((value) => value !== null);
  return emitted.length ? Math.min(...emitted) : null;
};
const kg = (value, digits = 3) => hasNumber(value)
  ? `${Number(value).toLocaleString(undefined, { maximumFractionDigits: digits })} kg`
  : "not emitted";
const exactValue = (value, unit) => hasNumber(value)
  ? `<span title="${esc(`${String(value)} ${unit}`)}">${Number(value).toLocaleString(undefined, { maximumSignificantDigits: 3 })} ${unit}</span>`
  : "not emitted";
const exactKg = (value) => exactValue(value, "kg");
const exactMol = (value) => exactValue(value, "mol");
// Ledger cells must never fabricate: JS coercion turns true into "1 mol" and
// []/false/whitespace into "0 mol". Only real finite numbers render as mol.
const strictMol = (value) => typeof value === "number" && Number.isFinite(value)
  ? exactValue(value, "mol")
  : `<span class="trace">non-numeric (${esc(typeof value === "string" ? "string" : Array.isArray(value) ? "array" : typeof value)})</span>`;
const money = (value) => {
  if (!hasNumber(value)) return "not emitted";
  const formatted = Number(value).toLocaleString(undefined, { style: "currency", currency: "USD", minimumFractionDigits: 2 });
  if (value !== 0 && Math.abs(value) < 0.005) {
    return `<span title="${esc(`${String(value)} USD`)}">${value < 0 ? "&gt; -$0.01" : "&lt; $0.01"}</span>`;
  }
  return formatted;
};
const sci = (value) => hasNumber(value) ? (Number(value) === 0 ? "0" : Number(value).toExponential(3)) : "not emitted";

function pending(task, message) {
  return `<div class="pending"><strong>Pending ${esc(task)}</strong><p>${esc(message)}</p></div>`;
}

function section(number, title, subtitle, content) {
  return `<section><h2><span class="sect">${String(number).padStart(2, "0")}</span>${esc(title)}</h2>` +
    `<p class="sub">${esc(subtitle)}</p>${content}</section>`;
}

function totalSeries(rows, key) {
  let total = 0;
  let complete = true;
  return rows.map((row) => {
    const value = n(row.summary?.[key]);
    if (value === null) complete = false;
    if (complete) total += value;
    return complete ? total : null;
  });
}

function campaignSpans(timesteps) {
  return timesteps.reduce((spans, timestep, index) => {
    const campaign = timestep.summary.campaign || "unknown";
    const previous = spans.at(-1);
    if (!previous || previous.name !== campaign) spans.push({ name: campaign, startIndex: index, endIndex: index });
    else previous.endIndex = index;
    return spans;
  }, []);
}

function lineChart(id, title, series, options = {}) {
  const width = 520;
  const height = 190;
  const pad = { left: 44, right: 14, top: 15, bottom: 25 };
  const allValues = series.flatMap((item) => item.values).map(n).filter((value) => value !== null);
  if (!series.length || !allValues.length) {
    return `<div class="chartbox"><div class="chart-title">${esc(title)}</div><div class="pending"><strong>Not emitted</strong><p>No numeric series values were emitted.</p></div></div>`;
  }
  const transform = options.log ? (value) => Math.log10(Math.max(value, 1e-12)) : (value) => value;
  const transformed = allValues.map(transform);
  let min = options.zero ? 0 : Math.min(...transformed);
  let max = Math.max(...transformed);
  if (!Number.isFinite(min)) min = 0;
  if (!Number.isFinite(max) || min === max) max = min + 1;
  const pointCount = Math.max(...series.map((item) => item.values.length));
  const x = (index) => pad.left + index / Math.max(1, pointCount - 1) * (width - pad.left - pad.right);
  const y = (value) => height - pad.bottom - (transform(value) - min) / (max - min) * (height - pad.top - pad.bottom);
  const paths = series.map((item, seriesIndex) => {
    const segments = [];
    let points = [];
    item.values.forEach((value, index) => {
      const numeric = n(value);
      if (numeric === null) {
        if (points.length) segments.push(points);
        points = [];
      } else {
        points.push(`${x(index).toFixed(2)},${y(numeric).toFixed(2)}`);
      }
    });
    if (points.length) segments.push(points);
    const color = item.color || COLORS[seriesIndex];
    return segments.map((segment) => {
      if (segment.length === 1) {
        const [cx, cy] = segment[0].split(",");
        return `<circle class="series-point" cx="${cx}" cy="${cy}" r="3" style="fill:${color}"/>`;
      }
      return `<polyline class="series" style="stroke:${color}" points="${segment.join(" ")}"/>`;
    }).join("");
  }).join("");
  const bands = (options.spans || []).map((span, index) => {
    const start = x(span.startIndex);
    const end = x(span.endIndex);
    return `<rect class="campaign-band" x="${start}" y="${pad.top}" width="${Math.max(1, end - start)}" height="${height - pad.top - pad.bottom}" style="opacity:${index % 2 ? .065 : .025}"/>`;
  }).join("");
  const legend = series.map((item, index) => `<span><i class="swatch" style="background:${item.color || COLORS[index]}"></i>${esc(item.label)}</span>`).join("");
  return `<div class="chartbox"><div class="chart-title">${esc(title)}</div><div class="legend">${legend}</div>` +
    `<svg id="${esc(id)}" viewBox="0 0 ${width} ${height}" role="img" aria-label="${esc(title)}">${bands}` +
    `<line class="axis" x1="${pad.left}" y1="${height - pad.bottom}" x2="${width - pad.right}" y2="${height - pad.bottom}"/>` +
    `<line class="axis" x1="${pad.left}" y1="${pad.top}" x2="${pad.left}" y2="${height - pad.bottom}"/>${paths}` +
    `<line class="marker" data-marker x1="${pad.left}" y1="${pad.top}" x2="${pad.left}" y2="${height - pad.bottom}"/>` +
    `<text class="chart-label" x="${pad.left}" y="${height - 7}">h 1</text><text class="chart-label" text-anchor="end" x="${width - pad.right}" y="${height - 7}">h ${pointCount}</text>` +
    `<text class="chart-label" x="3" y="${pad.top + 4}">${esc(options.maxLabel || max.toPrecision(3))}</text>` +
    `<text class="chart-label" x="3" y="${height - pad.bottom}">${esc(options.minLabel || (options.log ? `10^${min.toFixed(1)}` : min.toPrecision(3)))}</text></svg></div>`;
}

function updateMarkers(index, count) {
  const x = 44 + index / Math.max(1, count - 1) * (520 - 44 - 14);
  document.querySelectorAll("[data-marker]").forEach((marker) => {
    marker.setAttribute("x1", x);
    marker.setAttribute("x2", x);
  });
}

function makeHeader(artifact, rows, energy) {
  const header = artifact.header;
  const finalRow = rows.at(-1) || {};
  const finalMetal = finalRow.product_ledger_kg_at_hour || finalRow.metal_yields_kg || {};
  const o2 = sourceSideO2(finalRow);
  const o2Label = finalRow.O2_metric_label || "O₂ metric label not emitted";
  const temperatures = rows.map((row) => row.T_C);
  const peakTemperature = temperatures.length && temperatures.every(hasNumber) ? maxPresent(temperatures) : null;
  const reportedEnergy = hasNumber(energy.electrical) && hasNumber(energy.evaporation) ? energy.electrical + energy.evaporation : null;
  const campaignChain = Array.isArray(header.campaign_chain) ? header.campaign_chain.map((value) => scalarText(value)).join("→") || "—" : "—";
  const status = artifact.execution_status;
  const failureText = [artifact.failure?.reason, artifact.failure?.error_message].filter(Boolean).map((value) => scalarText(value)).join(" · ") || "No failure reason or error message was emitted in this artifact.";
  const costProvenance = typeof header.cost_block?.provenance === "string" && header.cost_block.provenance.trim()
    ? header.cost_block.provenance.trim()
    : null;
  const costEstimateNote = header.cost_block && !energy.canonicalCostTotals && hasNumber(energy.totalCost)
    ? `<small>viewer-computed estimate (no emitted cost total)</small>`
    : "";
  return `<header>
    <div class="masthead">
      <svg class="mark" viewBox="0 0 42 42" aria-hidden="true"><circle cx="16" cy="27" r="11" fill="none" stroke="currentColor" stroke-width="1.4"/><ellipse cx="16" cy="27" rx="4.8" ry="11" fill="none" stroke="currentColor"/><path d="M6 23q10-4 20 0M6 31q10 4 20 0M29 7l-4 8 8 4 5-2M25 15l-6 2-3-4" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/><circle cx="30" cy="5" r="2.6" fill="currentColor"/></svg>
      <div class="brand"><strong>DIRECT LEAP</strong> TECHNOLOGIES</div>
      <div class="doc-label">Run report<br><span class="mono">${esc(header.run_id)}</span></div>
    </div>
    <h1>${esc(header.name)}</h1>
    <p class="lede"><b>${hasNumber(peakTemperature) ? `${peakTemperature.toLocaleString()} °C viewer-derived peak` : "peak temperature not emitted"}</b> · ${esc(header.feedstock_id)} · <b>${rows.length} viewer-derived timestep rows</b> · ${esc(campaignChain)}</p>
    <div class="meta-chips">
      <span class="chip">charge ${kg(header.charge_mass_kg, 0)}</span>
      <span class="chip">engine ${esc(header.engine_identity?.name)}</span>
      <span class="chip">schema ${esc(artifact.artifact_schema_version)}</span>
      ${header.c3_dose && Object.keys(header.c3_dose).length ? `<span class="chip accent">C3 dose ${Object.entries(header.c3_dose).map(([key, value]) => `${esc(key.replace(/_kg$/, ""))} ${exactKg(value)}`).join(" · ")}</span>` : ""}
    </div>
    <div class="status-banner ${["failed", "refused"].includes(status) ? "failed" : ""}">
      <div class="status-icon">${status === "ok" ? "✓" : "!"}</div><div><strong>Execution status: ${esc(status)}</strong>
      <p>Lifecycle: ${esc(artifact.lifecycle)}. ${esc(failureText)}</p></div>
    </div>
    <div class="glance">
      <div class="metric"><div class="k">Fe product-ledger projection</div><div class="v">${kg(finalMetal.Fe, 2)}</div></div>
      <div class="metric"><div class="k">${esc(o2Label)}</div><div class="v">${exactKg(o2)}</div></div>
      <div class="metric"><div class="k">Reported energy</div><div class="v">${hasNumber(reportedEnergy) ? `${Number(reportedEnergy).toFixed(1)} <small>kWh electrical + evaporation thermal</small>` : "not emitted"}</div></div>
      <div class="metric"><div class="k">Two-price energy cost</div><div class="v">${header.cost_block ? money(energy.totalCost) : "pending W-A5a"}${costProvenance ? `<small>${esc(costProvenance)}</small>` : ""}${costEstimateNote}</div></div>
    </div>
  </header>`;
}

function yieldDispositionBanner(terminal) {
  const absent = pending(
    "W-A0 / W-A1",
    "Atom-basis available mass, fraction, and denominator are not emitted. Exact product-ledger kg is shown; no yield percentage is invented."
  );
  if (!isRecord(terminal) || !Object.prototype.hasOwnProperty.call(terminal, "yield_disposition")) {
    return absent;
  }
  const payload = terminal.yield_disposition;
  if (payload === null) {
    return pending(
      "W-A0 / W-A1",
      "yield_disposition is a typed producer refusal (OD-3 envelope-null). Feedstock-origin shares are unavailable; exact product-ledger kg is shown; no 0% shares are invented."
    );
  }
  const chartReady = isRecord(payload)
    && Array.isArray(payload.nodes)
    && Array.isArray(payload.links)
    && payload.links.length > 0;
  if (!chartReady) {
    return pending(
      "W-A0 / W-A1",
      "yield_disposition is present but is not a chart-ready origin-to-bin payload. Exact product-ledger kg is shown; no yield percentage is invented."
    );
  }
  return `<div class="note">Feedstock-origin atom fractions render in section 14 as origin-to-bin provenance. Exact product-ledger kg is shown here; no yield percentage is invented in this section.</div>`;
}

function yieldsSection(rows, terminal) {
  const evolved = rows.at(-1).product_ledger_kg_at_hour || rows.at(-1).metal_yields_kg || {};
  const max = Math.max(maxPresent(Object.values(evolved)) ?? 0, 1);
  const chips = ELLINGHAM_ORDER.map((element) => `<div class="yield-chip"><div class="el">${element}</div><div class="kg">${exactKg(evolved[element])} projected</div><div class="bar"><i style="width:${Math.sqrt((n(evolved[element]) ?? 0) / max) * 100}%"></i></div></div>`).join("");
  const gap = yieldDispositionBanner(terminal);
  return section(1, "Product-ledger metal projection at final hour — Ellingham order", "Mixed-account at-hour product-ledger projection from the final hourly row; not recovery-only.", `<div class="yield-track">${chips}</div>${gap}`);
}

function processSection(artifact, rows, spans) {
  const temperature = rows.map((row) => n(row.T_C));
  const pressure = rows.map((row) => n(row.pO2_bar));
  const carrierPressure = rows.map((row) => n(row.p_carrier_bar));
  const hasCarrierPressure = carrierPressure.some((value) => value !== null);
  const carrierIdentities = [...new Set(rows.map((row) => row.carrier_identity).filter((value) => typeof value === "string" && value.trim()).map((value) => value.trim()))];
  const electrical = totalSeries(artifact.timesteps, "energy_electrical_kWh");
  const thermal = totalSeries(artifact.timesteps, "energy_evaporation_thermal_kWh");
  const vaporKeys = [...new Set(rows.flatMap((row) => Object.keys(row.vapor_species_kg_hr || {})))];
  const topVapors = vaporKeys.map((key) => ({ key, peak: maxPresent(rows.map((row) => row.vapor_species_kg_hr?.[key])) ?? 0 })).sort((a, b) => b.peak - a.peak).slice(0, 4);
  const charts = [
    lineChart("temperature-chart", "Melt temperature · °C", [{ label: "T °C", values: temperature, color: COLORS[0] }], { spans, maxLabel: `${maxPresent(temperature)?.toLocaleString() ?? "not emitted"} °C` }),
    lineChart("pressure-chart", "O₂ partial pressure · bar (log scale)", [{ label: "pO₂ bar", values: pressure, color: COLORS[1] }], { log: true, spans, maxLabel: hasNumber(maxPresent(pressure)) ? `${maxPresent(pressure).toExponential(1)} bar` : "not emitted" }),
    lineChart("energy-chart", "Cumulative energy · kWh", [{ label: "electrical", values: electrical, color: COLORS[1] }, { label: "thermal: evaporation total (latent + dissociation breakdown)", values: thermal, color: COLORS[2] }], { zero: true, spans }),
    lineChart("vapor-chart", "Vapor species surges · kg/h", topVapors.map((item, index) => ({ label: item.key, values: rows.map((row) => n(row.vapor_species_kg_hr?.[item.key])), color: COLORS[index] })), { zero: true, spans })
  ];
  if (hasCarrierPressure) {
    charts.splice(2, 0, lineChart("carrier-pressure-chart", "Carrier pressure · bar", [{ label: "carrier bar", values: carrierPressure, color: COLORS[3] }], { spans, maxLabel: `${maxPresent(carrierPressure)?.toExponential(1) ?? "not emitted"} bar` }));
  }
  const carrierIdentity = carrierIdentities.length
    ? `<div class="note"><b>Carrier identity:</b> ${carrierIdentities.map((identity) => `<span class="mono">${esc(identity)}</span>`).join(" · ")}</div>`
    : pending("carrier_identity", "summary.carrier_identity is absent. No carrier identity is inferred.");
  const carrierPressureNote = hasCarrierPressure
    ? ""
    : pending("p_carrier_bar", "summary.p_carrier_bar is absent. P_total − pO₂ is not used as a substitute.");
  return section(2, "Process record — per-hour telemetry", "Frozen timestep summaries; shaded bands follow campaign boundaries.",
    `<div class="stepper"><div class="stepper-head"><div><div class="ct">Timestep inspector</div><output id="step-output">Hour ${artifact.timesteps[0].hour === undefined || artifact.timesteps[0].hour === null ? "not emitted" : esc(artifact.timesteps[0].hour)} · ${esc(rows[0].campaign)}</output></div><span class="status-pill">1 / ${rows.length}</span></div>` +
    `<input id="stepper" type="range" min="0" max="${rows.length - 1}" value="0" step="1" aria-label="Report hour"><div class="range-labels"><span>h ${artifact.timesteps[0].hour === undefined || artifact.timesteps[0].hour === null ? "not emitted" : esc(artifact.timesteps[0].hour)}</span><span>h ${artifact.timesteps.at(-1).hour === undefined || artifact.timesteps.at(-1).hour === null ? "not emitted" : esc(artifact.timesteps.at(-1).hour)}</span></div><div id="current-grid" class="current-grid"></div><div class="timestep-ledger"><div class="ct">Selected timestep ledger · mol-native</div><div id="timestep-ledger"></div></div></div>` +
    `<div class="chart-grid">${charts.join("")}</div>` + carrierIdentity + carrierPressureNote);
}

function renderTimestepLedger(timestep) {
  if (!Object.prototype.hasOwnProperty.call(timestep, "ledger")) {
    return `<div class="pending timestep-ledger-pending">per-hour ledger not captured in this artifact (schema &lt; 0.2.0 or capture disabled)</div>`;
  }
  const ledger = timestep.ledger;
  if (!ledger || typeof ledger !== "object" || Array.isArray(ledger)) {
    return `<div class="pending timestep-ledger-pending">per-hour ledger captured, but the account map is malformed</div>`;
  }
  const accounts = Object.entries(ledger);
  if (!accounts.length) {
    return `<div class="note">Per-hour ledger captured, empty.</div>`;
  }
  const rows = accounts.map(([account, species]) => {
    if (!species || typeof species !== "object" || Array.isArray(species)) {
      return `<tr><td class="mono">${esc(account)}</td><td colspan="2">captured, malformed species map</td></tr>`;
    }
    const entries = Object.entries(species);
    if (!entries.length) {
      return `<tr><td class="mono">${esc(account)}</td><td colspan="2">captured, empty account</td></tr>`;
    }
    return entries.map(([name, value], index) => `<tr>${index === 0 ? `<td class="mono" rowspan="${entries.length}">${esc(account)}</td>` : ""}<td class="mono">${esc(name)}</td><td class="num">${strictMol(value)}</td></tr>`).join("");
  }).join("");
  return `<div class="table-wrap timestep-ledger-wrap"><table><thead><tr><th>Account</th><th>Species</th><th class="num">Amount · mol</th></tr></thead><tbody>${rows}</tbody></table></div>`;
}

function ledgerSection(finalState) {
  const rows = Object.entries(finalState || {}).map(([account, species]) => {
    const entries = Object.entries(species || {});
    return `<tr><td class="mono">${esc(account)}</td><td class="species-list">${entries.length ? entries.map(([name, value]) => `${esc(name)} ${strictMol(value)}`).join(" · ") : "empty"}</td><td class="num">not emitted</td></tr>`;
  }).join("");
  return section(3, "Full terminal ledger", "Every final_state account and species; no product projection or hidden filtering.", `<div class="table-wrap"><table><thead><tr><th>Account</th><th>Species · mol</th><th class="num">Account total · mol</th></tr></thead><tbody>${rows}</tbody></table></div><div class="note">mol-native ledger; kg conversion is a backend (W-A0) step. Account totals were not emitted; none are summed in the viewer.</div>`);
}

function campaignSection(artifact, spans) {
  const cards = spans.map((span) => {
    const steps = artifact.timesteps.slice(span.startIndex, span.endIndex + 1);
    const summaries = steps.map((step) => step.summary);
    const electrical = sumPresent(summaries.map((row) => row.energy_electrical_kWh));
    const evaporation = sumPresent(summaries.map((row) => row.energy_evaporation_thermal_kWh));
    const energy = hasNumber(electrical) && hasNumber(evaporation) ? electrical + evaporation : null;
    const final = summaries.at(-1);
    const temperatures = summaries.map((row) => row.T_C);
    const lowTemperature = temperatures.every(hasNumber) ? minPresent(temperatures) : null;
    const highTemperature = temperatures.every(hasNumber) ? maxPresent(temperatures) : null;
    return `<div class="card"><div class="ct">${esc(span.name)} · h ${esc(steps[0].hour)}–${esc(steps.at(-1).hour)}</div><div class="cbig">${steps.length} <small>viewer-derived timestep rows</small></div>` +
      `<div class="kv"><span>Viewer-derived temperature range</span><b>${hasNumber(lowTemperature) && hasNumber(highTemperature) ? `${lowTemperature}–${highTemperature} °C` : "not emitted"}</b></div>` +
      `<div class="kv"><span>Viewer-derived electrical + evaporation thermal</span><b>${hasNumber(energy) ? `${energy.toFixed(3)} kWh` : "not emitted"}</b></div>` +
      `<div class="kv"><span>End pO₂</span><b>${hasNumber(final.pO2_bar) ? `${Number(final.pO2_bar).toExponential(3)} bar` : "not emitted"}</b></div>` +
      `<div class="kv"><span>End regime</span><b>${esc(final.regime)}</b></div></div>`;
  }).join("");
  return section(4, "Campaign results", "Measured campaign spans and end-state signals from the timestep array.", `<div class="cards">${cards}</div>`);
}

function tapsAndPuritySection(terminal) {
  const stages = Object.entries(terminal.stage_purity || {});
  const hasActivity = stages.some(([, stage]) => stage.activity && typeof stage.activity === "object" && !Array.isArray(stage.activity) && Object.values(stage.activity).some((value) => typeof value === "boolean"));
  const stageRows = stages.map(([key, stage]) => {
    const backendVerdict = typeof stage.verdict === "string" && stage.verdict.trim() ? stage.verdict.trim().toUpperCase() : null;
    const hasMassSupport = [stage.total_kg, stage.designated_kg, stage.impurity_kg].every(hasNumber);
    const verdict = hasMassSupport ? backendVerdict ?? "UNAVAILABLE" : "PENDING";
    const verdictClass = ["pure", "mixed", "contaminated"].includes(verdict.toLowerCase())
      ? verdict.toLowerCase()
      : "unavailable";
    const stageMass = stageMassQualifier(stage.total_kg);
    const activity = stage.activity && typeof stage.activity === "object" && !Array.isArray(stage.activity) ? stage.activity : null;
    const acceptedSpecies = stage.accepted_species || [];
    const speciesList = activity
      ? acceptedSpecies.map((species) => typeof activity[species] === "boolean" ? `${esc(species)} · ${activity[species] ? "ACTIVE" : "IDLE"}` : esc(species)).join("<br>") || "none designated"
      : acceptedSpecies.map((species) => esc(scalarText(species))).join(" · ") || "none designated";
    return `<tr><td>${esc(stage.label || key)}<br><span class="trace mono">${esc(key)}</span></td><td class="species-list">${speciesList}</td>` +
      `<td class="num">${stageMass === null ? exactKg(stage.total_kg) : esc(stageMass)}</td><td class="num">${exactKg(stage.designated_kg)}</td><td class="num">${exactKg(stage.impurity_kg)}</td><td class="num">${stage.purity_fraction === null || verdict === "INDETERMINATE" ? "no material" : !hasMassSupport ? "not emitted" : hasNumber(stage.purity_fraction) ? `${(Number(stage.purity_fraction) * 100).toFixed(4)}%` : "not emitted"}</td><td><span class="verdict ${verdictClass}">${esc(verdict)}</span>${hasMassSupport ? "" : `<br><span class="trace">Verdict pending until stage masses are emitted.</span>`}</td></tr>`;
  }).join("");
  return section(5, "Metal taps & stage purity", "Live backend masses, purity fraction, and verdict. An absent backend verdict is unavailable; the stage-mass label comes from total_kg.",
    `<div class="table-wrap"><table><thead><tr><th>Stage</th><th>Accepted species</th><th class="num">Total</th><th class="num">Designated</th><th class="num">Impurity</th><th class="num">Purity</th><th>Backend verdict</th></tr></thead><tbody>${stageRows}</tbody></table></div>` +
    (hasActivity ? "" : pending("W-A10", "Per-species stage activity is not emitted, so intended-versus-contaminant activity is not inferred.")));
}

function wallAndOxygenSection(artifact, rows) {
  const terminal = artifact.terminal;
  const last = rows.at(-1) || {};
  const wallDeposits = last.wall_deposit_cumulative_kg;
  const wallSpecies = {};
  const wallSegments = wallDeposits && typeof wallDeposits === "object" && !Array.isArray(wallDeposits)
    ? Object.entries(wallDeposits)
    : null;
  let wallComplete = Boolean(wallSegments?.length);
  if (wallSegments) {
    wallSegments.forEach(([segment, species]) => {
      if (!species || typeof species !== "object" || Array.isArray(species)) {
        wallComplete = false;
        return;
      }
      Object.entries(species).forEach(([name, value]) => {
        if (hasNumber(value)) {
          wallSpecies[name] = (wallSpecies[name] || 0) + value;
        } else {
          wallComplete = false;
        }
      });
      if (!Object.keys(species).length) wallComplete = false;
    });
  }
  const wallEvidence = wallSegments
    ? wallSegments.map(([segment, species]) => {
      const rendered = species && typeof species === "object" && !Array.isArray(species)
        ? Object.entries(species).map(([name, value]) => `${esc(name)} ${hasNumber(value) ? exactKg(value) : "not emitted"}`).join(" · ") || "none emitted"
        : "malformed species map";
      return `<tr><td class="mono">${esc(segment)}</td><td>${rendered}</td></tr>`;
    }).join("")
    : "";
  const wallTotal = wallComplete && Object.keys(wallSpecies).length ? sumObject(wallSpecies) : null;
  const pumping = terminal.run_metadata?.cost_rollup_diagnostic?.pumping_diagnostic;
  // status "no_rows" is a computed zero when hours were simulated (the producer evaluates every hour and only
  // skips hours whose vented O2 needs no sub-ambient pumping); with zero simulated hours it is absence.
  const pumpingEnergy = pumping?.status === "no_rows" && rows.length === 0
    ? "not computed — no rows"
    : pumping?.status === "no_rows" && pumping.pumping_electrical_kWh === 0
      ? "0 kWh · no simulated hour needed sub-ambient pumping"
    : (pumping && hasNumber(pumping.pumping_electrical_kWh)
      ? `${Number(pumping.pumping_electrical_kWh).toFixed(6)} kWh`
      : (unavailableText(pumping?.pumping_electrical_kWh) || "not emitted"));
  const o2 = sourceSideO2(last);
  const o2Label = last.O2_metric_label || "O₂ metric label not emitted";
  const wall = `<div class="card"><div class="ct">Observed wall deposits · cumulative timestep series</div><div class="cbig">${hasNumber(wallTotal) ? `${exactKg(wallTotal)} <small>viewer-side sum (no emitted total)</small>` : "not emitted"}</div>${wallSegments ? `<div class="table-wrap"><table><thead><tr><th>Emitted segment</th><th>Species · kg</th></tr></thead><tbody>${wallEvidence}</tbody></table></div>` : ""}<div class="kv"><span>Species</span><b class="mono">${wallComplete ? Object.entries(wallSpecies).map(([key, value]) => `${esc(key)} ${esc(sci(value))}`).join(" · ") || "none emitted" : "not emitted"}</b></div><div class="kv"><span>Current transport</span><b>${esc(last.regime)} · Kn ${sci(last.Kn && typeof last.Kn === "object" ? last.Kn.knudsen_number : last.Kn)}</b></div></div>`;
  const oxygen = `<div class="card"><div class="ct">${esc(o2Label)}</div><div class="cbig">${exactKg(o2)}</div><div class="kv"><span>Metric field</span><b>${sourceSideO2Field(last)}</b></div><div class="kv"><span>Pumping energy</span><b>${esc(pumpingEnergy)}</b></div><div class="kv"><span>Pumping status</span><b>${esc(pumping?.status ?? "not emitted")}</b></div></div>`;
  return section(6, "Wall risk, oxygen & pumping", "Observed deposits and terminal diagnostics only; wall lifetime remains unassessed.", `<div class="cards">${wall}${oxygen}</div>${pending("W-D4", "terminal.wall_lifetime is absent. Wall lifetime is not assessed; this viewer does not issue a CLEAR verdict.")}`);
}

/**
 * VR-11 terminal instrumentation + condensation refusals (SC-50 consumers).
 * Surfaces schema-bearing diagnostics already written into the artifact;
 * never invents shadow-equality when absent.
 */
function vapourRailSection(terminal) {
  const instrumentation = isRecord(terminal.vapour_rail_instrumentation)
    ? terminal.vapour_rail_instrumentation
    : null;
  const refusalsRaw = terminal.condensation_refusals_by_species;
  const refusals = isRecord(refusalsRaw) ? refusalsRaw : null;
  if (!instrumentation && !refusals) {
    return section(
      6.5,
      "Vapour rail instrumentation",
      "Terminal VR-11 diagnostics when emitted by the runner.",
      pending(
        "VR-11",
        "terminal.vapour_rail_instrumentation and terminal.condensation_refusals_by_species were not emitted."
      )
    );
  }
  const overlay = isRecord(instrumentation?.flux_overlay)
    ? instrumentation.flux_overlay
    : {};
  const batch = isRecord(instrumentation?.vapour_batch)
    ? instrumentation.vapour_batch
    : {};
  const shadowEqual =
    instrumentation && Object.prototype.hasOwnProperty.call(instrumentation, "shadow_equal")
      ? instrumentation.shadow_equal
      : null;
  const shadowOutcome = instrumentation?.shadow_outcome ?? "not emitted";
  const catalogEqual = Object.prototype.hasOwnProperty.call(overlay, "catalog_pa_shadow_equal")
    ? overlay.catalog_pa_shadow_equal
    : null;
  const catalogOutcome = overlay.catalog_pa_shadow_outcome ?? "not emitted";
  const unresolvedNoticeSummary = unresolvedVapourNoticeSummary(
    overlay.notices,
    "not reported"
  );
  const capacityBoundSummary = capacitySolveBoundSummary(
    overlay.notices,
    "not reported"
  );
  const estimatedTransportSummary = estimatedTransportParametersSummary(
    overlay.notices,
    "not reported"
  );
  const vrCard = instrumentation
    ? `<div class="card"><div class="ct">Vapour batch · channel authority</div>` +
      `<div class="cbig">${esc(String(batch.n_flux_active ?? "n/a"))} <small>flux-active</small></div>` +
      `<div class="kv"><span>Schema</span><b class="mono">${esc(instrumentation.schema || "not emitted")}</b></div>` +
      `<div class="kv"><span>Requested / refused</span><b>${esc(String(batch.n_requested ?? "n/a"))} / ${esc(String(batch.n_refused ?? "n/a"))}</b></div>` +
      `<div class="kv"><span>Shadow equal (batch vs live)</span><b>${esc(shadowEqual === null || shadowEqual === undefined ? "absent" : String(shadowEqual))}</b></div>` +
      `<div class="kv"><span>Shadow outcome</span><b class="mono">${esc(String(shadowOutcome))}</b></div>` +
      `<div class="kv"><span>Catalog Pa vs live equal</span><b>${esc(catalogEqual === null || catalogEqual === undefined ? "absent" : String(catalogEqual))}</b></div>` +
      `<div class="kv"><span>Catalog Pa shadow outcome</span><b class="mono">${esc(String(catalogOutcome))}</b></div>` +
      `<div class="kv"><span>Unavailable vapour flux</span><b>${esc(unresolvedNoticeSummary)}</b></div>` +
      `<div class="kv"><span>Capacity coupling bound</span><b>${esc(capacityBoundSummary)}</b></div>` +
      `<div class="kv"><span>Estimated transport parameters</span><b>${esc(estimatedTransportSummary)}</b></div>` +
      `</div>`
    : pending("VR-11", "terminal.vapour_rail_instrumentation was not emitted.");
  let refusalBody;
  if (!refusals) {
    refusalBody = pending(
      "B2",
      "terminal.condensation_refusals_by_species was not emitted."
    );
  } else {
    // Normalized envelope is condensation_refusals.v1:
    // {schema, n_species, by_species, has_refusals}. Never treat envelope
    // keys (schema/n_species/…) as species rows.
    const envelopeOk =
      Object.prototype.hasOwnProperty.call(refusals, "by_species") &&
      isRecord(refusals.by_species);
    if (!envelopeOk) {
      refusalBody = pending(
        "B2",
        "terminal.condensation_refusals_by_species missing or malformed by_species envelope."
      );
    } else {
      const bySpecies = refusals.by_species;
      const names = Object.keys(bySpecies).sort();
      const declaredCount = Object.prototype.hasOwnProperty.call(refusals, "n_species")
        ? refusals.n_species
        : names.length;
      const hasRefusals = Object.prototype.hasOwnProperty.call(refusals, "has_refusals")
        ? refusals.has_refusals
        : names.length > 0;
      const rows = names.length
        ? names
            .map((name) => {
              const entry = isRecord(bySpecies[name]) ? bySpecies[name] : {};
              const code = entry.code || entry.reason || entry.status || "recorded";
              return `<div class="kv"><span class="mono">${esc(name)}</span><b>${esc(String(code))}</b></div>`;
            })
            .join("")
        : `<div class="note">${hasRefusals ? "Envelope reports refusals but by_species is empty." : "No condensation refusals recorded for this run."}</div>`;
      refusalBody =
        `<div class="card"><div class="ct">Condensation refusals</div>` +
        `<div class="cbig">${esc(String(declaredCount))} <small>species</small></div>` +
        `<div class="kv"><span>Has refusals</span><b>${esc(String(hasRefusals))}</b></div>` +
        `${rows}</div>`;
    }
  }
  return section(
    6.5,
    "Vapour rail instrumentation",
    "Exact-key batch / shadow comparison and condensation refusals from the frozen artifact.",
    `<div class="cards">${vrCard}${refusalBody}</div>`
  );
}

function taxonomyFieldValue(value) {
  if (value === null) return "emitted null";
  if (Array.isArray(value)) {
    return value.length ? value.map(esc).join(" · ") : "captured, empty";
  }
  return esc(value);
}

function taxonomyFields(record, prefix = "") {
  if (!isRecord(record)) return "";
  return Object.entries(record).map(([key, value]) => {
    const field = prefix ? `${prefix}.${key}` : key;
    if (isRecord(value)) return taxonomyFields(value, field);
    return `<div class="kv"><span class="mono">${esc(field)}</span><b>${taxonomyFieldValue(value)}</b></div>`;
  }).join("");
}

function taxonomyMatchedNodes(entity) {
  if (!Object.prototype.hasOwnProperty.call(entity, "matched_nodes")) {
    return `<div class="note">No matched_nodes field emitted for this classification verdict.</div>`;
  }
  if (!Array.isArray(entity.matched_nodes)) {
    return `<div class="pending"><strong>Matched nodes unavailable</strong><p>terminal.terminal_product_taxonomy.matched_nodes was emitted with a malformed type.</p></div>`;
  }
  if (!entity.matched_nodes.length) {
    return `<div class="note">matched_nodes captured, empty.</div>`;
  }
  return `<div class="cards">${entity.matched_nodes.map((node) => {
    if (!isRecord(node)) {
      return `<div class="card"><div class="ct">Malformed matched node</div></div>`;
    }
    const properties = isRecord(node.properties)
      ? taxonomyFields(node.properties, "properties")
      : `<div class="note">properties not emitted as an object.</div>`;
    const nodeFields = Object.fromEntries(
      Object.entries(node).filter(([key]) => key !== "properties")
    );
    return `<div class="card"><div class="ct">Matched taxonomy node</div>` +
      `<div class="cbig">${esc(node.label ?? node.id ?? "node label not emitted")}</div>` +
      `${taxonomyFields(nodeFields)}${properties}</div>`;
  }).join("")}</div>`;
}

function taxonomyPhysicalComposition(entity) {
  const physical = entity.physical_composition;
  if (!isRecord(physical)) {
    return `<div class="pending"><strong>Physical composition unavailable</strong><p>terminal.terminal_product_taxonomy.physical_composition was not emitted as an object.</p></div>`;
  }
  const speciesKg = isRecord(physical.species_kg) ? physical.species_kg : {};
  const speciesMol = isRecord(physical.species_mol) ? physical.species_mol : {};
  const oxideWtPct = isRecord(physical.oxide_wt_pct) ? physical.oxide_wt_pct : {};
  const species = [...new Set([
    ...Object.keys(speciesKg),
    ...Object.keys(speciesMol),
    ...Object.keys(oxideWtPct),
  ])].sort();
  const speciesRows = species.map((name) => {
    const mass = speciesKg[name];
    const amount = speciesMol[name];
    const wtPct = oxideWtPct[name];
    return `<tr><td class="mono">${esc(name)}</td>` +
      `<td class="num">${isFiniteNumber(mass) ? exactKg(mass) : "not emitted"}</td>` +
      `<td class="num">${isFiniteNumber(amount) ? exactMol(amount) : "not emitted"}</td>` +
      `<td class="num">${isFiniteNumber(wtPct) ? `${Number(wtPct).toLocaleString(undefined, { maximumFractionDigits: 6 })}%` : "not emitted"}</td></tr>`;
  }).join("");
  const classKg = isRecord(physical.class_kg) ? physical.class_kg : {};
  const classRows = Object.entries(classKg).sort(([left], [right]) => left.localeCompare(right)).map(([name, value]) =>
    `<tr><td class="mono">${esc(name)}</td><td class="num">${isFiniteNumber(value) ? exactKg(value) : "not emitted"}</td></tr>`
  ).join("");
  const mass = Object.prototype.hasOwnProperty.call(physical, "mass_kg")
    ? `<div class="card"><div class="ct">Physical terminal-rump mass</div><div class="cbig">${isFiniteNumber(physical.mass_kg) ? exactKg(physical.mass_kg) : "not emitted"}</div></div>`
    : "";
  const hasSpeciesMaps = ["species_kg", "species_mol", "oxide_wt_pct"].some(
    (key) => Object.prototype.hasOwnProperty.call(physical, key)
  );
  const speciesTable = speciesRows
    ? `<div class="table-wrap"><table><thead><tr><th>Physical species</th><th class="num">Mass · kg</th><th class="num">Amount · mol</th><th class="num">Oxide · wt%</th></tr></thead><tbody>${speciesRows}</tbody></table></div>`
    : `<div class="note">${hasSpeciesMaps ? "Physical species maps captured, empty." : "Physical species maps not emitted."}</div>`;
  const classTable = classRows
    ? `<div class="table-wrap"><table><thead><tr><th>Reporting class</th><th class="num">Mass · kg</th></tr></thead><tbody>${classRows}</tbody></table></div>`
    : "";
  const basis = isRecord(physical.basis)
    ? `<div class="note"><b>Physical composition basis</b>${taxonomyFields(physical.basis, "basis")}</div>`
    : "";
  return `${mass}${speciesTable}${classTable}${basis}`;
}

function taxonomyEntity(entity) {
  const verdict = {};
  for (const key of ["display_name", "match_status", "product_class", "assemblage"]) {
    if (Object.prototype.hasOwnProperty.call(entity, key)) verdict[key] = entity[key];
  }
  if (isRecord(entity.properties_panel)) {
    verdict.properties_panel = entity.properties_panel;
  }
  return `<div class="card"><div class="ct">Terminal product taxonomy · classification verdict</div>` +
    `<div class="cbig">${esc(entity.display_name ?? "display_name not emitted")}</div>${taxonomyFields(verdict)}</div>` +
    `${taxonomyMatchedNodes(entity)}${taxonomyPhysicalComposition(entity)}`;
}

function ceramicSection(terminal, hasTimesteps = true) {
  const classified = isRecord(terminal.terminal_product_taxonomy)
    && ["matched_single", "matched_mixture"].includes(terminal.terminal_product_taxonomy.match_status)
    && terminal.terminal_product_taxonomy.product_class === "oxide_ceramic";
  const title = classified ? "Terminal ceramic" : "Cleaned-melt inventory";
  if (!hasTimesteps) {
    return section(7, title, "Product composition requires timestep evidence from an advanced run.",
      `<div class="pending"><strong>Not emitted</strong><p>Terminal ceramic is unavailable because this execution emitted zero timesteps. Initial or unprocessed inventory is not presented as terminal product.</p></div>`);
  }
  const melt = terminal.final_state?.["process.cleaned_melt"] || {};
  const rows = Object.entries(melt).sort((a, b) => (n(b[1]) ?? -Infinity) - (n(a[1]) ?? -Infinity)).map(([species, value]) => `<tr><td class="mono">${esc(species)}</td><td class="num">${exactMol(value)}</td><td class="num">not emitted</td></tr>`).join("");
  const hasTaxonomy = Object.prototype.hasOwnProperty.call(
    terminal,
    "terminal_product_taxonomy",
  );
  let taxonomy;
  if (!hasTaxonomy) {
    taxonomy = pending("W-D7", "terminal.terminal_product_taxonomy is absent. No density, value-grade, use-class, or product label is fabricated.");
  } else if (terminal.terminal_product_taxonomy === null) {
    taxonomy = `<div class="pending"><strong>Terminal taxonomy attempted but unavailable</strong><p>terminal.terminal_product_taxonomy is explicitly null; the producer attempted classification but could not provide the entity.</p></div>`;
  } else if (!isRecord(terminal.terminal_product_taxonomy)) {
    taxonomy = `<div class="pending"><strong>Terminal taxonomy captured but malformed</strong><p>terminal.terminal_product_taxonomy must be an object or explicit null.</p></div>`;
  } else {
    taxonomy = taxonomyEntity(terminal.terminal_product_taxonomy);
  }
  return section(7, `${title} — cleaned melt`, "Cleaned-melt ledger context plus the backend-owned terminal-product taxonomy entity.", `<div class="table-wrap"><table><thead><tr><th>Oxide / species</th><th class="num">Amount · mol</th><th class="num">mol% · emitted</th></tr></thead><tbody>${rows}</tbody></table></div><div class="note">No mol% denominator or projection was emitted; none is derived in the viewer. The mol-native ledger remains visible; kg conversion is a backend (W-A0) step.</div>${taxonomy}`);
}

function costSection(artifact, energy) {
  const prices = artifact.header.cost_block;
  if (!prices) {
    return section(8, "Energy & two-price cost", "Canonical prices come only from header.cost_block.",
      pending("W-A5a", "header.cost_block is absent. Energy cost cannot be calculated without backend-provided prices."));
  }
  const hasCostShare = hasNumber(energy.totalCost) && energy.totalCost !== 0;
  const electricalShare = hasCostShare ? energy.electricalCost / energy.totalCost * 100 : null;
  const provenance = typeof prices.provenance === "string" && prices.provenance.trim()
    ? `<div class="note"><b>Cost provenance:</b> ${esc(prices.provenance.trim())}</div>`
    : "";
  const pumpingDisplay = hasNumber(energy.pumpingElectrical)
    ? `${energy.pumpingElectrical.toFixed(6)} kWh · ${money(energy.pumpingElectricalCost)}`
    : (energy.pumpingUnavailable || "excluded / not emitted");
  const pumpingRows = energy.canonicalCostTotals
    ? `<div class="kv"><span>Process electrical</span><b>${hasNumber(energy.processElectrical) ? `${energy.processElectrical.toFixed(6)} kWh · ${money(energy.processElectricalCost)}` : "not emitted"}</b></div><div class="kv"><span>Pumping</span><b>${esc(pumpingDisplay)}</b></div>`
    : "";
  const basisNote = typeof energy.basisNote === "string" && energy.basisNote.trim()
    ? `<div class="note"><b>Cost basis:</b> ${esc(energy.basisNote.trim())}</div>`
    : "";
  const electricalHeadline = hasNumber(energy.electrical)
    ? `${energy.electrical.toFixed(6)} <small>kWh</small>`
    : esc(energy.electricalUnavailable || "not emitted");
  const totalLabel = hasNumber(energy.totalCost) ? money(energy.totalCost) : esc(energy.electricalUnavailable || "not emitted");
  const electricalTotalText = hasNumber(energy.electrical) ? energy.electrical.toFixed(6) : (energy.electricalUnavailable || "not emitted");
  const totalFormula = energy.canonicalCostTotals
    ? `<div class="note"><b>Total ${totalLabel}</b> binds terminal.cost_totals: ${esc(electricalTotalText)} kWh total electrical plus ${hasNumber(energy.thermal) ? energy.thermal.toFixed(6) : "not emitted"} kWh evaporation thermal. Latent (${hasNumber(energy.latent) ? energy.latent.toFixed(6) : "not emitted"} kWh) and dissociation (${hasNumber(energy.dissociation) ? energy.dissociation.toFixed(6) : "not emitted"} kWh) are the breakdown of evaporation thermal, not additional energy.</div>`
    : hasNumber(energy.totalCost)
      ? `<div class="note"><b>Total ${money(energy.totalCost)} · viewer-computed estimate (no emitted cost total)</b> = ${hasNumber(energy.electrical) ? energy.electrical.toFixed(6) : "not emitted"} kWh × ${money(prices.electrical_cost_per_kWh)} + ${hasNumber(energy.thermal) ? energy.thermal.toFixed(6) : "not emitted"} kWh evaporation thermal × ${money(prices.solar_heat_cost_per_kWh)}. Latent (${hasNumber(energy.latent) ? energy.latent.toFixed(6) : "not emitted"} kWh) and dissociation (${hasNumber(energy.dissociation) ? energy.dissociation.toFixed(6) : "not emitted"} kWh) are the breakdown of evaporation thermal, not additional energy.</div>`
      : pending("cost estimate", "One or more required energy or price values were not emitted, so the viewer did not compute a total.");
  return section(8, "Energy & two-price cost", "Canonical prices come only from header.cost_block.",
    provenance + basisNote + `<div class="cards"><div class="card"><div class="ct">Electrical</div><div class="cbig">${electricalHeadline}</div>${pumpingRows}<div class="kv"><span>Price</span><b>${money(prices.electrical_cost_per_kWh)} / kWh</b></div><div class="kv"><span>Subtotal</span><b>${hasNumber(energy.electricalCost) ? money(energy.electricalCost) : esc(energy.electricalUnavailable || "not emitted")}</b></div></div>` +
    `<div class="card"><div class="ct">Solar heat · evaporation thermal total</div><div class="cbig">${hasNumber(energy.thermal) ? `${energy.thermal.toFixed(6)} <small>kWh</small>` : "not emitted"}</div><div class="kv"><span>Latent breakdown</span><b>${hasNumber(energy.latent) ? `${energy.latent.toFixed(6)} kWh` : "not emitted"}</b></div><div class="kv"><span>Dissociation breakdown</span><b>${hasNumber(energy.dissociation) ? `${energy.dissociation.toFixed(6)} kWh` : "not emitted"}</b></div><div class="kv"><span>Price</span><b>${money(prices.solar_heat_cost_per_kWh)} / kWh</b></div><div class="kv"><span>Subtotal</span><b>${money(energy.thermalCost)}</b></div></div></div>` +
    `${hasCostShare ? `<div class="cost-stack" aria-label="Cost share"><span style="width:${electricalShare}%"></span><span style="width:${100 - electricalShare}%"></span></div><div class="legend"><span><i class="swatch" style="background:var(--blue)"></i>electrical cost</span><span><i class="swatch" style="background:var(--green)"></i>solar-heat cost</span></div>` : pending("energy values", "Cost share is unavailable because one or more energy or price values were not emitted.")}` +
    totalFormula);
}

function provenanceSection(artifact) {
  const meta = artifact.terminal.run_metadata || {};
  const closure = artifact.terminal.mass_balance_closure || {};
  const confidence = artifact.terminal.confidence;
  const confidenceGrade = confidence && typeof confidence === "object" && !Array.isArray(confidence)
    && typeof confidence.grade === "string" && confidence.grade.trim()
    ? confidence.grade.trim()
    : null;
  const confidenceReasons = confidence && typeof confidence === "object" && !Array.isArray(confidence)
    && Array.isArray(confidence.reasons)
    ? confidence.reasons.filter((reason) => typeof reason === "string" && reason.trim())
    : [];
  // Copy terminal.confidence as emitted text. Do not min()-fold other keys,
  // do not map grade onto stage-purity CSS (pure/mixed/contaminated), and
  // omit the banner when the key is absent.
  const confidenceContent = confidenceGrade || confidenceReasons.length
    ? `<div class="note" data-run-level-confidence="emitted"><b>Emitted run-level grade:</b>` +
      (confidenceGrade ? ` <span class="mono">${esc(confidenceGrade)}</span>` : "") +
      (confidenceReasons.length
        ? `<ul>${confidenceReasons.map((reason) => `<li>${esc(reason)}</li>`).join("")}</ul>`
        : "") +
      `</div>`
    : "";
  const hoursRequested = meta.hours_requested === undefined || meta.hours_requested === null ? "not emitted" : meta.hours_requested;
  const hoursCompleted = meta.hours_completed === undefined || meta.hours_completed === null ? "not emitted" : meta.hours_completed;
  const facts = [
    ["Artifact schema", artifact.artifact_schema_version], ["Runner schema", meta.schema_version],
    ["Backend evidence", meta.evidence_class], ["Backend authoritative", meta.backend_authoritative],
    ["Certification allowed", meta.certification_allowed], ["Hours requested / completed", `${hoursRequested} / ${hoursCompleted}`],
    ["Mass-balance residual", `${sci(closure.residual_pct ?? closure.residual)} % · ${closure.basis || "basis not emitted"}`],
    ["Kernel commit", artifact.header.engine_identity?.kernel_commit_sha ?? "not emitted"],
    ["Engine cache version", artifact.header.engine_identity?.cache_version ?? "not emitted"]
  ];
  return section(9, "Provenance & confidence", "Status-bearing metadata preserved from the frozen artifact. Copied from the emitted key when present; no tier is computed here.", `<div class="table-wrap"><table><tbody>${facts.map(([key, value]) => `<tr><th>${esc(key)}</th><td class="mono">${esc(value)}</td></tr>`).join("")}</tbody></table></div>${confidenceContent}`);
}

function panelRegistry() {
  return Array.isArray(globalThis.ReportPanels) ? globalThis.ReportPanels : [];
}

function appendRunDiagnostics(container, artifact) {
  const knownFlagCodes = new Set([
    "run_hour_budget_exhausted_mid_campaign",
    "campaign_time_cap_unconverged",
    "c4_time_capped_without_na_endpoint",
  ]);
  const metadata = artifact?.terminal?.run_metadata || {};
  const runFlags = Array.isArray(metadata.run_flags)
    ? metadata.run_flags
    : metadata.run_flags == null ? [] : [metadata.run_flags];
  const campaignStops = Array.isArray(metadata.campaign_stops)
    ? metadata.campaign_stops
    : [];
  const entries = runFlags.map((flag) => ({ campaign: null, flag }));
  for (const stop of campaignStops) {
    for (const flag of Array.isArray(stop?.flags) ? stop.flags : []) {
      entries.push({ campaign: stop.campaign, flag });
    }
  }
  if (!entries.length) return;

  const sectionElement = document.createElement("section");
  sectionElement.className = "card";
  const title = document.createElement("h2");
  title.textContent = "Run diagnostics";
  sectionElement.appendChild(title);
  const list = document.createElement("ul");
  for (const { campaign, flag } of entries) {
    const item = document.createElement("li");
    const code = flag && typeof flag === "object" && !Array.isArray(flag)
      ? flag.code
      : null;
    const detail = flag && typeof flag === "object" && !Array.isArray(flag)
      ? flag.detail
      : null;
    const text = knownFlagCodes.has(code)
      ? `${code}${detail === undefined ? "" : `: ${JSON.stringify(detail)}`}`
      : typeof flag === "string" ? flag : JSON.stringify(flag);
    item.textContent = campaign ? `${campaign} · ${text}` : text;
    list.appendChild(item);
  }
  sectionElement.appendChild(list);
  container.appendChild(sectionElement);
}

function panelSectionsHtml(artifact, rows, spans, energy) {
  return panelRegistry().map((panel, index) => {
    // Read the id BEFORE the try: a null entry made the catch block itself
    // throw on `panel.id`, which escaped containment and replaced the whole
    // report with the fatal panel. One bad entry costs its own section, never
    // the report.
    const id = panel && typeof panel === "object" && typeof panel.id === "string" && panel.id.trim()
      ? panel.id.trim()
      : `panel-${index}`;
    const failed = (message) => `<section class="card" id="${esc(id)}"><h2>${esc(id)}</h2>` +
      `<div class="pending"><strong>Panel failed to render</strong><p class="mono">${esc(message)}</p></div></section>`;
    if (!panel || typeof panel !== "object" || typeof panel.render !== "function") {
      return failed("panel did not provide a render() function");
    }
    let html;
    try {
      html = panel.render(artifact, rows, spans, energy);
    } catch (error) {
      return failed(error && error.message ? error.message : String(error));
    }
    // A non-string return is coerced by join(): an object splices
    // "[object Object]" between sections. Absent output is a panel opting out.
    if (html === undefined || html === null) return "";
    if (typeof html !== "string") {
      return failed(`panel render() returned ${Array.isArray(html) ? "an array" : typeof html}, not HTML`);
    }
    return html;
  }).join("");
}

function renderCurrent(artifact, index) {
  const timestep = artifact.timesteps[index];
  const row = timestep.summary;
  const hour = timestep.hour === undefined || timestep.hour === null ? "not emitted" : scalarText(timestep.hour);
  $("#step-output").textContent = `Hour ${hour} · ${scalarText(row.campaign ?? "campaign not emitted")}`;
  $(".status-pill").textContent = `${index + 1} / ${artifact.timesteps.length}`;
  $("#current-grid").innerHTML = [
    ["Temperature", hasNumber(row.T_C) ? `${Number(row.T_C).toLocaleString()} °C` : "not emitted"], ["Total pressure", hasNumber(row.P_total_bar) ? `${Number(row.P_total_bar).toExponential(3)} bar` : "not emitted"],
    ["pO₂", hasNumber(row.pO2_bar) ? `${Number(row.pO2_bar).toExponential(3)} bar` : "not emitted"], ["Carrier pressure", hasNumber(row.p_carrier_bar) ? `${Number(row.p_carrier_bar).toExponential(3)} bar` : "not emitted"],
    ["Carrier identity", typeof row.carrier_identity === "string" && row.carrier_identity.trim() ? row.carrier_identity.trim() : "not emitted"], ["Electrical", hasNumber(row.energy_electrical_kWh) ? `${Number(row.energy_electrical_kWh).toFixed(4)} kWh` : "not emitted"],
    ["Evaporation thermal", hasNumber(row.energy_evaporation_thermal_kWh) ? `${Number(row.energy_evaporation_thermal_kWh).toFixed(4)} kWh` : "not emitted"], [row.O2_metric_label || "O₂ metric label not emitted", kg(sourceSideO2(row), 4)],
    ["Regime", row.regime], ["Kn", row.Kn == null ? "not emitted" : row.Kn && typeof row.Kn === "object" ? sci(row.Kn.knudsen_number) : sci(row.Kn)]
  ].map(([key, value]) => `<div class="current"><div class="k">${esc(key)}</div><div class="v">${esc(value)}</div></div>`).join("");
  $("#timestep-ledger").innerHTML = renderTimestepLedger(timestep);
  updateMarkers(index, artifact.timesteps.length);
  panelRegistry().forEach((panel, panelIndex) => {
    // Guard the entry itself: a null registry entry threw here, outside the
    // try, and took the whole render down on every scrub.
    if (!panel || typeof panel !== "object" || typeof panel.onTimestep !== "function") return;
    try {
      panel.onTimestep(artifact, index);
    } catch (error) {
      const id = typeof panel.id === "string" && panel.id.trim() ? panel.id.trim() : `panel-${panelIndex}`;
      console.error(`panel ${id} onTimestep failed:`, error);
    }
  });
}

function render(artifact) {
  if (!artifact || !Array.isArray(artifact.timesteps) || !artifact.header || !artifact.terminal) {
    throw new Error("Artifact is missing the required header, timesteps, or terminal envelope fields.");
  }
  const schemaMajor = Number.parseInt(String(artifact.artifact_schema_version).split(".")[0], 10);
  if (!Number.isInteger(schemaMajor) || schemaMajor !== SUPPORTED_ARTIFACT_SCHEMA_MAJOR) {
    throw new Error(`Unsupported artifact schema ${artifact.artifact_schema_version ?? "(missing)"}; this viewer supports major ${SUPPORTED_ARTIFACT_SCHEMA_MAJOR}.`);
  }
  const rows = artifact.timesteps.map((timestep) => timestep.summary);
  const spans = campaignSpans(artifact.timesteps);
  const energy = {
    electrical: sumPresent(rows.map((row) => row.energy_electrical_kWh)),
    evaporation: sumPresent(rows.map((row) => row.energy_evaporation_thermal_kWh)),
    latent: sumPresent(rows.map((row) => row.energy_latent_kWh)),
    dissociation: sumPresent(rows.map((row) => row.energy_dissociation_kWh))
  };
  energy.thermal = energy.evaporation;
  const canonicalCostTotals = artifact.terminal.cost_totals && typeof artifact.terminal.cost_totals === "object" && !Array.isArray(artifact.terminal.cost_totals)
    ? artifact.terminal.cost_totals
    : null;
  if (canonicalCostTotals) {
    energy.canonicalCostTotals = true;
    energy.processElectrical = n(canonicalCostTotals.process_electrical_energy_kWh);
    energy.pumpingElectrical = n(canonicalCostTotals.pumping_electrical_energy_kWh);
    energy.pumpingUnavailable = unavailableText(canonicalCostTotals.pumping_electrical_energy_kWh)
      || unavailableText(canonicalCostTotals.pumping_electrical_cost_usd);
    energy.electrical = n(canonicalCostTotals.electrical_energy_kWh);
    energy.thermal = n(canonicalCostTotals.evaporation_thermal_energy_kWh);
    energy.processElectricalCost = n(canonicalCostTotals.process_electrical_cost_usd);
    energy.pumpingElectricalCost = n(canonicalCostTotals.pumping_electrical_cost_usd);
    energy.electricalCost = n(canonicalCostTotals.electrical_cost_usd);
    energy.thermalCost = n(canonicalCostTotals.solar_heat_cost_usd);
    energy.totalCost = n(canonicalCostTotals.total_cost_usd);
    energy.electricalUnavailable = unavailableText(canonicalCostTotals.electrical_energy_kWh)
      || unavailableText(canonicalCostTotals.total_cost_usd);
    energy.basisNote = canonicalCostTotals.basis_note;
  } else {
    energy.canonicalCostTotals = false;
    energy.electricalCost = hasNumber(energy.electrical) && hasNumber(artifact.header.cost_block?.electrical_cost_per_kWh) ? energy.electrical * Number(artifact.header.cost_block.electrical_cost_per_kWh) : null;
    energy.thermalCost = hasNumber(energy.thermal) && hasNumber(artifact.header.cost_block?.solar_heat_cost_per_kWh) ? energy.thermal * Number(artifact.header.cost_block.solar_heat_cost_per_kWh) : null;
    energy.totalCost = hasNumber(energy.electricalCost) && hasNumber(energy.thermalCost) ? energy.electricalCost + energy.thermalCost : null;
  }
  const timestepSections = rows.length
    ? yieldsSection(rows, artifact.terminal) + processSection(artifact, rows, spans) + campaignSection(artifact, spans)
    : section(1, "Per-hour telemetry", "No timestep rows were emitted for this run.", `<div class="pending"><strong>Not emitted</strong><p>This execution has zero timesteps; header, failure, and terminal data remain available below.</p></div>`);
  $("#report").innerHTML = makeHeader(artifact, rows, energy) + timestepSections +
    ledgerSection(artifact.terminal.final_state) +
    tapsAndPuritySection(artifact.terminal) + wallAndOxygenSection(artifact, rows) +
    vapourRailSection(artifact.terminal) + ceramicSection(artifact.terminal, rows.length > 0) +
    panelSectionsHtml(artifact, rows, spans, energy) +
    costSection(artifact, energy) + provenanceSection(artifact) +
    `<footer class="footer"><span>Frozen flatfile report · engine-free · artifact-only rendering</span><a href="./settings.html${RUN_QUERY}">Captured settings</a><span class="mono">${esc(artifact.header.run_id)}</span></footer>`;
  appendRunDiagnostics($("#report"), artifact);
  if (rows.length) {
    const stepper = $("#stepper");
    stepper.addEventListener("input", () => renderCurrent(artifact, Number(stepper.value)));
    renderCurrent(artifact, 0);
  }
}

fetch(ARTIFACT_URL)
  .then((response) => {
    if (!response.ok) throw new Error(`Artifact request failed (${response.status})`);
    return response.json();
  })
  .then(render)
  .catch((error) => {
    $("#report").innerHTML = `<div class="fatal"><div class="eyebrow">Report unavailable</div><h1>Could not read the frozen artifact</h1><p>${esc(error.message)}</p><p>If your browser blocks local <code>file:</code> fetches, serve this directory with any offline local static server and open <code>index.html</code> there.</p></div>`;
  });
