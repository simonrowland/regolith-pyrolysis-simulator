"""Trace full-lunar O2 draws and chromium destinations on a Studio run.

Run from the repository root with:
    python3 probe_runs/b1342_fold12_full_lunar_o2_trace.py

Hourly JSON records include the campaign hour active when each draw or route
ran. The final record compares route Cr totals with the held pin and shows
where elemental Cr remains in the ledger.
"""

from __future__ import annotations

import json
import signal
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
FULL_RUN_TIMEOUT_SECONDS = 5400


def _emit(record: dict[str, Any]) -> None:
    print(json.dumps(record, sort_keys=True, default=str), flush=True)


def main() -> None:
    import simulator.condensation as condensation_module
    from simulator.condensation import CondensationModel, CondensationRouteResult
    from simulator.condensation_routing import stage_key_for_stage
    from simulator.core import PyrolysisSimulator
    from simulator.accounting.formulas import resolve_species_formula
    from tests.chemistry.conftest import full_builtin_provider_run

    active_hour: dict[str, Any] = {}
    route_totals: dict[str, float] = {
        "inlet": 0.0,
        "terminal": 0.0,
        "wall": 0.0,
        **{str(stage): 0.0 for stage in range(8)},
    }
    oxide_vapor_kg_by_species = {"CrO2": 0.0, "CrO3": 0.0}
    active_events: list[dict[str, Any]] = []

    original_draw = condensation_module.draw_overhead_oxygen

    def traced_draw(reserved_mol_by_key, live_available_mol, *args, **kwargs):
        result = original_draw(
            reserved_mol_by_key,
            live_available_mol,
            *args,
            **kwargs,
        )
        if active_hour:
            import inspect

            caller = inspect.currentframe().f_back
            caller_name = (
                f"{caller.f_globals.get('__name__', '')}."
                f"{caller.f_code.co_qualname}"
            )
            active_events.append({
                "record_type": "o2_draw_call",
                "caller": caller_name,
                "available_mol": float(live_available_mol),
                "demand_mol_by_key": {
                    str(key): float(value)
                    for key, value in reserved_mol_by_key.items()
                },
                "f": float(result.factor),
                "status": str(result.status),
                "committed_mol_by_key": {
                    str(key): float(value)
                    for key, value in result.committed_mol_by_key.items()
                },
                "reason": result.reason,
            })
        return result

    condensation_module.draw_overhead_oxygen = traced_draw

    original_reserve = CondensationRouteResult._reserve_overhead_oxygen

    def traced_reserve(self, available_mol, *args, **kwargs):
        result = original_reserve(self, available_mol, *args, **kwargs)
        if active_hour:
            active_events.append({
                "record_type": "route_o2_reservation",
                "available_mol": float(result.get("available_mol", available_mol)),
                "f": result.get("f"),
                "status": result.get("status"),
                "demanded_mol": result.get("demanded_mol"),
                "consumers": [dict(row) for row in result.get("consumers", ())],
            })
        return result

    CondensationRouteResult._reserve_overhead_oxygen = traced_reserve

    original_route = CondensationModel.route

    def traced_route(self, flux, melt):
        result = original_route(self, flux, melt)
        if active_hour:
            inlet = float(flux.species_kg_hr.get("Cr", 0.0) or 0.0)
            terminal = float(result.remaining_by_species.get("Cr", 0.0) or 0.0)
            wall = float(result.wall_deposit_by_species.get("Cr", 0.0) or 0.0)
            route_totals["inlet"] += inlet
            route_totals["terminal"] += terminal
            route_totals["wall"] += wall
            stage_rows: dict[str, float] = {}
            for stage_key, captures in result.condensed_by_stage_species.items():
                stage_number = next(
                    stage.stage_number
                    for stage in self.train.stages
                    if stage_key_for_stage(
                        stage,
                        falsey_sub_order_is_zero=True,
                        include_collector_fallback=True,
                    ) == stage_key
                )
                amount = float(captures.get("Cr", 0.0) or 0.0)
                stage = str(stage_number)
                stage_rows[stage] = stage_rows.get(stage, 0.0) + amount
                route_totals[stage] += amount
            flux_species = {
                species: float(flux.species_kg_hr.get(species, 0.0) or 0.0)
                for species in ("Cr", "CrO2", "CrO3")
            }
            for species in ("CrO2", "CrO3"):
                oxide_vapor_kg_by_species[species] += flux_species[species]
            active_events.append({
                "record_type": "chromium_route_hour",
                "evaporation_flux_kg_hr": flux_species,
                "captured_cr_kg": stage_rows,
                "terminal_cr_kg": terminal,
                "wall_cr_kg": wall,
            })
        return result

    CondensationModel.route = traced_route

    original_step = PyrolysisSimulator.step

    def traced_step(self, *args, **kwargs):
        campaign = getattr(self.melt.campaign, "value", self.melt.campaign)
        active_hour.update({
            "hour": int(self.melt.hour) + 1,
            "campaign": str(campaign),
            "campaign_hour": int(self.melt.campaign_hour) + 1,
        })
        active_events.clear()
        try:
            return original_step(self, *args, **kwargs)
        finally:
            _emit({
                "record_type": "full_lunar_hour_trace",
                **active_hour,
                "events": list(active_events),
            })
            active_hour.clear()

    PyrolysisSimulator.step = traced_step

    def timeout(_signum, _frame):
        raise TimeoutError(
            f"full-lunar trace exceeded {FULL_RUN_TIMEOUT_SECONDS}s"
        )

    signal.signal(signal.SIGALRM, timeout)
    signal.alarm(FULL_RUN_TIMEOUT_SECONDS)
    try:
        _, _, sim = full_builtin_provider_run.__wrapped__(
            SimpleNamespace(param=("lunar_mare_low_ti", None))
        )
    finally:
        signal.alarm(0)

    cr_molar_mass = resolve_species_formula(
        "Cr", sim.species_formula_registry,
    ).molar_mass_kg_per_mol()
    chromium_by_account: dict[str, float] = {}
    chromium_species_by_account: dict[str, dict[str, float]] = {}
    for account, species_mol in sim.atom_ledger.mol_by_account().items():
        chromium_mol = sim.atom_ledger.atom_moles_by_account(account).get("Cr", 0.0)
        if chromium_mol:
            chromium_by_account[account] = float(chromium_mol) * cr_molar_mass
        carriers = {}
        for species, amount in species_mol.items():
            formula = resolve_species_formula(
                species, sim.species_formula_registry,
            )
            if formula.elements.get("Cr", 0.0) and float(amount) != 0.0:
                carriers[species] = float(amount)
        if carriers:
            chromium_species_by_account[account] = carriers

    expected_cr = json.loads(
        (ROOT / "tests/fixtures/condensation_green.json").read_text()
    )["full_lunar"]["Cr"]
    _emit({
        "record_type": "full_lunar_summary",
        "complete": bool(sim.is_complete()),
        "route_cr_kg": route_totals,
        "held_pin_cr_kg": expected_cr,
        "actual_minus_pin_cr_kg": {
            key: route_totals[key] - float(expected_cr[key])
            for key in route_totals
            if key in expected_cr
        },
        "unrouted_elemental_cr_kg_vs_pin": (
            float(expected_cr["inlet"]) - route_totals["inlet"]
        ),
        "cr_oxide_vapor_kg_by_species": oxide_vapor_kg_by_species,
        "final_cr_element_kg_by_account": chromium_by_account,
        "final_cr_species_mol_by_account": chromium_species_by_account,
    })


if __name__ == "__main__":
    main()
