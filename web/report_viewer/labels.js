"use strict";

(function exposeReportLabels(root) {
  const CAPACITY_SOLVE_EXCLUSION_TOKEN = "capacity_solve_excludes_unavailable_species";
  const SUBSCRIPTS = Object.freeze({
    0: "₀", 1: "₁", 2: "₂", 3: "₃", 4: "₄",
    5: "₅", 6: "₆", 7: "₇", 8: "₈", 9: "₉"
  });

  const ACCOUNT_LABELS = Object.freeze({
    "process.cleaned_melt": "Cleaned melt",
    "process.condensation_train": "Condensation train",
    "process.overhead_gas": "Overhead gas",
    "process.wall_deposit": "Wall deposit",
    "process.metal_phase": "Metal pool",
    "process.metal_phase_bottom_pool": "Metal pool (bottom)",
    "process.metal_phase_float_layer": "Metal pool (float)",
    "process.solid_char_carbon": "Solid char",
    "process.raw_feedstock": "Unprocessed charge",
    "process.spent_reductant_residue": "Spent reductant",
    "process.reagent_inventory": "Reagent inventory",
    "process.c7_al_credit": "Al credit line",
    "process.stage0_carbonate_feed": "Stage 0 carbonate feed",
    "process.stage0_perchlorate_feed": "Stage 0 perchlorate feed",
    "process.stage0_salt_feed": "Stage 0 salt feed",
    "process.stage0_volatile_feed": "Stage 0 volatile feed",
    "process.condensation_retained_holdup": "Condensation-train holdup",
    "terminal.offgas": "Offgas",
    "terminal.slag": "Slag",
    "terminal.drain_tap_material": "Tapped metal",
    "terminal.chromium_condensed_oxide_stored": "Stored chromium oxide",
    "terminal.oxygen_stage0_stored": "O₂ stored · Stage 0",
    "terminal.oxygen_mre_anode_stored": "O₂ stored · MRE anode",
    "terminal.oxygen_melt_offgas_stored": "O₂ stored · melt offgas",
    "terminal.oxygen_melt_offgas_captured": "O₂ captured · melt offgas",
    "terminal.oxygen_melt_offgas_vented_to_vacuum": "O₂ vented · melt offgas",
    "terminal.oxygen_bubbler_external_vented_to_vacuum": "O₂ vented · bubbler",
    "terminal.stage0_chloride_salt_phase": "Stage 0 chloride salt",
    "terminal.stage0_salt_phase": "Stage 0 salt phase",
    "terminal.stage0_sulfide_matte": "Stage 0 sulfide matte",
    "terminal.stage0_residual_carbonate_carbon": "Stage 0 residual carbonate carbon",
    "terminal.stage0_residual_refractory_carbon": "Stage 0 residual refractory carbon",
    "reservoir.oxygen_cistern_liquid_inventory": "O₂ cistern (LOX)",
    "reservoir.fo2_buffer": "fO₂ buffer",
    "reservoir.stage0_oxidant": "Stage 0 oxidant",
    "reservoir.stage0_process_gas": "Stage 0 process gas"
  });

  // These helpers stringify their input, so a non-scalar would surface as
  // "[object Object]" inside a label. Malformed data says so instead.
  function scalarText(value, missing = "not emitted") {
    return value !== null && typeof value === "object"
      ? `malformed (${Array.isArray(value) ? "array" : "object"})`
      : String(value ?? missing);
  }

  function fmtNum(value, unit = "") {
    if (typeof value === "boolean") return "not emitted";
    if (typeof value !== "number" || !Number.isFinite(value)) return "not emitted";
    const numeric = value;
    const suffix = unit ? ` ${unit}` : "";
    if (numeric === 0) return `0${suffix}`;
    if (Math.abs(numeric) < 1e-3) return `${numeric.toExponential(2)}${suffix}`;
    return `${numeric.toLocaleString(undefined, { maximumSignificantDigits: 4 })}${suffix}`;
  }

  const hasNumber = (value) => typeof value === "number" && Number.isFinite(value);

  function stageMassQualifier(totalKg) {
    if (!hasNumber(totalKg)) return null;
    if (totalKg < 0) return null;
    if (totalKg === 0) return "empty";
    if (totalKg > 0 && totalKg < 0.01) return "trace (<0.01 kg)";
    return null;
  }

  function exactValue(value, unit = "") {
    return hasNumber(value)
      ? `<span title="${esc(`${String(value)}${unit ? ` ${unit}` : ""}`)}">${esc(fmtNum(value, unit))}</span>`
      : "not emitted";
  }

  const isHashLike = (value) => typeof value === "string"
    && /^(?:[0-9a-f]{24,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/i.test(value.trim());

  function fmtRunId(id) {
    const value = scalarText(id, "");
    return isHashLike(value) ? `${value.slice(0, 8)}…` : value;
  }

  function priceAuthority(artifact) {
    const rollup = artifact?.terminal?.run_metadata?.cost_rollup_diagnostic;
    if (!rollup || typeof rollup !== "object" || Array.isArray(rollup)) return null;
    const basis = typeof rollup.price_basis === "string" ? rollup.price_basis.trim() : "";
    const count = hasNumber(rollup.owner_ratify_placeholder_count)
      ? rollup.owner_ratify_placeholder_count
      : null;
    const placeholders = Array.isArray(rollup.owner_ratify_placeholders) ? rollup.owner_ratify_placeholders : [];
    const names = placeholders
      .map((item) => item && typeof item === "object" && !Array.isArray(item) ? item.name : null)
      .filter((name) => typeof name === "string" && name.trim())
      .map((name) => name.trim());
    const flagged = (count !== null && count > 0)
      || placeholders.some((item) => item && typeof item === "object" && !Array.isArray(item)
        && item.status === "owner-ratify-placeholder");
    return flagged ? { basis, count, names } : null;
  }

  function priceAuthorityNote(authority, extraClass = "") {
    if (!authority) return "";
    const authorityParts = [
      authority.basis ? `basis <span class="mono">${esc(authority.basis)}</span>` : null,
      authority.count !== null && authority.count > 0
        ? `${esc(fmtNum(authority.count))} placeholder price parameter${authority.count === 1 ? "" : "s"} awaiting owner ratification`
        : null,
      authority.names.length
        ? `parameters ${authority.names.map((name) => `<span class="mono">${esc(name)}</span>`).join(", ")}`
        : null
    ].filter(Boolean);
    const classSuffix = typeof extraClass === "string" && extraClass.trim()
      ? ` ${esc(extraClass.trim())}`
      : "";
    return `<div class="note${classSuffix}"><b>Price authority:</b> ${authorityParts.join(" · ")}</div>`;
  }

  function prettySpecies(name) {
    const value = scalarText(name, "");
    if (!/^(?:[A-Z][a-z]?\d*)+$/.test(value)) return value;
    return value.replace(/\d/g, (digit) => SUBSCRIPTS[digit]);
  }

  function accountLabel(account) {
    // Return the marker verbatim — the title-casing below would render it as
    // "Malformed (Object)" and break the shared vocabulary.
    if (account !== null && typeof account === "object") return scalarText(account);
    const value = scalarText(account, "");
    if (ACCOUNT_LABELS[value]) return ACCOUNT_LABELS[value];
    const wallSegment = value.match(/^process\.wall_deposit_segment_stage_(\d+)_to_stage_(\d+)$/);
    if (wallSegment) return `Wall deposit · stage ${wallSegment[1]}→${wallSegment[2]}`;
    const reagent = value.match(/^reservoir\.reagent\.(.+)$/);
    if (reagent) return `Reagent reserve · ${prettySpecies(reagent[1])}`;
    const withoutPrefix = value.includes(".") ? value.split(".").slice(1).join(" ") : value;
    const words = withoutPrefix.replace(/[._]+/g, " ").trim();
    return words ? words.replace(/\b\w/g, (character) => character.toUpperCase()) : "Unclassified account";
  }

  // Snake/kebab feedstock ids → readable title case (lunar_mare_low_ti → Lunar Mare Low Ti).
  function prettyFeedstock(id) {
    // As accountLabel: the title-casing below would corrupt the marker.
    if (id !== null && typeof id === "object") return scalarText(id);
    const value = scalarText(id, "").trim();
    if (!value) return "not emitted";
    return value
      .replace(/[_-]+/g, " ")
      .replace(/\s+/g, " ")
      .trim()
      .replace(/\b[a-z]/g, (character) => character.toUpperCase());
  }

  // Subscript digits inside free-text chemical tokens (O2 → O₂) without inventing species.
  function prettyChemText(text) {
    return scalarText(text, "").replace(/\b(?:[A-Z][a-z]?\d*)+\b/g, (token) => prettySpecies(token));
  }

  function unresolvedVapourNoticeSummary(notices, missing = "not reported") {
    if (!Array.isArray(notices)) return missing;
    const unresolved = notices
      .filter((notice) => notice && notice.kind === "vapour_batch_unresolved")
      .map((notice) => {
        const species = notice.species || "unknown species";
        const hour = notice.hour === null || notice.hour === undefined
          ? "unknown hour"
          : `hour ${notice.hour}`;
        return `${species}, ${hour}: ${notice.reason || "unresolved"}`;
      });
    return unresolved.length ? unresolved.join("; ") : "none";
  }

  function capacitySolveBoundSummary(notices, missing = "not reported") {
    if (!Array.isArray(notices)) return missing;
    const flags = notices
      .filter((notice) => notice && notice.kind === CAPACITY_SOLVE_EXCLUSION_TOKEN)
      .map((notice) => {
        const excluded = Array.isArray(notice.excluded_species)
          ? notice.excluded_species
              .filter((item) => item && typeof item.species === "string")
              .map((item) => `${item.species}: ${item.reason || "unavailable"}`)
              .join(", ")
          : "species not reported";
        const direction = notice.bound_direction || {};
        return `${excluded}; resolved fluxes ${direction.resolved_fluxes || "bound not reported"}; headspace pressure ${direction.headspace_pressure || "bound not reported"}`;
      });
    return flags.length ? flags.join("; ") : "none";
  }

  function estimatedTransportParametersSummary(notices, missing = "not reported") {
    if (!Array.isArray(notices)) return missing;
    const estimates = notices
      .filter((notice) => notice && notice.kind === "transport_parameters_estimated")
      .map((notice) => {
        const species = notice.species || "unknown species";
        const method = notice.method || "method not reported";
        const flag = notice.flag || "flag not reported";
        const sigma = Number.isFinite(notice.sigma_angstrom)
          ? `${notice.sigma_angstrom} Å`
          : "not reported";
        const epsilon = Number.isFinite(notice.epsilon_over_k_K)
          ? `${notice.epsilon_over_k_K} K`
          : "not reported";
        const inputs = notice.inputs && typeof notice.inputs === "object"
          ? Object.entries(notice.inputs)
              .map(([key, value]) => `${key}=${String(value)}`)
              .join(", ")
          : "inputs not reported";
        return `${species}: ${method} (${flag}); sigma ${sigma}; epsilon/k ${epsilon}; inputs ${inputs}`;
      });
    return estimates.length ? estimates.join("; ") : "none";
  }

  // One stable species colour grammar for every panel (bars, ribbons, chips, stage fills).
  // Keyed by the token's LEAD element so a family shares a hue (Fe/FeO/FeSi, Si/SiO/SiO2, Na/Na2O…);
  // mid-lightness hues chosen to stay legible on both themes. Unlisted species get a deterministic
  // hash-hue fallback so the same token is always the same colour — never a per-panel hardcode.
  const SPECIES_FAMILY_COLORS = Object.freeze({
    Fe: "#d95f02", Si: "#7570b3", Na: "#e7298a", K: "#984ea3", Mg: "#1b9e77",
    Ca: "#66a61e", Al: "#a6761d", Cr: "#e6ab02", Mn: "#b15928", Ti: "#35978f",
    O: "#2b8cbe", N: "#7f7f7f", Ar: "#9e9e9e", He: "#bdbdbd", C: "#607d8b",
    P: "#f06292", S: "#c2a300", Cl: "#4db6ac", Co: "#f4734f"
  });

  function speciesColor(name) {
    const value = String(name ?? "").trim();
    if (!value) return "#888888";
    const element = (value.match(/^([A-Z][a-z]?)/) || [])[1];
    if (element && SPECIES_FAMILY_COLORS[element]) return SPECIES_FAMILY_COLORS[element];
    const family = element || value;
    let hash = 0;
    for (let i = 0; i < family.length; i += 1) hash = (hash * 31 + family.charCodeAt(i)) >>> 0;
    return `hsl(${hash % 360}, 45%, 52%)`;
  }

  // Escape untrusted artifact/URL text before interpolating into innerHTML. Shared so panel
  // modules (loaded separately from report-viewer.js) reach the SAME helper instead of
  // redefining a security primitive. Matches the shell's local esc() byte-for-byte.
  function esc(value) {
    return scalarText(value).replace(/[&<>'"]/g, (character) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;"
    }[character]));
  }

  root.ReportLabels = Object.freeze({
    scalarText, fmtNum, fmtRunId, prettySpecies, accountLabel, prettyFeedstock,
    prettyChemText, speciesColor, hasNumber, exactValue, isHashLike,
    priceAuthority, priceAuthorityNote, stageMassQualifier,
    unresolvedVapourNoticeSummary, capacitySolveBoundSummary,
    estimatedTransportParametersSummary, esc, CAPACITY_SOLVE_EXCLUSION_TOKEN
  });
}(globalThis));
