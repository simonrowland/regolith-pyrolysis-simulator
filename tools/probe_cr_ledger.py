"""Probe the headless full-run chromium ledger without invoking pytest.

This uses the same deterministic web-run setup and driving helpers as
``tests/test_web_functional_qa.py``. Run it from the repository root on a
Studio; it prints every Cr-bearing account, aggregate Cr-equivalent closure,
and carrier-solver work per simulated hour.
The JSON also includes web/runner hourly Cr traces and web-phase cProfile
reports; absent sparse species values remain null in the trace.
"""

from __future__ import annotations

import cProfile
import io
import json
import math
import pstats
import subprocess
import sys
import tempfile
import time
import types
from collections.abc import Mapping
from collections import defaultdict
from dataclasses import replace
from pathlib import Path


ROOT = Path.cwd()
sys.path.insert(0, str(ROOT))

# The repository's tests directory is a namespace package. Seed its local
# search path so an unrelated installed ``tests`` package cannot shadow it.
tests_package = types.ModuleType("tests")
tests_package.__path__ = [str(ROOT / "tests")]
sys.modules["tests"] = tests_package

from simulator import core as core_module  # noqa: E402
from simulator import overhead as overhead_module  # noqa: E402
from simulator.accounting.formulas import resolve_species_formula  # noqa: E402
from simulator.run_executor import RunExecutor  # noqa: E402
from tests import test_web_functional_qa as web_qa  # noqa: E402

_CR_VAPOUR_SPECIES = ("Cr", "CrO", "CrO2", "CrO3")


class _PatchSet:
    def __init__(self) -> None:
        self._originals: list[tuple[object, str, object]] = []

    def setattr(self, target: object, name: str, value: object) -> None:
        self._originals.append((target, name, getattr(target, name)))
        setattr(target, name, value)

    def undo(self) -> None:
        for target, name, original in reversed(self._originals):
            setattr(target, name, original)


def _work_summary(stats: dict[str, object], hours: int) -> dict[str, object]:
    carrier_calls = int(stats["carrier_solve_calls"])
    carrier_cpu = float(stats["carrier_cpu_seconds"])
    by_level = stats["bisections"]
    assert isinstance(by_level, dict)
    return {
        "carrier_solve_calls": carrier_calls,
        "carrier_species_records": int(stats["carrier_species_records"]),
        "carrier_cpu_seconds": carrier_cpu,
        "hours": hours,
        "carrier_solves_per_hour": carrier_calls / hours if hours else None,
        "carrier_cpu_seconds_per_hour": carrier_cpu / hours if hours else None,
        "bisections": by_level,
    }


def _hour_key(campaign: object, hour: object) -> tuple[str, int] | None:
    try:
        hour_number = int(hour)
    except (TypeError, ValueError):
        return None
    campaign_name = getattr(campaign, "name", campaign)
    if not isinstance(campaign_name, str) or not campaign_name:
        return None
    return campaign_name, hour_number


def _finite_number_or_none(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _melt_cr2o3_kg(snapshot: object | None) -> float | None:
    if snapshot is None:
        return None
    composition = getattr(snapshot, "composition_wt_pct", None)
    mass_kg = _finite_number_or_none(
        getattr(snapshot, "melt_mass_kg", None)
    )
    if not isinstance(composition, Mapping) or "Cr2O3" not in composition:
        return None
    cr2o3_wt_pct = _finite_number_or_none(composition["Cr2O3"])
    if cr2o3_wt_pct is None or mass_kg is None:
        return None
    # Derivation: snapshot composition is wt percent, so species kg is total
    # melt kg multiplied by the reported percentage and divided by 100.
    return mass_kg * cr2o3_wt_pct / 100.0


def _carrier_closure_record(simulator: object) -> dict[str, object] | None:
    raw_diagnostic = getattr(
        simulator, "_surface_backpressure_diagnostic", None
    )
    diagnostic = (
        raw_diagnostic if isinstance(raw_diagnostic, Mapping) else {}
    )
    records = getattr(simulator, "_surface_equilibrium_species_records", None)
    records_by_species = {
        str(record.get("species")): record
        for record in records or ()
        if isinstance(record, Mapping) and record.get("species") is not None
    }
    closed_terms = diagnostic.get("closed_form_terms")
    terms_by_species = (
        closed_terms if isinstance(closed_terms, Mapping) else {}
    )
    species_closure: dict[str, dict[str, float | None]] = {}
    actual_flows: list[float] = []
    oxygen_flows: list[float] = []
    all_flows_known = True
    for species, record in records_by_species.items():
        raw_term = terms_by_species.get(species)
        term = raw_term if isinstance(raw_term, Mapping) else {}
        q_before = _finite_number_or_none(term.get("q_mol_s"))
        q_after = _finite_number_or_none(
            term.get("q_after_inventory_mol_s", term.get("q_mol_s"))
        )
        nu_o2 = _finite_number_or_none(record.get("nu_o2"))
        if q_after is None or nu_o2 is None:
            all_flows_known = False
        else:
            actual_flows.append(q_after)
            oxygen_flows.append(nu_o2 * q_after)
        species_closure[species] = {
            "P_eq_Pa": _finite_number_or_none(term.get("P_eq_Pa")),
            "K_mol_s_Pa": _finite_number_or_none(
                term.get("K_mol_s_Pa")
            ),
            "pO2_surface_used_Pa": _finite_number_or_none(
                term.get("oxygen_partial_Pa")
            ),
            "pO2_batch_reference_Pa": _finite_number_or_none(
                record.get("p_o2_ref_Pa")
            ),
            "pO2_exponent": _finite_number_or_none(
                record.get("p_o2_exponent")
            ),
            "nu_O2_mol_per_mol_vapor": nu_o2,
            "q_before_inventory_mol_s": q_before,
            "q_after_inventory_mol_s": q_after,
        }

    carrier_flow = _finite_number_or_none(
        diagnostic.get("carrier_molar_flow_mol_s")
    )
    carrier_denominator = None
    if carrier_flow is not None and all_flows_known:
        # Derivation: the well-mixed outflow denominator is the carrier
        # throughput plus each vapor flow and the net O2 coproduct flow.
        # Keep a negative net O2 source from making total throughput smaller.
        carrier_denominator = (
            carrier_flow
            + sum(actual_flows)
            + max(0.0, sum(oxygen_flows))
        )

    melt = getattr(simulator, "melt", None)
    reservoir = getattr(melt, "oxygen_reservoir", None)
    if not isinstance(raw_diagnostic, Mapping) and reservoir is None:
        return None
    reservoir_fields = (
        "melt_intrinsic_fO2_log",
        "reference_T_K",
        "melt_redox_capacity_mol_per_ln_fO2",
        "headspace_ledger_pO2_bar",
        "headspace_transport_pO2_bar",
        "exchange_o2_mol",
        "exchange_unbacked_o2_mol",
        "exchange_clamped",
        "exchange_direction",
        "redox_source_terms_mol_o2_equiv",
        "redox_source_net_mol_o2_equiv",
        "redox_source_delta_log10_fO2",
        "redox_source_applied_terms_mol_o2_equiv",
        "redox_source_skipped_terms_mol_o2_equiv",
        "redox_source_skipped_reasons_by_label",
    )
    oxygen_reservoir: dict[str, object] = {}
    for field in reservoir_fields:
        value = getattr(reservoir, field, None)
        if field in {
            "redox_source_terms_mol_o2_equiv",
            "redox_source_applied_terms_mol_o2_equiv",
            "redox_source_skipped_terms_mol_o2_equiv",
            "redox_source_skipped_reasons_by_label",
        }:
            oxygen_reservoir[field] = dict(value) if isinstance(value, Mapping) else None
        elif field in {"exchange_direction", "exchange_clamped"}:
            oxygen_reservoir[field] = value
        else:
            oxygen_reservoir[field] = _finite_number_or_none(value)
    batch_diagnostic = getattr(
        simulator, "_last_evaporation_flux_diagnostic", None
    )
    batch_diagnostic = (
        batch_diagnostic if isinstance(batch_diagnostic, Mapping) else {}
    )
    return {
        "carrier_molar_flow_mol_s": carrier_flow,
        "carrier_denominator_mol_s": carrier_denominator,
        "pO2_surface_solved_Pa": _finite_number_or_none(
            diagnostic.get("oxygen_partial_Pa")
        ),
        "melt_intrinsic_fO2_log": _finite_number_or_none(
            getattr(reservoir, "melt_intrinsic_fO2_log", None)
        ),
        "batch_source_reaction_fO2_log10": _finite_number_or_none(
            batch_diagnostic.get("source_reaction_fO2_log10")
        ),
        "batch_source_reaction_fO2_bar": _finite_number_or_none(
            batch_diagnostic.get("source_reaction_fO2_bar")
        ),
        "oxygen_reservoir": oxygen_reservoir,
        "chromium_species": {
            species: species_closure.get(species, {
                "P_eq_Pa": None,
                "K_mol_s_Pa": None,
                "pO2_surface_used_Pa": None,
                "pO2_batch_reference_Pa": None,
                "pO2_exponent": None,
                "nu_O2_mol_per_mol_vapor": None,
                "q_before_inventory_mol_s": None,
                "q_after_inventory_mol_s": None,
            })
            for species in _CR_VAPOUR_SPECIES
        },
    }


def _hourly_trace(
    rows: object,
    snapshots: object,
    carrier_flow_by_hour: Mapping[tuple[str, int], float | None],
    carrier_closure_by_hour: Mapping[
        tuple[str, int], dict[str, object]
    ],
) -> list[dict[str, object]]:
    snapshot_by_hour: dict[tuple[str, int], object] = {}
    if isinstance(snapshots, (list, tuple)):
        for snapshot in snapshots:
            key = _hour_key(
                getattr(snapshot, "campaign", None),
                getattr(snapshot, "hour", None),
            )
            if key is not None:
                snapshot_by_hour[key] = snapshot

    trace: list[dict[str, object]] = []
    if not isinstance(rows, (list, tuple)):
        return trace
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        key = _hour_key(row.get("campaign"), row.get("hour"))
        snapshot = snapshot_by_hour.get(key) if key is not None else None
        vapour = row.get("vapor_species_kg_hr")
        vapour_by_species = {
            species: (
                _finite_number_or_none(vapour.get(species))
                if isinstance(vapour, Mapping) and species in vapour
                else None
            )
            for species in _CR_VAPOUR_SPECIES
        }

        wall_delta = row.get("wall_deposit_delta_kg")
        duration_h = _finite_number_or_none(
            getattr(snapshot, "duration_h", None)
        )
        wall_flux_by_species: dict[str, float | None] = {}
        for species in _CR_VAPOUR_SPECIES:
            segment_values = (
                [
                    _finite_number_or_none(species_kg[species])
                    for species_kg in wall_delta.values()
                    if isinstance(species_kg, Mapping)
                    and species in species_kg
                ]
                if isinstance(wall_delta, Mapping)
                else []
            )
            if (
                not segment_values
                or any(value is None for value in segment_values)
                or duration_h is None
                or duration_h <= 0.0
            ):
                wall_flux_by_species[species] = None
            else:
                # Derivation: sum the segment deposits for this hour and
                # divide by the snapshot interval to report kg per hour.
                wall_flux_by_species[species] = (
                    sum(float(value) for value in segment_values) / duration_h
                )

        trace_row: dict[str, object] = {
            "hour": row.get("hour"),
            "campaign": row.get("campaign"),
            "T_C": row.get("T_C"),
            "P_headspace_bar": row.get("P_total_bar"),
            "S_carrier_mol_s": (
                carrier_flow_by_hour.get(key) if key is not None else None
            ),
            "melt_Cr2O3_kg": _melt_cr2o3_kg(snapshot),
            "Cr_bearing_evaporation_flux_kg_hr": vapour_by_species,
            "Cr_bearing_wall_deposit_flux_kg_hr": wall_flux_by_species,
        }
        if key is not None and key[0] == "C2A":
            trace_row["carrier_closure"] = carrier_closure_by_hour.get(key)
        trace.append(trace_row)
    return trace


def _profile_report(profile: cProfile.Profile, sort_key: str) -> str:
    stream = io.StringIO()
    pstats.Stats(profile, stream=stream).strip_dirs().sort_stats(
        sort_key
    ).print_stats(40)
    return stream.getvalue()


def main() -> None:
    phases: dict[str, dict[str, object]] = {}
    active_phase = ["web"]
    carrier_flow_by_phase: dict[
        str, dict[tuple[str, int], float | None]
    ] = defaultdict(dict)
    carrier_closure_by_phase: dict[
        str, dict[tuple[str, int], dict[str, object]]
    ] = defaultdict(dict)

    def phase_stats() -> dict[str, object]:
        return phases.setdefault(
            active_phase[0],
            {
                "carrier_solve_calls": 0,
                "carrier_species_records": 0,
                "carrier_cpu_seconds": 0.0,
                "bisections": defaultdict(
                    lambda: {"calls": 0, "iterations": 0}
                ),
            },
        )

    phase_stats()
    patches = _PatchSet()
    overhead_model = getattr(overhead_module, "OverheadGasModel", None)
    original_carrier_solve = getattr(
        overhead_model, "_solve_carrier_nested_surface_balance", None
    )
    if callable(original_carrier_solve):
        def tracked_carrier_solve(self, *args, **kwargs):
            stats = phase_stats()
            stats["carrier_solve_calls"] += 1
            stats["carrier_species_records"] += len(kwargs.get("records", ()))
            started = time.process_time()
            try:
                return original_carrier_solve(self, *args, **kwargs)
            finally:
                stats["carrier_cpu_seconds"] += time.process_time() - started

        patches.setattr(
            overhead_model,
            "_solve_carrier_nested_surface_balance",
            tracked_carrier_solve,
        )

    original_bisect = getattr(
        overhead_model, "_bisect_monotone_surface", None
    )
    if callable(original_bisect):
        def tracked_bisect(self, *args, **kwargs):
            level = str(kwargs["level"])
            by_level = phase_stats()["bisections"]
            item = by_level.setdefault(level, {"calls": 0, "iterations": 0})
            item["calls"] += 1
            result = original_bisect(self, *args, **kwargs)
            item["iterations"] += int(result.get("iterations", 0))
            return result

        patches.setattr(
            overhead_model,
            "_bisect_monotone_surface",
            tracked_bisect,
        )

    simulator_class = getattr(core_module, "PyrolysisSimulator", None)
    original_flag_recorder = getattr(
        simulator_class, "_record_surface_backpressure_flag_engagement", None
    )
    if callable(original_flag_recorder):
        def tracked_flag_recorder(self, *args, **kwargs):
            diagnostic = getattr(self, "_surface_backpressure_diagnostic", None)
            melt = getattr(self, "melt", None)
            # This recorder runs immediately before the core increments hour;
            # the resulting HourSnapshot and summary use the next hour value.
            key = _hour_key(
                getattr(melt, "campaign", None),
                int(getattr(melt, "hour", -1)) + 1,
            )
            if key is not None:
                if isinstance(diagnostic, Mapping):
                    carrier_flow_by_phase[active_phase[0]][key] = (
                        _finite_number_or_none(
                            diagnostic.get("carrier_molar_flow_mol_s")
                        )
                    )
                closure = _carrier_closure_record(self)
                if closure is not None:
                    carrier_closure_by_phase[active_phase[0]][key] = closure
            return original_flag_recorder(self, *args, **kwargs)

        patches.setattr(
            simulator_class,
            "_record_surface_backpressure_flag_engagement",
            tracked_flag_recorder,
        )
    else:
        # Green has no surface-flag recorder. Sample the common hourly step
        # after it commits, so its exposed redox/exchange reservoir state is
        # still reported even without carrier diagnostics.
        original_step = getattr(simulator_class, "step", None)
        if callable(original_step):
            def tracked_step(self, *args, **kwargs):
                melt_before = getattr(self, "melt", None)
                before_key = _hour_key(
                    getattr(melt_before, "campaign", None),
                    getattr(melt_before, "hour", None),
                )
                result = original_step(self, *args, **kwargs)
                melt_after = getattr(self, "melt", None)
                after_key = _hour_key(
                    getattr(melt_after, "campaign", None),
                    getattr(melt_after, "hour", None),
                )
                if after_key is not None and after_key != before_key:
                    diagnostic = getattr(
                        self, "_surface_backpressure_diagnostic", None
                    )
                    if isinstance(diagnostic, Mapping):
                        carrier_flow_by_phase[active_phase[0]][after_key] = (
                            _finite_number_or_none(
                                diagnostic.get("carrier_molar_flow_mol_s")
                            )
                        )
                    closure = _carrier_closure_record(self)
                    if closure is not None:
                        carrier_closure_by_phase[active_phase[0]][after_key] = (
                            closure
                        )
                return result

            patches.setattr(simulator_class, "step", tracked_step)

    driver = None
    with tempfile.TemporaryDirectory(prefix="cr-ledger-probe-") as scratch:
        try:
            web_started = time.process_time()
            web_profile = cProfile.Profile()
            web_profile.enable()
            web_qa._patch_deterministic_web_run(patches)
            driver = web_qa._create_web_driver(
                patches,
                Path(scratch) / "headless-full-run",
            )
            _sid, state, events, decisions, completion = web_qa._drive(
                driver,
                perturb_every_gate=True,
                reject_first=True,
            )
            web_profile.disable()
            web_cpu = time.process_time() - web_started
            web_hours = sum(
                event.get("name") == "per_hour_summary" for event in events
            )
            web_work = _work_summary(phase_stats(), int(web_hours))

            sim = state["session"].simulator
            web_hourly_trace = _hourly_trace(
                state["session"].per_hour_summaries(),
                getattr(getattr(sim, "record", None), "snapshots", ()),
                carrier_flow_by_phase["web"],
                carrier_closure_by_phase["web"],
            )
            runner_started = time.process_time()
            active_phase[0] = "runner"
            runner_execution = RunExecutor().execute(
                replace(
                    state["session"]._config,
                    hours=int(sim.melt.hour),
                    result_document_factory=None,
                )
            )
            runner_cpu = time.process_time() - runner_started
            if runner_execution.status != "ok":
                raise RuntimeError(
                    f"runner replay failed: {runner_execution.status}"
                )
            runner_sim = runner_execution.simulator
            runner_hours = int(runner_sim.melt.hour)
            runner_work = _work_summary(phase_stats(), runner_hours)
            runner_hourly_trace = _hourly_trace(
                runner_execution.per_hour,
                runner_execution.snapshots,
                carrier_flow_by_phase["runner"],
                carrier_closure_by_phase["runner"],
            )

            cr_formula = resolve_species_formula("Cr", sim.species_formula_registry)
            cr_molar_mass = cr_formula.molar_mass_kg_per_mol()
            fraction_by_species: dict[str, float] = {}
            rows = []
            total_cr_eq_kg = 0.0
            # Premise: formula.atom_moles(1) gives Cr atoms per formula unit;
            # multiplying by Cr molar mass and dividing by species molar mass
            # converts each ledger species kg to Cr-equivalent kg.
            for account, species_kg in sorted(
                sim.atom_ledger.account_species_kg().items()
            ):
                cr_species_kg: dict[str, float] = {}
                account_cr_eq_kg = 0.0
                for species, raw_kg in sorted(species_kg.items()):
                    formula = resolve_species_formula(
                        species, sim.species_formula_registry
                    )
                    cr_atoms = formula.atom_moles(1.0).get("Cr", 0.0)
                    if cr_atoms <= 0.0:
                        continue
                    fraction = fraction_by_species.setdefault(
                        species,
                        cr_atoms
                        * cr_molar_mass
                        / formula.molar_mass_kg_per_mol(),
                    )
                    kg = float(raw_kg)
                    cr_species_kg[species] = kg
                    account_cr_eq_kg += kg * fraction
                if cr_species_kg:
                    total_cr_eq_kg += account_cr_eq_kg
                    rows.append({
                        "account": account,
                        "species_kg": cr_species_kg,
                        "cr_equivalent_kg": account_cr_eq_kg,
                    })

            drift = sim.atom_ledger.element_atom_drift_report()
            result = {
                "revision": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
                ).strip(),
                "web_hours": int(web_hours),
                "decisions": decisions,
                "cr_accounts": rows,
                "total_account_cr_equivalent_kg": total_cr_eq_kg,
                "cr_element_drift_mol_atoms": drift[
                    "whole_run_boundary_residual_mol_atoms"
                ].get("Cr"),
                "product_story_cr_ingot_kg": completion[
                    "product_story"
                ]["metal_ingots"]["species_kg"].get("Cr", 0.0),
                "completion_products_cr_kg": completion["products"].get(
                    "Cr", 0.0
                ),
                "web_cpu_seconds": web_cpu,
                "web_cpu_includes_cprofile": True,
                "runner_cpu_seconds": runner_cpu,
                "combined_cpu_seconds": web_cpu + runner_cpu,
                "carrier_work": {
                    "web": web_work,
                    "runner": runner_work,
                },
                "hourly_trace": {
                    "web": web_hourly_trace,
                    "runner": runner_hourly_trace,
                },
                "web_profile_text": {
                    "top_40_cumulative": _profile_report(
                        web_profile, "cumulative"
                    ),
                    "top_40_tottime": _profile_report(
                        web_profile, "tottime"
                    ),
                },
            }
            print(json.dumps(result, sort_keys=True, indent=2))
        finally:
            if driver is not None:
                web_qa._close_web_driver(driver)
            patches.undo()


if __name__ == "__main__":
    main()
