"""Run-only trace for the b-1342 shared overhead-O2 reservation scenarios."""

from __future__ import annotations

import contextlib
import json
import math
import os
import runpy
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import yaml

from simulator import condensation
from simulator.condensation_routing import stage_key_for_stage
from simulator.core import PyrolysisSimulator
from simulator.melt_backend.base import InternalAnalyticalBackend
from simulator.runner import (
    PyrolysisRun,
    SIO_YIELD_CAMPAIGN,
    build_sio_yield_report,
    main_sio_yield,
)
from simulator.state import CampaignPhase


CAPTURE_SPECIES = ("Fe", "Na", "K", "Mg", "SiO", "Cr")


def _json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


class DrawTrace:
    def __init__(self, output):
        self.output = output
        self.active: dict[str, Any] | None = None
        self.draw_index = 0

    def emit(self, record: Mapping[str, Any]) -> None:
        self.output.write(
            json.dumps(_json_safe(record), sort_keys=True, allow_nan=False)
            + "\n"
        )
        self.output.flush()

    @contextlib.contextmanager
    def run(self, scenario: str, campaign: str, variant: str):
        previous = self.active
        self.active = {
            "scenario": scenario,
            "campaign": campaign,
            "run_variant": variant,
            "hour": None,
            "step_count": 0,
            "draw_start": self.draw_index + 1,
        }
        try:
            yield self.active
        finally:
            self.active = previous

    def traced_step(self, original_step):
        def step(simulator, *args, **kwargs):
            if self.active is not None:
                self.active["step_count"] += 1
                campaign_hour = getattr(
                    getattr(simulator, "melt", None), "campaign_hour", None
                )
                self.active["hour"] = (
                    int(campaign_hour) + 1
                    if campaign_hour is not None
                    else self.active["step_count"]
                )
            return original_step(simulator, *args, **kwargs)

        return step

    def traced_draw(self, original_draw):
        def draw(reserved_mol_by_key, live_available_mol, **kwargs):
            caller_frame = sys._getframe(1)
            caller = (
                f"{caller_frame.f_globals.get('__name__', '<unknown>')}"
                f".{caller_frame.f_code.co_qualname}"
            )
            requested = {}
            input_error = None
            try:
                requested = {
                    str(key): float(value)
                    for key, value in reserved_mol_by_key.items()
                }
            except Exception as exc:
                input_error = f"{type(exc).__name__}: {exc}"
            consumers = None
            reconstruction_error = None
            reconstruct = kwargs.get("reconstruct")
            if callable(reconstruct):
                try:
                    consumers = {
                        str(key): float(value)
                        for key, value in reconstruct(1.0).items()
                    }
                except Exception as exc:
                    reconstruction_error = f"{type(exc).__name__}: {exc}"
            if consumers is None:
                consumers = requested
            try:
                fsum_d = math.fsum(consumers.values())
            except (OverflowError, ValueError):
                fsum_d = math.nan
            try:
                input_fsum_d = math.fsum(requested.values())
            except (OverflowError, ValueError):
                input_fsum_d = math.nan

            context = dict(self.active or {})
            self.draw_index += 1
            try:
                result = original_draw(
                    reserved_mol_by_key, live_available_mol, **kwargs
                )
            except BaseException as exc:
                self.emit({
                    "record_type": "draw",
                    "draw_index": self.draw_index,
                    "scenario": context.get("scenario", "unscoped"),
                    "run_variant": context.get("run_variant"),
                    "campaign": context.get("campaign"),
                    "hour": context.get("hour"),
                    "caller": caller,
                    "consumer_ids": sorted(consumers),
                    "D_i_mol_o2": consumers,
                    "fsum_D_mol_o2": fsum_d,
                    "input_fsum_D_mol_o2": input_fsum_d,
                    "A_live_overhead_o2_mol": live_available_mol,
                    "maximum_factor": kwargs.get("maximum_factor", 1.0),
                    "f": None,
                    "residual_mol_o2": None,
                    "supply_flag": None,
                    "status": "raised",
                    "error": f"{type(exc).__name__}: {exc}",
                    "requested_by_key_mol_o2": requested,
                    "input_error": input_error,
                    "reconstruction_error": reconstruction_error,
                })
                raise
            self.emit({
                "record_type": "draw",
                "draw_index": self.draw_index,
                "scenario": context.get("scenario", "unscoped"),
                "run_variant": context.get("run_variant"),
                "campaign": context.get("campaign"),
                "hour": context.get("hour"),
                "caller": caller,
                "consumer_ids": sorted(consumers),
                "D_i_mol_o2": consumers,
                "fsum_D_mol_o2": fsum_d,
                "input_fsum_D_mol_o2": input_fsum_d,
                "A_live_overhead_o2_mol": live_available_mol,
                "maximum_factor": kwargs.get("maximum_factor", 1.0),
                "f": result.factor,
                "residual_mol_o2": result.residual_mol,
                "supply_flag": result.flag,
                "status": result.status,
                "requested_by_key_mol_o2": requested,
                "input_error": input_error,
                "reconstruction_error": reconstruction_error,
            })
            return result

        return draw

    def draw_range(self, run_state: Mapping[str, Any]) -> list[int]:
        first = int(run_state["draw_start"])
        if self.draw_index < first:
            return []
        return [first, self.draw_index]


def _route_totals() -> dict[str, dict[str, float]]:
    return {
        species: {
            "inlet": 0.0,
            "terminal": 0.0,
            "wall": 0.0,
            **{str(stage): 0.0 for stage in range(8)},
        }
        for species in CAPTURE_SPECIES
    }


def _total_chromium_mol(simulator: PyrolysisSimulator) -> float:
    return sum(
        simulator.atom_ledger.atom_moles_by_account(account).get("Cr", 0.0)
        for account in simulator.atom_ledger.kg_by_account()
    )


def _load_yaml(name: str) -> dict[str, Any]:
    return yaml.safe_load((ROOT / "data" / name).read_text())


def _install_test_route_fixture() -> Any:
    namespace = runpy.run_path(str(ROOT / "conftest.py"))
    fixture = namespace["production_configured_condensation_route"]
    install = getattr(fixture, "__wrapped__", None)
    if install is None:
        raise RuntimeError(
            "could not access production_configured_condensation_route body"
        )

    class Patch:
        @staticmethod
        def setattr(target, name, value, raising=True):
            if raising and not hasattr(target, name):
                raise AttributeError(name)
            setattr(target, name, value)

    previous = condensation.CondensationModel.route
    install(Patch())
    return previous


def _run_lunar_24h(trace: DrawTrace) -> None:
    scenario = "lunar_mare_low_ti_C0_24h"
    error = None
    final_values: dict[str, Any] = {}
    with trace.run(scenario, "C0", "lunar_24h_capture_pin") as state:
        try:
            with contextlib.redirect_stdout(sys.stderr):
                result = PyrolysisRun(
                    feedstock_id="lunar_mare_low_ti",
                    campaign="C0",
                    hours=24,
                    allow_fallback_vapor=True,
                    allow_unmeasured_alpha_fallback=True,
                    run_metadata_overrides={
                        "started_at_utc": "2026-05-15T00:00:00Z",
                        "kernel_commit_sha": "t1217-green",
                    },
                ).run()
            if result.get("status") != "ok":
                raise RuntimeError(
                    f"runner status={result.get('status')!r}"
                )
            final_values["runner_status"] = result.get("status")
            final_values["lunar_24h_route_capture_kg"] = state.get(
                "route_totals", {}
            )
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            final_values["lunar_24h_route_capture_kg"] = state.get(
                "route_totals", {}
            )
    trace.emit({
        "record_type": "scenario_summary",
        "scenario": scenario,
        "campaign": "C0",
        "draw_indices": trace.draw_range(state),
        "final_values": final_values,
        "error": error,
    })


def _run_lunar_sio(trace: DrawTrace) -> None:
    scenario = "lunar_sio_c2a_24h"
    error = None
    final_values: dict[str, Any] = {}
    draw_indices: dict[str, list[int]] = {}
    cli_error = None
    with tempfile.TemporaryDirectory(
        prefix="b1342-fold9-sio-", dir=os.environ["TMPDIR"]
    ) as scratch:
        output_path = Path(scratch) / "lunar_mare_low_ti_c2a.json"
        with trace.run(scenario, SIO_YIELD_CAMPAIGN, "cli_golden") as state:
            try:
                with contextlib.redirect_stdout(sys.stderr):
                    return_code = main_sio_yield([
                        "--feedstock",
                        "lunar_mare_low_ti",
                        "--campaign",
                        "C2A_continuous",
                        "--hours",
                        "24",
                        "--allow-unmeasured-alpha-fallback",
                        "--output",
                        str(output_path),
                    ])
                if return_code != 0:
                    raise RuntimeError(f"CLI returned {return_code}")
                report = json.loads(output_path.read_text())
                final_values["cli_wall_deposit_kg_by_species"] = report[
                    "wall_deposit_kg"
                ]
            except Exception as exc:
                cli_error = f"{type(exc).__name__}: {exc}"
            draw_indices["cli_golden"] = trace.draw_range(state)

    previous_route = None
    try:
        previous_route = _install_test_route_fixture()
        with trace.run(
            scenario, SIO_YIELD_CAMPAIGN, "restored_capture_closure"
        ) as state:
            try:
                with contextlib.redirect_stdout(sys.stderr):
                    _, diagnostics = build_sio_yield_report(
                        feedstock_id="lunar_mare_low_ti",
                        hours=24,
                        include_diagnostics=True,
                        allow_unmeasured_alpha_fallback=True,
                    )
                final_values["restored_capture_closure_error_pct"] = (
                    diagnostics["closure_error_pct"]
                )
                final_values["restored_capture_mass_balance_error_pct"] = (
                    diagnostics["mass_balance_error_pct"]
                )
                final_values["restored_capture_sio_mol_terms"] = {
                    key: diagnostics[key]
                    for key in (
                        "sio_evaporated_mol",
                        "si_terminal_mol",
                        "sio2_terminal_mol",
                        "sio_wall_mol",
                        "sio_escape_mol",
                        "sio_retained_holdup_mol",
                        "sio2_gas_escape_mol",
                    )
                }
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
            draw_indices["restored_capture_closure"] = trace.draw_range(state)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        if previous_route is not None:
            condensation.CondensationModel.route = previous_route
    if cli_error:
        error = (
            f"CLI: {cli_error}"
            if error is None
            else f"{error}; CLI: {cli_error}"
        )
    trace.emit({
        "record_type": "scenario_summary",
        "scenario": scenario,
        "campaign": SIO_YIELD_CAMPAIGN,
        "draw_indices": draw_indices,
        "final_values": final_values,
        "error": error,
    })


def _run_chromium_stage_capture(trace: DrawTrace) -> None:
    scenario = "lunar_mare_c2a_chromium_stage_cr_capture"
    error = None
    final_values: dict[str, Any] = {}
    with trace.run(scenario, "C2A", "chromium_stage_capture_pin") as state:
        try:
            setpoints = _load_yaml("setpoints.yaml")
            setpoints.setdefault("chemistry_kernel", {})[
                "allow_fallback_vapor"
            ] = True
            setpoints["chemistry_kernel"][
                "allow_unmeasured_alpha_fallback"
            ] = True
            backend = InternalAnalyticalBackend()
            backend.initialize({})
            simulator = PyrolysisSimulator(
                backend,
                setpoints,
                _load_yaml("feedstocks.yaml"),
                _load_yaml("vapor_pressures.yaml"),
            )
            simulator.load_batch("lunar_mare_low_ti", mass_kg=1000.0)
            initial_cr_mol = _total_chromium_mol(simulator)
            simulator.record.additives_kg["O2"] = 1.0
            simulator.atom_ledger.load_external(
                "process.overhead_gas",
                {"O2": 1.0},
                source="IW pO2 buffer",
                material_origin="feedstock",
            )
            simulator.melt.temperature_C = 1500.0
            simulator.start_campaign(CampaignPhase.C2A)
            closures = []
            for _ in range(12):
                snapshot = simulator.step()
                closures.append(abs(snapshot.mass_balance_error_pct))
            terminal_chromia = simulator.atom_ledger.kg_by_account(
                "terminal.chromium_condensed_oxide_stored"
            )
            captured_cr_by_stage = {
                stage.stage_number: stage.collected_kg["Cr"]
                for stage in simulator.train.stages
                if stage.collected_kg.get("Cr", 0.0) > 0.0
            }
            final_values.update({
                "captured_cr_by_stage_kg": captured_cr_by_stage,
                "terminal_chromia_kg": terminal_chromia,
                "stage_cr2o3_kg": sum(
                    stage.collected_kg.get("Cr2O3", 0.0)
                    for stage in simulator.train.stages
                ),
                "initial_chromium_mol": initial_cr_mol,
                "final_chromium_mol": _total_chromium_mol(simulator),
                "max_mass_balance_error_pct": max(closures),
            })
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
    trace.emit({
        "record_type": "scenario_summary",
        "scenario": scenario,
        "campaign": "C2A",
        "draw_indices": trace.draw_range(state),
        "final_values": final_values,
        "error": error,
    })


def main() -> int:
    output = sys.stdout
    trace = DrawTrace(output)
    original_draw = condensation.draw_overhead_oxygen
    original_step = PyrolysisSimulator.step
    original_route = condensation.CondensationModel.route

    def route_with_lunar_pin_totals(model, flux, melt):
        result = original_route(model, flux, melt)
        state = trace.active
        if (
            state is not None
            and state["scenario"] == "lunar_mare_low_ti_C0_24h"
        ):
            totals = state.setdefault("route_totals", _route_totals())
            for species in CAPTURE_SPECIES:
                row = totals[species]
                row["inlet"] += flux.species_kg_hr.get(species, 0.0)
                row["terminal"] += result.remaining_by_species.get(species, 0.0)
                row["wall"] += result.wall_deposit_by_species.get(species, 0.0)
                for stage_key, captures in result.condensed_by_stage_species.items():
                    stage_number = next(
                        stage.stage_number
                        for stage in model.train.stages
                        if stage_key_for_stage(
                            stage,
                            falsey_sub_order_is_zero=True,
                            include_collector_fallback=True,
                        ) == stage_key
                    )
                    row[str(stage_number)] += captures.get(species, 0.0)
        return result

    condensation.draw_overhead_oxygen = trace.traced_draw(original_draw)
    PyrolysisSimulator.step = trace.traced_step(original_step)
    condensation.CondensationModel.route = route_with_lunar_pin_totals
    try:
        _run_lunar_24h(trace)
        _run_lunar_sio(trace)
        _run_chromium_stage_capture(trace)
    finally:
        condensation.draw_overhead_oxygen = original_draw
        PyrolysisSimulator.step = original_step
        condensation.CondensationModel.route = original_route
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
