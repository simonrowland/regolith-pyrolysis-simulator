# Runner Output Schema

This document pins the JSON contract produced by the
`simulator.runner` module and the `python -m simulator.runner` CLI.
It is the single source of truth for both the CLI and the SocketIO
stream's `per_hour_summary` frames; the schema is asserted in
`tests/test_runner_smoke.py::test_runner_schema_shape_contract`.

**Schema version:** `1.10.0`

Schema 1.10.0 adds the unconditional `activity_sources` sibling map to the
vapor-pressure source report. Per-species source entries remain their original
scalar source strings. The activity map records the rung, citation or `ideal`,
single-cation mole fraction, and reason for each pressure that used the
melt-activity ladder. An optional `warning` is included when the shared
resolver reports a temperature-domain warning for its published coefficient.
This branch keeps `RUNNER_SCHEMA_VERSION` at `1.10.0`; after this change lands,
the concurrent b-1146 branch must rebase its schema version to `1.11.0`.

Schema 1.10.0 also carries the b-1338 surface-backpressure ledger. Each
per-hour row always has `surface_backpressure_flags` and
`crown_wall_pO2_zero_limit` (empty lists when the hour has none).
`degraded_path_engagement` adds `crown_geometry_defaulted`,
`sweep_throughput_defaulted`, `defaulted_duct_geometry`,
`sink_pressure_extrapolation`, `crown_wall_pO2_zero_limit`,
`wall_condensation_thermo_extrapolated`, `antoine_pole_clausius_extension`,
`wall_saturation_pressure_out_of_validated_range`,
`wall_pO2_unknown_pO2_free_route_used`, and
`crown_saturation_unavailable`. Each per-hour row also always has
`crown_saturation_unavailable` (empty when every crown species had a
finite sink). A refused row carries `outcome` `bounded_full_capture`:
the sink is the full-capture bound. Each per-hour row also always has
`sink_stage_differs_from_designated`, `crown_uncaptured_vented`,
`sink_peq_unavailable`, and `sink_wall_pO2_unavailable` (empty lists
when the hour has none). A sink-stage row names the species, the
designated stage key, and the chosen stage key (`pumped_exhaust` when
no stage can condense it). A vent row names the species, the booked
moles of that 1-hour tick (committed kilograms over molar mass, the
same quantity credited to the bleed), and the bleed account
`terminal.offgas`. A missing-P_eq row names the species and the stage
key that was published. An unavailable wall-pO2 row names the species,
the published stage key (`pumped_exhaust`), and the detail that sink 0
is the pumped-exhaust bound and overstates that species' evaporation.
When the stored partial could not be priced, that row also carries
`reason` `no_headspace_volume`. A row with no `reason` is a missing O2
key. A known wall pO2 of 0.0 is the existing `crown_wall_pO2_zero_limit`
rows, not this list. `wall_pO2_stock_unpriced` is emitted on the hour
only when that flag's reason is present, as
`{"reason": "no_headspace_volume"}`, beside `surface_backpressure_flags`.
It is absent when the flag is absent. None of these lists, and not
`wall_pO2_stock_unpriced`, is a degraded-path key. The version string
is unchanged.

Schema 1.9.0 adds the unconditional top-level
`vapour_rail_instrumentation` and `condensation_refusals_by_species` fields,
plus required per-hour `vapour_batch_summary` and
`vapour_batch_flux_overlay` fields. These surfaces expose typed vapour-channel
selection, refusals, the named effective-pressure value seam, and
legacy-shadow comparison. Eligible channels consume that seam whenever a
value is present, regardless of domain status. Only a genuinely missing seam
value uses the catalog fallback; the overlay reports that source per species
while retaining out-of-domain status for degraded-path accounting.

Schema 1.8.0 adds the unconditional top-level
`terminal_product_taxonomy` field. Successful and handled-failure runs with a
simulator emit the backend-owned classifier entity, including the independently
visible mol/kg physical rump composition. If classification cannot be produced,
the field is `null`; clients must not infer a product type or suitability.

Schema 1.7.0 adds the unconditional top-level `thermal_train_report` field and
the shuttle plus direct MRE voltage/current fields to each per-hour row. Schema
1.6.0 added the unconditional top-level `product_classification` field.
It preserves the raw five-bucket classifier output and its operator-facing
markdown projection from the same completed simulation state.

Schema 1.5.0 added the unconditional `run_metadata.campaigns_elapsed` field and
the `campaigns_to_resinter_by_segment` and
`aggregate_campaigns_to_resinter` fields in the SiO wall-fouling report.

Schema 1.4.0 makes the vapor-pressure source report's backend-facet keys
unconditional, admits the staged-C2A `c2a_staged_gas` per-hour key, and
keeps handled failure envelopes on the same fidelity/engine metadata surface as
successful runs.
The conditional `run_metadata.refusal_diagnostic` is an additive metadata field:
campaign-pressure refusals populate that generic field only, while Knudsen
refusals populate it and the transport-specific
`knudsen_regime_diagnostic` compatibility field.

`run_metadata.c0_exit.forecast_engine` is optional and records the closed
engine identity used for a computed C0 exit forecast (`internal-analytical`,
`alphamelts`, `thermoengine`, or `cached-real`). Older run records without this
nested field remain valid, and absence carries no meaning. This additive
run-metadata field does not change the exact top-level runner envelope or the
artifact envelope in schema 1.9.0, so at that version
`RUNNER_SCHEMA_VERSION` remained `1.9.0` and `ARTIFACT_SCHEMA_VERSION`
remained `0.2.0`.

Run the CLI as:

```bash
python -m simulator.runner \
    --feedstock=lunar_mare_low_ti \
    --campaign=C0 \
    --hours=24 \
    --output=runs/lunar_mare_24h.json \
    [--mass-kg=1000] \
    [--additive=C=30] \
    [--engines=config/engines.yaml] \
    [--engine=vapor_pressure:builtin-vapor-pressure] \
    [--backend=internal-analytical|alphamelts|thermoengine] \
    [--preset=data/presets/vacuum_pyrolysis/CASE.yaml] \
    [--leg=faithful] \
    [--compare] \
    [--observations=data/literature/OBSERVATIONS.yaml] \
    [--track=pyrolysis|mre_baseline] \
    [--recipe=RECIPE.yaml] \
    [--runtime-campaign-overrides=JSON] \
    [--allow-fallback-vapor] \
    [--allow-unmeasured-alpha-fallback] \
    [--force-builtin-vapor-pressure] \
    [--sio-start-temperature-c=1050] \
    [--sio-hold-temperature-c=1600] \
    [--sio-ramp-c-per-hr=15] \
    [--sio-liner-temperature-c=1100] \
    [--sio-po2-mbar=1] \
    [--include-wall-deposit-rate-diagnostics] \
    [--write-target-inventory] \
    [--started-at-utc=ISO8601] \
    [--kernel-commit-sha=SHA]
```

`--output` is the only strictly required flag; `--feedstock` is optional because
`--preset` can supply it. `--setpoints-overrides` is a deprecated alias for
`--runtime-campaign-overrides`. Recipe setpoints are merged before runtime
campaign overrides, so runtime overrides remain the final word for their fields.
`python -m simulator.runner --help` is the authoritative flag list.

For completed runs and handled runner failures, the runner writes a JSON
document to `--output` and exits `0` for `status: ok` or `partial`, or `1` for
`status: failed` or `refused`. This is not an every-invocation guarantee.
Argument-parser failures happen before the guarded run path: they use argparse's
stderr message, exit `2`, and do not write an output document. An unexpected
exception while building an otherwise non-failed output detail can also
propagate before the document is written.

The `--sio-*` flags are deterministic C2A/SiO pre-run controls. They
apply after session construction and before hour advancement, matching
the in-process trace harness used by the CLI-boundary parity test.

## Top-level structure

```jsonc
{
  "schema_version": "1.10.0",
  "run_metadata": {...},        // see "Run metadata"
  "final_state": {...},         // see "Final state"
  "final": {...},               // see "Final summary"
  "yield_disposition": {...} | null, // see "Yield disposition"
  "product_classification": {   // see "Product classification"
    "classification": {...},
    "markdown": "# Three-Product-Class Report\n..."
  },
  "terminal_product_taxonomy": {...} | null, // see "Terminal product taxonomy"
  "thermal_train_report": {...}, // canonical named thermal-train view data
  "stage_purity_report": {...}, // see "Stage purity report"
  "vapor_pressure_source_report": {...}, // see "Vapor pressure source report"
  "vapour_rail_instrumentation": {...}, // typed channel/selection diagnostics
  "condensation_refusals_by_species": {...}, // typed terminal refusal view
  "shuttle_refusal_history": [...], // see "Shuttle refusal history"
  "c7_product_report": {...}, // see "C7 product report and refusal diagnostic"
  "c7_refusal_diagnostic": {...}, // see "C7 product report and refusal diagnostic"
  "degraded_path_engagement": {...}, // see "Degraded-path engagement"
  "melt_redox_gate_floor_fallback_engagement": {...}, // see "Melt-redox gate floor fallback engagement"
  "pO2_enforcement_by_hour": [...], // see "Per-hour summary"
  "per_hour_summary": [...],    // see "Per-hour summary"
  "shadow_trace": [...],        // see "Shadow trace"
  "status": "ok" | "partial" | "failed" | "refused",
  "reason": "",                 // machine-readable refusal/failure reason, if any
  "error_message": ""           // populated when status != "ok"
}
```

All top-level keys are required.  Tests assert the **exact** set --
adding a new key requires bumping `RUNNER_SCHEMA_VERSION` and the
schema-shape assertion.

`--preset ... --compare` leaves this envelope unchanged. It writes a versioned
comparison artifact next to the run output (for `case.json`,
`case.comparison.json`) and a Markdown residual report (`case.comparison.md`).

## Literature comparison sibling artifact

The comparison is a diagnostic report about the run, not part of the run
envelope. Keeping it in a sibling artifact avoids coupling its schema to
concurrent `RUNNER_SCHEMA_VERSION` bumps. The Markdown residual report links to
the JSON sibling, whose `result_sha256` digest binds it to the evaluated run.

The sibling reuses
`simulator.diagnostic_helpers.reproduction_compare.ComparisonRecord`; vacuum
pyrolysis adds selectors, not comparison semantics.

```jsonc
{
  "schema_version": 1,
  "measurement_id": "paper_measurement_id",
  "sidecar_path": "data/literature/vacuum_pyrolysis_measurements.yaml",
  "markdown_path": "runs/case.comparison.md",
  "digests": {
    "recipe_sha256": "...",
    "source_sha256": "...",
    "result_sha256": "..."
  },
  "records": [
    {
      "case_id": "...",
      "source_id": "...",
      "observable_id": "...",
      "species": "O2",
      "temperature/time/window": {"start_h": 0.0, "end_h": 1.0},
      "expected_value": 0.0105,
      "expected_uncertainty": {"kind": "absolute", "value": 0.0},
      "actual_value": 0.102,
      "units": "mass_fraction",
      "residual": 0.0915,
      "status": "assumed-input",
      "evidence_scope": "...",
      "source_locator": {...},
      "recipe_digest": "...",
      "observation_digest": "...",
      "runtime_digest": "..."
    }
  ],
  "qualitative_observations": [...]
}
```

Statuses are `match`, `mismatch`, `unsupported-observable`,
`unsupported-speciation`, `assumed-input`, and `out-of-domain`. Expected
values live only in the independent sidecar. Qualitative or spatial
observations carry `observed` plus `represented`/`not-representable`; they
cannot carry numeric scores or residuals.

## Yield disposition

`yield_disposition` is the origin-first, mol-atom terminal partition
(`schema_version: "5.0"`). `fraction_table.rows` assigns every feedstock
element across the twelve declared `destination_bins`; `nodes` and `links`
carry the same partition for charting. `terminal_species_streams` preserves
the account, species, destination, material origin, and attribution method
behind those element totals. `reagent_cycle` reports reagent atoms separately
so they cannot inflate feedstock yield.

`melt_retained_subdispositions` partitions retained melt into exactly
`oxide_unextracted`, `refractory_rump`, `residual_reductant`, and
`stage0_slag`. Its `refractory_rump` membership is the same canonical oxide
set used by `terminal_product_taxonomy.physical_composition.class_kg`
`refractory_oxides`; SiO2 remains the separate `silicate_residual` taxonomy
class and therefore routes to `oxide_unextracted` here.

Every fraction row closes to one within `5.0e-14`, and
`closure.maximum_residual_fraction` has the same ceiling. New records use
`tracked` for origin attribution. The ledger stores origin shares for each
well-mixed pool and assigns withdrawals in proportion to those shares.
It does not trace individual atoms. Readers also accept `pool_ratio` in
older records. Terminal species streams may additionally use
`origin_unattributed` for a typed, bounded unresolved-origin amount. A producer
refusal emits `yield_disposition: null` without masking the primary run status.

## Product classification

`product_classification.classification` is the five-bucket result from
`simulator.three_product_report.classify_products()` with
`early_tap_mode=False`. The primary runner has no early-tap option, so
mid-run residual melt is not reported as an industrial mixed-glass product.

`product_classification.markdown` is the existing
`format_three_product_markdown()` projection. It names the four Mandate
classes for operators: metals plus source-side O₂ potential, pure silica
glass, industrial mixed glass, and refractory ceramic rump. Both projections
come from the same classification object.

Early failure envelopes that have no simulator expose the stable empty shape
`{"classification": {}, "markdown": ""}`. If a simulator exists, failure
reporting attempts the same projection but falls back to that empty shape so
classification cannot mask the primary runner error.

## Terminal product taxonomy

`terminal_product_taxonomy` is produced by the same backend boundary as the
live `terminal_ceramic` ledger view. It combines the fail-closed normative
classification with matched-node density, use class, evidence tier, sourced
qualitative strength, service-temperature evidence, and liner-suitability
verdicts. It also carries `physical_composition` with `species_mol`,
`species_kg`, `class_kg`, total `mass_kg`, normalized oxide wt%, and explicit
basis labels. Taxonomy claims are advisory; the physical rump composition
remains the independent floor.

Missing or ungrounded properties use typed `not_classified` records with null
values. The producer does not extract numeric strength from prose or infer
commercial/furnace suitability. A producer failure emits
`terminal_product_taxonomy: null` without masking the primary run status.

## Thermal-train report

`thermal_train_report` is the canonical `AccountingQueries.thermal_train_report()`
named-view data projected once from the run's recorded snapshots. The durable
artifact copies this block unchanged; it does not rebuild the view.

For a runner-strict result, a nonempty per-snapshot
`metal_projection_drift_kg` audit remaps an otherwise successful result to
`status: "failed"` with top-level `reason: "metal_projection_drift"`.

The C7 report and refusal fields were already conditionally emitted by
schema 1.3.2. Making them unconditional completes that existing contract;
it does not introduce a new schema version.

## Run metadata

`chemistry_kernel.liquid_fraction_provider` declares the liquidus/liquid-fraction
gate independently of the main melt backend. Accepted values are `magemin`
(default) and `analytical`, supplied in setpoints or `PyrolysisRun.chemistry_kernel`.
The choice is resolved before hour 1 and recorded below. Unavailable declared
MAGEMin produces a typed missing-input refusal at startup. Analytical gating
uses the existing Kress91 floor prediction and qualifies every gated hour.
Deterministic numerical MAGEMin failures produce the Kress91 calibration-floor
prediction with `provider_outcome: "numerical_failure"`,
`qualification: "numerical_failure_kress91_floor_prediction"`, and
`authority: "extrapolated"`. The notice preserves the nested provider and
projected-solve diagnostics, warnings, and certified temperature/composition
band; the failed solver's bounds do not determine the prediction. Numerical
failures are excluded from local, shared, and persistent memo admission.
Launch-time `OSError`, `subprocess.SubprocessError`, and `MemoryError` failures
remain typed environment refusals and never become numerical predictions;
ordinary programming exceptions propagate as errors. Stable MAGEMin domain
refusals retain the qualified Kress91 extrapolation without dispatching another
engine.

The optional `c0_exit` notice records C0 exit bounds and remaining volatile
inventory. Its `forecast_engine` member appears only when the detached forecast
has a recognized engine identity; consumers must tolerate older notices that
omit it.

```jsonc
"run_metadata": {
  "schema_version": "1.10.0",
  "feedstock_id":   "lunar_mare_low_ti",
  "campaign":       "C0",                    // starting campaign phase
  "hours_requested": 24,
  "hours_completed": 24,                     // <= hours_requested
  "campaigns_elapsed": 1.25,                 // completed campaigns + active campaign fraction by completed/max-hold hours
  "mass_kg":         1000.0,
  "additives_kg":    {"C": 30.0},            // additive species -> kg
  "track":           "pyrolysis",            // or "mre_baseline"
  "backend":         "internal-analytical",  // canonical melt backend name (`stub` remains an accepted input alias)
  "liquid_fraction_provider": "magemin",     // declared gate: "magemin", "alphamelts" or "analytical"
  "started_at_utc":  "2026-05-15T00:00:00Z", // ISO8601 UTC
  "engines_used": {
    "active": {                               // flat intent -> authoritative provider_id
      "vapor_pressure": "builtin-vapor-pressure",
      "stage0_pretreatment": "builtin-stage0-pretreatment",
      ...
    },
    "requested": {                            // operator overrides (forward-compatible)
      "vapor_pressure": "builtin-vapor-pressure"
    },
    "registry": {                             // ChemistryKernel.registry.capability_summary()
      "vapor_pressure": {
        "authoritative": "builtin-vapor-pressure",
        "fallback":      null,
        "shadows":       ["vaporock"]
      },
      ...
    }
  },
  "diagnostic_gate_authority_notice": {       // present when the gate authority cannot write ledger transitions
    "kind": "diagnostic_provider_gate_authority",
    "intent": "gate_liquid_fraction",
    "provider_id": "alphamelts-diagnostic",
    "authority_scope": "dispatch_only",
    "ledger_transition_authority": false,
    "message": "..."
  },
  "kernel_commit_sha": "882250f10c...",       // repo HEAD; "unknown" off-tree
  "refusal_diagnostic": {                     // present only for a typed refusal
    "status": "refused",
    "reason": "c2a_staged_pn2_outside_operating_band",
    "requested_pN2_mbar": 1.0,
    "allowed_pN2_mbar": [5.0, 15.0]
  },
  "knudsen_regime_diagnostic": {              // present after condensation routing
    "status": "ok" | "warning" | "refused",   // transitional/free-molecular warn; refused = invalid inputs
    "reason": "",
    "regime": "viscous" | "transitional" | "free_molecular",
    "segments": [...]
  },
  "pressure_coating_pareto_diagnostic": {     // additive pressure/Kn/coating surface
    "schema_version": "pressure-coating-pareto-v1",
    "authority_class": "upper-bound",        // HKL upper-bound (R_m=0 policy)
    "authority_reason": "missing-species-state-dependent-melt-transfer-inputs",
    "gate": {
      "no_warning_knudsen_threshold": 0.01,
      "hard_refusal_knudsen_threshold": 10.0,
      "controlling_characteristic_length_m": 0.12
    },
    "current": {
      "wall_deposit_flux_kg_hr_by_species": {...}
    },
    "by_species": {
      "Na": {
        "authority_class": "upper-bound",
        "authority_reason": "missing-species-state-dependent-melt-transfer-inputs",
        "sweep": [...]
      },
      "K":  {"authority_class": "upper-bound", "sweep": [...]},
      "SiO": {"authority_class": "upper-bound", "sweep": [...]},
      "Fe": {"authority_class": "upper-bound", "sweep": [...]}
    }
  }
}
```

* `started_at_utc` and `kernel_commit_sha` are overridable from the CLI
  (`--started-at-utc`, `--kernel-commit-sha`) and from
  `PyrolysisRun.run_metadata_overrides` so fixture-driven tests stay
  byte-stable across machines and clock drift.
* `engines_used.registry` is sourced from
  `ChemistryKernel.registry.capability_summary()` -- the same surface
  used to audit the current builtin-authoritative / VapoRock-shadow
  `VAPOR_PRESSURE` split. It is **filtered, not the full registry**: the
  runner drops `backend_equilibrium` unconditionally, `ca_aluminothermic_step`
  when the run produced no C7 product report, and `oxygen_bubbler` when the run
  did not request the O2 bubbler. `engines_used.active` is derived from the
  same filtered map, so an intent absent from either is not evidence that no
  provider is registered for it.
* `diagnostic_gate_authority_notice` is emitted when the authoritative
  `GATE_LIQUID_FRACTION` provider is dispatch-authoritative but lacks
  ledger-transition authority. It is diagnostic provenance only: it does not
  change the gate or any simulated number. The same notice is copied into
  `product_classification` for operator markdown rendering and forwarded
  into optimizer traces and product summaries.
* `stage0_carbon_allocation_notice` is emitted when competing stage-0 cation
  sulfates were ranked with a foulant dG outside its table, or when that
  ranking was refused because the table is not the cleanup reaction. A
  ranking carries the species order, each claim's basis and `out_of_domain`
  flag, and the carbon demand. A refusal carries the refused species, the
  table reaction, and why it is not a ranking input. In-domain rankings
  omit the key. The same notice is copied into `product_classification`
  when the ranking was extrapolated.
* Handled failure envelopes emit the same base fidelity fields as successful
  runs: `backend_status`, `backend_authoritative`, `backend_real_active`,
  `evidence_class`, `runtime_status`, `label_source`,
  `certification_allowed`, and `engines_used.active/requested/registry`.
* Any extra keys passed via `run_metadata_overrides` are forwarded verbatim
  except `campaigns_elapsed`: session history is authoritative. It counts each
  completed campaign as 1 and the active partial campaign as completed hours
  divided by that campaign's configured maximum hold. This matches cumulative
  wall-load scope; the override is only a fallback when history cannot derive a
  campaign-equivalent duration.
* `refusal_diagnostic` preserves the typed reason and structured evidence for
  any handled simulation refusal. Campaign-pressure refusals populate only
  this generic field. Knudsen refusals also populate
  `knudsen_regime_diagnostic` for transport-specific consumers.
* `knudsen_regime_diagnostic` reports the transport-regime check for
  the condensation train when a run reaches condensation routing.
* `pressure_coating_pareto_diagnostic` is diagnostic-only. It replays the
  latest evaporation series-resistance inputs across the overhead-pressure
  sweep, reports the actual Kn gate and characteristic length used by the
  model, and exposes current absolute wall-deposit flux by species. With
  melt resistance disabled the replayed source flux is an HKL **upper bound**;
  the artifact carries machine-readable `authority_class: "upper-bound"` and
  `authority_reason: "missing-species-state-dependent-melt-transfer-inputs"`
  at both the top level and per-species entries.

## Final state

```jsonc
"final_state": {
  "process.cleaned_melt": {
    "SiO2": 12.345,             // mol (not kg) -- atom ledger is mol-native
    "FeO":  6.789
  },
  "terminal.offgas": {
    "H2O": 2.0
  },
  "reservoir.reagent.C": {
    "C": 30.0
  },
  ...
}
```

* Sourced from `AtomLedger.mol_by_account()`.  The ledger is the
  canonical store; kg projections are derivable from the registry but
  not duplicated in `final_state` to keep the output compact.
* Zero entries (`abs(mol) == 0.0`) are dropped.  Consumers should
  treat missing keys as 0.0.
* Every account named by `FLOW_MASS_ACCOUNTS` plus every reservoir
  account ever credited during the run is present.

## Final summary

```jsonc
"final": {
  "wall_deposit_by_species_kg": {"SiO": 0.01},
  "deposit_by_surface_species_kg": {
    "stage_0_to_stage_1": {"SiO": 0.004}
  },
  "pump_outlet_by_species_kg": "not_applicable_until_p0"
}
```

* `wall_deposit_by_species_kg` is the aggregate kg projection used by
  existing SiO report surfaces. It includes every species with positive
  evaporated supply in the run, using the committed wall-account mass for that
  species (zero when the model booked no wall deposit); a positive amount is a
  deposited outcome. Per-hour `condensation_refusals_by_species` retains the
  condensation model's outcome labels and reasons, including pass-through and
  wall-pressure refusals.
* `deposit_by_surface_species_kg` is the final wall deposit projection
  by interstage segment/species, sourced from the same snapshot/trace
  wall-deposit data exported per hour.
* `pump_outlet_by_species_kg` is P0-gated. Runner schema `1.4.0`
  reports the explicit sentinel `not_applicable_until_p0`; P6b will
  replace it with pump/outlet totals after molecular transport lands.

With `--include-wall-deposit-rate-diagnostics`, `final` also carries
`wall_deposition_rate_committed` (mol/s and kg/h by segment/species, divided
by its explicit `dt_h`) and `wall_fouling_lifespan`. The lifespan block is
INFO-only, normalizes execution-local committed deltas by observed campaign
equivalents, keeps pre-existing wall inventory separate, exposes
`campaigns_to_resinter` and the fast/slow/non-authoritative verdict, and always has
`authoritative_for_selection: false` during shadow rollout. These opt-in
fields do not change schema version, objectives, cache identity, feasibility,
or default JSON bytes.

### SiO wall-fouling report

`build_sio_yield_report().fouling_rate` reports both the controlling segment
and the aggregate liner load:

```jsonc
{
  "campaigns_to_resinter": 5.0,
  "campaigns_to_resinter_by_segment": {
    "cold_duct": 50.0,
    "hot_duct": 5.0
  },
  "aggregate_campaigns_to_resinter": 4.545454545454546
}
```

* `campaigns_to_resinter` is the minimum segment value and controls the verdict.
* `campaigns_to_resinter_by_segment` exposes each positive segment load.
* `aggregate_campaigns_to_resinter` retains the whole-liner projection for
  consumers that explicitly need the aggregate rather than the controlling
  segment.

## Stage purity report

```jsonc
"stage_purity_report": {
  "stage_1_fe_condenser": {
    "stage_number": 1,
    "label": "Fe Condenser",
    "accepted_species": ["Fe"],
    "designated_species_kg": {"Fe": 12.345},
    "impurity_species_kg": {"SiO2": 0.123},
    "designated_kg": 12.345,
    "impurity_kg": 0.123,
    "total_kg": 12.468,
    "purity_fraction": 0.9901,
    "verdict": "PURE" | "MIXED" | "CONTAMINATED" | "INDETERMINATE",
    "reason": "no_captured_mass",
    "warning": ""
  }
}
```

* Sourced from `simulator.condensation.stage_purity_report()`.
* Accepted species come from `simulator/condensation_routing.py`.
* Verdict thresholds: `PURE` when purity is above 95%, `MIXED`
  from 80-95%, and `CONTAMINATED` below 80%.
* Empty captured mass (`total_kg` at or below the classification
  floor) is `INDETERMINATE` with `purity_fraction: null` and
  `reason: "no_captured_mass"`. A 0/0 ratio is not 1.0. `reason`
  is omitted on non-empty stages. Invalid inventory still refuses
  the report rather than minting a purity number.

## Vapor pressure source report

```jsonc
"vapor_pressure_source_report": {
  "species": {
    "Na": "builtin_authoritative",
    "Mg": "builtin_authoritative:standard_reaction_term"
  },
  "activity_sources": {
    "Mg": {
      "rung": "published_gamma",
      "source": "Sossi & Fegley 2018 Table 2 pp.409-410, DOI 10.2138/rmg.2018.84.11",
      "x": 0.25,
      "reason": "alphaMELTS supplied no oxide-component activity"
    }
  },
  "summary": {
    "builtin_authoritative": {"count": 1, "percentage": 50.0},
    "builtin_authoritative:standard_reaction_term": {
      "count": 1,
      "percentage": 50.0
    }
  },
  "total_species": 2,
  "vapor_pressure_backend_status": "fallback",
  "vapor_pressure_backend_status_summary": {
    "fallback": {"count": 2, "percentage": 100.0}
  },
  "vapor_pressure_backend_status_reason": "vaporock_to_antoine_fallback",
  "vapor_pressure_fallback_source": "antoine_fallback_from_vaporock",
  "authoritative_for_requested_vapor_pressure": false
}
```

* Sourced from `EquilibriumResult.vapor_pressures_source` after the
  post-equilibrium kernel refresh. Current mainline values are
  `builtin_authoritative` for the builtin Antoine/Ellingham provider,
  `thermoengine` when a backend pressure exactly confirms the builtin
  value, `builtin_fallback` only for an explicit fallback path, and
  `kernel_diagnostic` as a sentinel. Legacy backend labels such as
  `alphamelts_python_api`, `alphamelts_text`, and `vaporock` can appear
  only on older or fallback artifacts; the current VapoRock shadow payload
  is diagnostic-only.
* Percentages are species-count percentages for the latest vapor
  pressure surface used by the evaporation path.
* The original eight report-level keys are unconditional from schema 1.4.0;
  `activity_sources` is also unconditional from schema 1.10.0. Per-species
  entries remain scalar source tokens. An `activity_sources` entry is present
  only when the AlphaMELTS activity ladder supplied an activity for a backend
  pressure retained after kernel refresh. When no backend facet status exists,
  the status and reason/source strings are empty, the facet summary is `{}`,
  and `authoritative_for_requested_vapor_pressure` is `null`.
* When VapoRock shadow data exists, `simulator.runner` copies it from
  `_last_vapor_pressure_diagnostic["vaporock_full_speciation_Pa"]` into
  the runner diagnostics under the same key. It is not an authoritative
  source-report value.

## Shuttle refusal history

```jsonc
"shuttle_refusal_history": [
  {
    "reaction_family": "C3_K",                 // "C3_K" | "C3_NA"
    "reagent": "K",                            // "K" | "Na"
    "hour": 24,                                // batch hour (absolute)
    "campaign_hour": 4,                        // hours into current campaign
    "campaign": "C3_K",                        // CampaignPhase.name
    "temperature_C": 1275.0,                   // melt T at the refused step
    "target_stage": "feo_cleanup",             // Na-shuttle only
    "diagnostic": {                            // engine-emitted detail
      "reason_refused": "thermodynamic_margin_nonpositive",
      "thermo_deltaG_kJ_per_mol_O2": -52.2,
      "k_reduction_margin_kJ_per_mol_O2": -125.7,
      "accepted_targets": [],
      "refused_targets": ["FeO"]
    }
  }
]
```

* Empty list when no shuttle step was refused. Every entry is one C3
  K-shuttle (`C3_K`) or Na-shuttle (`C3_NA`) dispatch that the
  shuttle temperature-acceptance gate rejected (thermodynamic margin ≤ 0 at the
  current melt T per the JANAF-4th Ellingham crossovers).
* Sourced from `simulator/extraction.py::_shuttle_inject_K` /
  `_shuttle_inject_Na`; accumulated on
  `PyrolysisSimulator._shuttle_refusal_history` and surfaced verbatim
  here so an operator can see WHICH recipe step the engine refused and
  WHY (a refusal is distinguishable from a benign no-op).
* Status remains `ok` / `partial` when only individual shuttle steps
  are refused (the recipe can still complete; the C3 cleanup target is
  what suffers). `status='refused'` is reserved for whole-run refusals
  that cannot continue, e.g. a typed campaign-pressure refusal.

## C7 product report and refusal diagnostic

```jsonc
"c7_product_report": {
  "enabled": true,
  "products": {...},
  "diagnostic": {...}
},
"c7_refusal_diagnostic": {
  "reason_refused": "c7_vacuum_shifted_thermo_margin_unfavorable",
  "computed_thermo_margin_kj_per_mol_o2": -153.94,
  "thermo_margin_source": "builtin_janaf_ellingham_al_ca"
}
```

An early C7 **transport** refusal (route/pressure gate, before provider
dispatch) emits the transport-shaped record instead:

```jsonc
"c7_refusal_diagnostic": {
  "reason_refused": "no_active_route_or_pressure_outside_vacuum_envelope",
  "c7_transport_refusal": "no_active_route_or_pressure_outside_vacuum_envelope",
  "r_transport": 0.0,
  "transport_ca_mol": 0.0,
  "c7_overhead_pressure_pa": 0.0
}
```

`reason_refused` is common to both shapes. A transport refusal also
suppresses the Ca-capture commit for that step (fail-closed; no ledger
mutation on the refusal path).

Both fields are always present and object-shaped. `c7_product_report` is
`{}` until C7 produces its report. `c7_refusal_diagnostic` is `{}` unless
the C7 authority refuses a step. Early failure envelopes emit `{}` for
both fields, preserving the exact top-level key contract.

## Degraded-path engagement

```jsonc
"degraded_path_engagement": {
  "vapour_pressure_extrapolation": {...},
  "condensation_antoine_extrapolation": {
    "engaged": true,
    "total_count": 2,
    "by_hour": [
      {"campaign": "C2A", "hour": 6, "campaign_hour": 2, "count": 2}
    ]
  },
  "capture_budget_regularizer": {...},
  "transport_d_ab_proxy": {...},
  "unmeasured_alpha_evaporation_fallback": {...},
  "pipe_m_avg_fallback": {...},
  "crown_geometry_defaulted": {...},
  "sweep_throughput_defaulted": {...},
  "defaulted_duct_geometry": {...},
  "sink_pressure_extrapolation": {...},
  "crown_wall_pO2_zero_limit": {...},
  "wall_condensation_thermo_extrapolated": {...},
  "antoine_pole_clausius_extension": {...},
  "wall_saturation_pressure_out_of_validated_range": {...},
  "wall_pO2_unknown_pO2_free_route_used": {...},
  "crown_saturation_unavailable": {...}
}
```

The umbrella field and all sixteen path objects are always present in success and
failure envelopes. A path that did not engage serializes as
`{engaged: false, total_count: 0, by_hour: []}`. The field is additive in
schema 1.3.3; it does not change any degraded-path calculation or gate.
Schema 1.4.0 preserves this field shape and clarifies that Antoine
extrapolation engagement counts records, not unique species. The ten
surface-backpressure keys added under schema 1.10.0 count hours: one
engagement per hour whose diagnostic flag list contains that key.
`crown_wall_pO2_zero_limit` details (species, reaction id, oxygen
coefficient, `full_capture` or `no_capture`) are the per-hour list of the
same name, not extra fields on the engagement row. Regime labels on the
flag list (`molecular_flow`, `transitional_flow`,
`molecular_long_tube_extrapolation`, `closed_line`) are not path keys.
An unregistered catalog extrapolation status stays on its extrapolation
record and is not a path key.

`total_count` and each `by_hour[].count` count the path's native engagement
units: flux-driving vapour-pressure extrapolated species, condensation Antoine
extrapolation records, capture-regularizer route calls, transport-proxy species,
unmeasured-alpha species, or pipe-conductance calculations using the documented
M_avg fallback. Each surface-backpressure key above counts one per hour
the flag is present, not one per species. The rows also carry campaign,
global hour, and campaign hour so repeated engagements are attributable without
parsing warnings. These counts are diagnostics only; they never enter mass,
mole, energy, pressure, or partition arithmetic.

## Melt-redox gate floor fallback engagement

```jsonc
"melt_redox_gate_floor_fallback_engagement": {
  "engaged": true,
  "total_count": 2,
  "by_hour": [
    {"campaign": "C0", "hour": 0, "campaign_hour": 0, "count": 1},
    {"campaign": "C0", "hour": 1, "campaign_hour": 1, "count": 1}
  ]
}
```

* Always present. Healthy liquidus authority serializes
  `{engaged: false, total_count: 0, by_hour: []}` so a golden proves
  fallback absence instead of relying on an omitted field.
* Counts only the typed Kress91 1200 °C floor fallback used when no valid
  liquidus curve is available. A diagnostic provider name containing
  `fallback` is still a real curve and does not increment this field.
* `by_hour` is the bounded per-hour aggregate retained by the simulator;
  `total_count` remains monotonic even if the bounded history rolls over.

## Per-hour summary

```jsonc
"per_hour_summary": [
  {
    "hour":     1,                           // simulated hours since batch start
    "campaign": "C0",                        // CampaignPhase.name
    "T_C":      75.0,                        // melt temperature in Celsius
    "P_total_bar": 0.0,                      // overhead total pressure (bar)
    "pO2_bar":     0.0,                      // pO2 in bar
    "mass_balance_pct": 2.6e-13,             // |mass_in - mass_out| / mass_in * 100
    "energy_electrical_plus_evaporation_kWh": 1.2, // this-hour known electrical + evaporation energy
    "energy_electrical_kWh": 0.8,            // this-hour electrical energy
    "energy_evaporation_thermal_kWh": 0.4,   // this-hour known evaporation thermal energy
    "energy_scope": "electrical_plus_known_evaporation_enthalpy",
    "furnace_heat_status": "partial",        // furnace sensible/loss heat is not complete
    "energy_latent_kWh": 0.2,                // this-hour latent component
    "energy_dissociation_kWh": 0.2,          // this-hour dissociation component
    "energy_electrical_plus_evaporation_cumulative_kWh": 4.8,
    "energy_cumulative_breakdown_kWh": {},   // cumulative components by named mechanism
    "energy_evaporation_breakdown_kWh": {},  // this-hour evaporation components
    "vapour_batch_summary": {...} | null,    // exact-key typed vapour batch
    "vapour_batch_flux_overlay": {...},      // batch gates + typed value seam + shadow
    "shuttle_phase": "inject",
    "shuttle_injected_kg_hr": 0.5,
    "shuttle_reduced_kg_hr": 0.8,
    "shuttle_metal_produced_kg_hr": 0.6,
    "shuttle_K_inventory_kg": 12.0,
    "shuttle_Na_inventory_kg": 24.0,
    "shuttle_cycle": 1,
    "mre_voltage_V": 0.75,
    "mre_current_A": 1000.0,
    "O2_yield_kg_cumulative": 0.0,           // legacy key; source-side O2 potential, kg
    "O2_source_side_potential_kg_cumulative": 0.0, // explicit alias for the same value
    "O2_metric_label": "source-side O2 potential (emitted; not recovered)",
    "metal_yields_kg": {                     // compatibility: metal product projection at this hour
      "Fe": 5.0
    },
    "product_ledger_kg_at_hour": {            // explicit name for metal_yields_kg semantics
      "Fe": 5.0
    },
    "condensation_train_kg": {               // compatibility: live train inventory kg
      "H2O": 0.3
    },
    "condensation_train_kg_cumulative": {    // gross stage-condensation kg
      "H2O": 0.3
    },
    "condensation_withheld": {               // optional typed d-460 cap notice
      "Na2O_gas": {
        "kind": "booked_condensation_capped_to_live_stock",
        "species": "Na2O_gas",
        "withheld_mol": 0.01,
        "withheld_kg": 0.00062
      }
    },
    "recycled_to_reagent_kg_cumulative": {}, // gross condensate moved to reagent inventory by C3/C6 recovery
    "vapor_species_kg_hr": {"SiO": 0.01},    // vapor flux by species (kg/hr)
    "wall_deposit_delta_kg": {               // this hour's wall deposit kg
      "stage_0_to_stage_1": {"SiO": 0.001}
    },
    "wall_deposit_cumulative_kg": {          // cumulative wall deposit kg
      "stage_0_to_stage_1": {"SiO": 0.004}
    },
    "Kn": 0.00035,                           // Knudsen number, or null
    "regime": "viscous",                    // named Knudsen regime, or ""
    "transport_formula_id": "not_applicable_until_p0",
    "surface_backpressure_flags": [],       // always present; diagnostic flag strings
    "crown_wall_pO2_zero_limit": [],        // always present; zero face-pO2 rows
    "crown_saturation_unavailable": [],     // always present; refused species, outcome bounded_full_capture
    "sink_stage_differs_from_designated": [], // always present; species, designated stage, chosen stage
    "crown_uncaptured_vented": [],          // always present; species, mol, bleed account
    "sink_peq_unavailable": [],             // always present; species, published stage key
    "sink_wall_pO2_unavailable": [],        // always present; species, pumped_exhaust, overstates evaporation
    "redox_source_breakdown": {             // optional; present when melt redox source terms fired
      "terms_mol_o2_equiv_by_label": {
        "redox_source:c3_na_shuttle_reduction": -0.5
      },
      "applied_terms_mol_o2_equiv_by_label": {
        "redox_source:c3_na_shuttle_reduction": -0.5
      },
      "skipped_terms_mol_o2_equiv_by_label": {},
      "skipped_reasons_by_label": {},
      "redox_source_terms_applied": true,
      "redox_source_skip_reason": "",
      "net_mol_o2_equiv": -0.5,
      "delta_ln_fO2": -0.001,
      "delta_log10_fO2": -0.000434,
      "ferric_divergence": {
        "status": "warning",
        "implied_ferric_fraction": 0.2,
        "ledger_ferric_fraction": 0.1,
        "delta_abs": 0.1,
        "delta_signed": 0.1,
        "warning_threshold_abs": 0.05,
        "warning_threshold_ferric_fraction_abs": 0.05,
        "sampling_context": "current_ledger_vs_current_reservoir",
        "warning": true
      }
    },
    "oxygen_reservoir": {                   // present for a gate record or clamped O2 exchange
      "exchange_o2_mol": 0.000001,          // ledger-committed exchange amount, mol O2
      "exchange_unbacked_o2_mol": 0.001594225928215942, // requested remainder, mol O2
      "exchange_direction": "melt_to_headspace",
      "exchange_clamped": true,
      "liquid_fraction_gate": {
        "provider": "magemin",
        "redox": {...},                     // realized source, bounds, status and domain qualification
        "liquid_fraction": {...},           // realized fraction and its qualification
        "evaporation": {...}                // evaporation gate outcome, empty when disabled
      }
    }
  },
  ...
]
```

When `--include-wall-deposit-rate-diagnostics` is set, each row additionally
contains separate `wall_deposition_rate_committed` and
`wall_deposition_rate_shadow_candidate` blocks. The committed block is the
mol-native ledger delta divided by `HourSnapshot.duration_h`; the shadow block
repeats that explicit `dt_h`, decomposes
incident, stuck, re-evaporated, and net continuous flux and has
`inventory_effect: false`. Compact compatibility projections
`wall_deposit_rate_by_segment_species_kg_h` and
`wall_deposit_rate_by_species_kg_h` are emitted from the committed block.

* One entry per simulated hour up to `hours_requested`, or until the
  simulator marks the batch `is_complete()` (whichever comes first).
* The ten `energy_*`/`furnace_heat_status` fields are required. Per-hour
  fields describe the current step; `*_cumulative_*` fields are monotonic
  batch totals. `energy_scope` and `furnace_heat_status` state that the
  reported total covers electrical plus known evaporation enthalpy, not a
  complete furnace heat-loss model.
* Shuttle and direct MRE voltage/current fields are required verbatim
  projections of the same `HourSnapshot` fields used by the live tick surface;
  the runner does not round or reconstruct them.
* `mass_balance_pct` is the simulator's own
  `HourSnapshot.mass_balance_error_pct` -- expected to stay below
  `5e-12 %` per the invariant tracked in `tests/test_mass_balance.py`.
  The runner enforces this limit: an otherwise `ok` or `partial` execution
  above it is emitted as `status: failed` with reason
  `mass_balance_closure_breach`.
* `O2_yield_kg_cumulative` is retained for serialized compatibility but
  must be read as source-side emitted O2 potential, not recovered,
  captured, or analyzer-visible O2. `O2_source_side_potential_kg_cumulative`
  is the preferred alias with the same numeric value. Recovered-O2
  accounting is an upcoming feature; recovered-O2 claims do not belong in
  this runner output yet.
* `metal_yields_kg` is sourced from `PyrolysisSimulator.product_ledger`
  filtered to a curated list of metal species (see
  `simulator/runner/__init__.py::_METAL_PRODUCT_SPECIES`).  It is an at-hour
  projection and may fall when the C3 shuttle draws condensate into reagent
  inventory; it is not a cumulative series. `product_ledger_kg_at_hour` is an
  explicit name for the same values. Non-metal products appear in
  `final_state` and the condensation projections.
* `condensation_train_kg_cumulative` sums each retained
  `HourSnapshot.condensed_by_stage_species_delta`, so it represents gross
  stage-condensation additions and stays monotone when recovered condensate
  leaves the live train account. `recycled_to_reagent_kg_cumulative` sums the
  existing ledger transitions from `process.condensation_train` to
  `process.reagent_inventory`, so it counts all condensate moved into reagent
  inventory by the C3 alkali shuttle and C6 Mg recovery. For Na/K on the
  C2A_STAGED route, the tested closure is
  `condensation_train_kg_cumulative ≈ product_ledger_kg_at_hour +
  recycled_to_reagent_kg_cumulative - terminal.offgas`: `terminal.offgas` is
  the only non-train product-ledger account for those species on that route;
  other named product accounts are zero. This identity is scoped to the C3
  Na/K route; it does not claim closure for C6 Mg recovery or other
  routes/species. Consumers must name any additional non-train account before
  applying an identity elsewhere.
* Lab-schedule runs may include `pO2_enforcement` on each affected
  per-hour row: `{hour, schedule_id, schedule_time_h, setpoint_mbar,
  achieved_mbar, p_total_mbar, limited_by_total_pressure, status}`.
  The top-level `pO2_enforcement_by_hour` list repeats those rows for
  artifact consumers that do not scan every hour.
* These additional keys are conditionally emitted on a per-hour row. Each
  appears only when its backing source is populated. Most require a staged /
  diagnostic / real-backend run, but that is **not** a rule you can rely on:
  `fe_redox_split`, `stage_3_capture`, and `condensation_refusals_by_species`
  are all present on a plain `internal-analytical` C0 run. The
  `high_t_melt_activity` diagnostic can also appear on an internal-analytical
  run when a per-hour vapor-pressure dispatch crosses the VapoRock temperature
  cap. Consumers must test for presence, not infer it from the backend. Each is
  whitelisted in
  `tests/test_runner_smoke.py::PER_HOUR_OPTIONAL_KEYS`:
  * `p_carrier_bar` / `carrier_identity` -- emitted as a pair when the
    overhead composition carries a finite positive partial pressure for the
    run's declared carrier. `p_carrier_bar` is that partial pressure converted
    mbar -> bar; `carrier_identity` is the canonical `N2` / `Ar` / `CO2` token.
    `P_total_bar - pO2_bar` is **not** a substitute: total pressure may also
    include vapor species or a control floor, so a consumer that lacks these
    keys must report them as not emitted rather than derive them.
  * `metal_phase_stratification` -- emitted when
    `HourSnapshot.metal_phase_stratification` is populated by the
    `METAL_PHASE_STRATIFICATION` diagnostic provider
    (`engines/builtin/metal_phase_stratification.py`, schema
    `metal_phase_stratification_v1`).
  * `condensation_refusals_by_species` -- the per-hour projection of the
    same typed terminal refusal view carried at top level. Present on plain
    `internal-analytical` runs.
  * `condensation_withheld` -- present only when a booked condensation extent
    was capped to live vapor stock. Keys are vapor species; each value carries
    the d-460 notice kind and the withheld amount in mol and kg. Empty hours
    omit the key.
  * `wall_pO2_stock_unpriced` -- emitted beside `surface_backpressure_flags`
    only when the hour stored the control floor because the committed O2
    stock had no usable volume. The value is
    `{"reason": "no_headspace_volume"}`. Absent when the flag is absent,
    including a missing O2 key. Not a degraded-path key. The version
    string stays `1.10.0`.
  * `c2a_staged_gas` -- emitted for staged C2A gas rows when
    `HourSnapshot.c2a_staged_gas` is populated. The value is a JSON-safe copy
    of the staged gas composition map.
  * `evap_plane_selectivity` -- emitted by
    `_evap_plane_selectivity_observables` when
    `HourSnapshot.evap_plane_selectivity` carries a non-empty
    `target_species`; nested `{total_flux_kg_hr, per_species_fraction,
    target_species, target_flux_kg_hr, target_selectivity}`.  Source:
    `core.py::_evap_plane_selectivity_diagnostic` (SSO-1 per-stage
    evaporation-plane selectivity map; golden-neutral diagnostic).
  * `mre_uncertified_yield` -- emitted by
    `_mre_uncertified_yield_observables` when
    `HourSnapshot.mre_uncertified_yield` is non-empty; a JSON-safe copy of
    that uncertified-MRE yield bookkeeping summary.
  * `mre_decomposition_voltage_status_by_oxide` -- emitted when the MRE
    provider reports a per-oxide decomposition-voltage status map for the
    hour (`engines/builtin/electrolysis_step.py`): for each oxide, whether
    the voltage is on the liquid standard state or carries a notice
    (b-848). Absent on non-MRE hours.
  * `mre_ellingham_ladder_diagnostic` -- emitted by
     `_mre_ellingham_ladder_diagnostic_observables` when C5 ladder execution
     has a read-only, uncertified Ellingham/Nernst ladder cross-check payload.
     The helper emits only when `HourSnapshot.mre_ellingham_ladder_diagnostic`
     is non-empty; C5-disabled and non-MRE hours carry `{}` and therefore omit
     the per-hour key.  Successful payload shape:
     ```jsonc
     {
       "schema": "c5_ellingham_ladder_diagnostic_v1",
       "certification": "diagnostic_uncertified",
       "authority": "read_only_ellingham_graph",
       "activity_basis": "cleaned_melt_account",
       "temperature_C": 1600.0,
       "temperature_K": 1873.15,
       "pO2_bar": 1.0,
       "declared_rung_V": 0.75,
       "rung_species": ["FeO"],
       "derived_Ed_V": {"FeO": 0.8},
       "delta_vs_declared_rung_V": {"FeO": 0.05},
       "reordering": {
         "ordering_divergence_detected": false,
         "other_species_below_declared_rung": [],
         "derived_order_by_Ed": ["FeO", "SiO2"],
         "declared_order_by_static_voltage": ["FeO", "SiO2"]
       },
       "species": {
         "FeO": {
           "ellingham_species": "Fe",
           "static_declared_V": 0.75,
           "oxide_activity": 0.5,
           "inventory_present": true,
           "derived_Ed_V": 0.8,
           "delta_vs_declared_rung_V": 0.05,
            "delta_vs_static_declared_V": 0.05,
            "declared_after_held_rung": false,
            "voltage_authority": "ellingham_graph",
            "voltage_authoritative": true,
            "status": "ok"
          }
        },
        "non_authoritative_voltage_by_oxide": {}
      }
      ```
     `activity_basis: cleaned_melt_account` means oxide activities and
     `inventory_present` are read from `process.cleaned_melt` after the existing
     C5 active-residue move and before electrolysis dispatch.  If the
     cross-check itself raises, the simulator still preserves C5 dispatch
     voltage and `allowed_oxides` behavior and emits only the minimal diagnostic
     form:
     ```jsonc
     {
       "schema": "c5_ellingham_ladder_diagnostic_v1",
       "certification": "diagnostic_uncertified",
       "authority": "read_only_ellingham_graph",
       "activity_basis": "cleaned_melt_account",
       "status": "diagnostic_failed:<ExceptionType>",
       "declared_rung_V": 0.75,
       "rung_species": ["FeO"]
     }
     ```
  * `fe_redox_split` -- emitted by `_fe_redox_split_observables` when
     `HourSnapshot.fe_redox_split` is non-empty; per-field ferric / ferrous /
    native-Fe redox split (numeric fields finite-export-checked; flags
    serialized as bool / str / null).
  * `stage_3_capture` -- emitted with `fe_redox_split`; stage-3 Fe kg,
    total kg, and Fe wt% so pN2/native-Fe recipe reports expose condenser
    contamination instead of requiring raw ledger inspection.
  * `redox_source_breakdown` -- emitted by
    `_redox_source_breakdown_observables` when
    `HourSnapshot.redox_source_breakdown` is non-empty; per-label
    mol-O2-equivalent redox source terms, applied scalar fO2 delta, and the
    implied-vs-ledger ferric divergence. The divergence warning threshold
    mirrors the ledger relative tolerance; it is a loud diagnostic tripwire,
    not a fitted chemistry coefficient.
  * `oxygen_reservoir` -- emitted by
    `_oxygen_reservoir_exchange_observables` for gate diagnostics, a clamped
    exchange. `liquid_fraction_gate` records the declared provider and realized
    redox/fraction/evaporation outcomes. Analytical hours carry
    `qualification: analytical_kress91_floor_prediction`. A deterministic
    numerical MAGEMin failure carries `gate_provider_refusal` with
    `provider_outcome: numerical_failure`,
    `numerical_failure_kress91_floor_prediction`, extrapolated authority, the
    nested provider/projected-solve diagnostics, warnings, and the certified
    band. These numerical failures do not enter gate-curve memo admission. A
    stable MAGEMin domain extension carries the same refusal detail with
    `out_of_domain_kress91_floor_prediction`; both predictions survive cache
    replay. Launch-time `OSError`, `subprocess.SubprocessError`, and
    `MemoryError` failures remain typed refusals and do not produce an hourly
    floor prediction. Exchange fields retain the ledger-committed O2
    amount, unbacked remainder, direction and clamp status, including `false`
    when only the gate record caused the diagnostics object to be emitted;
    clamped-exchange fields come from `HourSnapshot.oxygen_reservoir`.
  * `high_t_melt_activity` -- emitted when the per-hour vapor-pressure
    dispatch populates the high-temperature activity authority diagnostic.
    This JSON-safe `high_t_melt_activity.v1` value is copied from
    `sim._last_high_t_melt_activity`; it describes that hour's provider,
    authority, and notices. It is separate from the run-level
    `high_t_melt_activity_fallback_notice` and
    `high_t_melt_activity_table_fallback_notice` summaries.
  * `mass_balance_error_category` -- added inline by `build_per_hour_summary`
    when `HourSnapshot.mass_balance_error_category` is a non-empty string; the
    categorical mass-balance-error label for that hour.
  * `reduced_real_cache_state` -- added downstream of `build_per_hour_summary`
    by `simulator/run_executor.py` (when the simulator's
    `_last_reduced_real_cache_state` is not `None`) and serialized into
    `per_hour_summary` via `simulator/runner/__init__.py`; the reduced-real backend
    cache-state label (string).
  * `law_disclosures` -- when a law is first registered during a step, that
    per-hour row carries the disclosure with its evaluation count for that
    step. Later rows do not repeat that law. `run_metadata.law_disclosures`
    retains the complete cumulative run registry. The hourly
    `simulation_tick` socket payload omits disclosure fields at the top level
    and inside `per_hour_summary_delta`; the `per_hour_summary` event keeps
    the row's first-raised disclosures.
* Wall-deposit fields are direct projections of
  `HourSnapshot.wall_deposit_by_segment_species_delta` and the running
  sum of those deltas. The report layer does not recompute deposits.
* `vapor_species_kg_hr` is copied from `HourSnapshot.evap_flux`.
* `Kn` and `regime` are copied from
  `HourSnapshot.knudsen_regime_summary` when overhead transport has run.
* `transport_formula_id` is P0-gated and remains the explicit sentinel
  `not_applicable_until_p0` until P6b.

## Shadow trace

```jsonc
"shadow_trace": [
  {                                          // operator-decision auto-apply
    "event": "operator_decision",
    "hour": 18,
    "decision_type": "PATH_AB",
    "choice": "A",
    "recommendation": "A",
    "options": ["A", "B"],
    "context": "default Path A for pyrolysis track"
  },
  {                                          // kernel parity warning
    "event": "parity_warning",
    "intent": "vapor_pressure",
    "authoritative_provider": "builtin-vapor-pressure",
    "shadow_provider": "vaporock",
    "delta": ...
  }
]
```

Two event types appear today:

* **`operator_decision`** -- emitted whenever the runner auto-applies a
  decision the simulator paused for.  `choice` equals `recommendation`
  when one is set; otherwise the first option in `options`.  This is
  the runner's contract for unattended runs: every routing decision the
  runner made on the operator's behalf shows up in the trace.
* **`parity_warning`** / **`parity_error`** -- forwarded verbatim from
  the kernel's `Planner.shadow_trace` so a downstream consumer can
  diff authoritative vs. shadow provider results without
  instrumenting the kernel directly.

The runner deliberately drops the kernel's bulk `shadow_dispatch`
records (one per shadow call) -- they are useful for kernel-internal
diagnostics but noise for the operator-facing JSON.

## Determinism

* Run the same scenario twice in the same process: byte-identical JSON
  output.  Enforced by `test_runner_is_deterministic`.
* Cross-machine fixture stability requires pinning `started_at_utc` and
  `kernel_commit_sha`; without those the run still produces valid JSON
  but a different bytes-on-disk result.
* No RNG seeds are pinned today because the simulator does not call
  `random` / `numpy.random` directly in its mainline step path.  If
  stochastic providers are added, this section will
  list the seeded surfaces.

## Web stream parity

`web/events.py` emits `StepResult.per_hour_summary` on every
`simulation_tick`.  That field is built by
`simulator/session.py::SimSession._build_per_hour_summary`, which calls
`simulator.runner.build_per_hour_summary` -- the same function the CLI uses
-- so the SocketIO stream emits the *same* per-hour shape the CLI commits to
fixtures.  Web ticks additionally carry the existing `simulation_tick` keys
(turbine telemetry, decision payload, etc.) -- the runner contract is a
strict subset.
