"""Probe the headless full-run chromium ledger without invoking pytest.

This uses the same deterministic web-run setup and driving helpers as
``tests/test_web_functional_qa.py``. Run it from the repository root on a
Studio; it prints every Cr-bearing account, aggregate Cr-equivalent closure,
and carrier-solver work per simulated hour.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import types
from collections import defaultdict
from dataclasses import replace
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# The repository's tests directory is a namespace package. Seed its local
# search path so an unrelated installed ``tests`` package cannot shadow it.
tests_package = types.ModuleType("tests")
tests_package.__path__ = [str(ROOT / "tests")]
sys.modules["tests"] = tests_package

from simulator.accounting.formulas import resolve_species_formula  # noqa: E402
from simulator.overhead import OverheadGasModel  # noqa: E402
from simulator.run_executor import RunExecutor  # noqa: E402
from tests import test_web_functional_qa as web_qa  # noqa: E402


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


def main() -> None:
    phases: dict[str, dict[str, object]] = {}
    active_phase = ["web"]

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

    original_carrier_solve = OverheadGasModel._solve_carrier_nested_surface_balance
    original_bisect = OverheadGasModel._bisect_monotone_surface
    patches = _PatchSet()

    def tracked_carrier_solve(self, *args, **kwargs):
        stats = phase_stats()
        stats["carrier_solve_calls"] += 1
        stats["carrier_species_records"] += len(kwargs.get("records", ()))
        started = time.process_time()
        try:
            return original_carrier_solve(self, *args, **kwargs)
        finally:
            stats["carrier_cpu_seconds"] += time.process_time() - started

    def tracked_bisect(self, *args, **kwargs):
        level = str(kwargs["level"])
        by_level = phase_stats()["bisections"]
        item = by_level.setdefault(level, {"calls": 0, "iterations": 0})
        item["calls"] += 1
        result = original_bisect(self, *args, **kwargs)
        item["iterations"] += int(result.get("iterations", 0))
        return result

    patches.setattr(
        OverheadGasModel,
        "_solve_carrier_nested_surface_balance",
        tracked_carrier_solve,
    )
    patches.setattr(
        OverheadGasModel,
        "_bisect_monotone_surface",
        tracked_bisect,
    )

    driver = None
    with tempfile.TemporaryDirectory(prefix="cr-ledger-probe-") as scratch:
        try:
            web_started = time.process_time()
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
            web_cpu = time.process_time() - web_started
            web_hours = sum(
                event.get("name") == "per_hour_summary" for event in events
            )
            web_work = _work_summary(phase_stats(), int(web_hours))

            sim = state["session"].simulator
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
                "runner_cpu_seconds": runner_cpu,
                "combined_cpu_seconds": web_cpu + runner_cpu,
                "carrier_work": {
                    "web": web_work,
                    "runner": runner_work,
                },
            }
            print(json.dumps(result, sort_keys=True, indent=2))
        finally:
            if driver is not None:
                web_qa._close_web_driver(driver)
            patches.undo()


if __name__ == "__main__":
    main()
