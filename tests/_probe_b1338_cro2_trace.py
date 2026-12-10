"""Untracked Studio trace for the b-1338 12-hour chromium pin."""

from __future__ import annotations

import json


def test_probe_lunar_cro2_surface_and_stage_trace() -> None:
    import copy

    from simulator.core import PyrolysisSimulator
    from simulator.melt_backend.base import InternalAnalyticalBackend
    from simulator.state import CampaignPhase
    from tests.chemistry.test_chromium_cro2_provider_behavior import _load_yaml

    setpoints = copy.deepcopy(_load_yaml("setpoints.yaml"))
    setpoints.setdefault("chemistry_kernel", {})["allow_fallback_vapor"] = True
    setpoints["chemistry_kernel"]["allow_unmeasured_alpha_fallback"] = True
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        setpoints,
        _load_yaml("feedstocks.yaml"),
        _load_yaml("vapor_pressures.yaml"),
    )
    sim.load_batch("lunar_mare_low_ti", mass_kg=1000.0)
    sim.record.additives_kg["O2"] = 1.0
    sim.atom_ledger.load_external(
        "process.overhead_gas",
        {"O2": 1.0},
        source="b-1338 CrO2 probe buffer",
        material_origin="feedstock",
    )
    sim.melt.temperature_C = 1500.0
    sim.start_campaign(CampaignPhase.C2A)

    rows = []
    prior_stage_cr = {
        str(stage.stage_number): float(stage.collected_kg.get("Cr", 0.0))
        for stage in sim.train.stages
    }
    prior_stage_cr2o3 = {
        str(stage.stage_number): float(stage.collected_kg.get("Cr2O3", 0.0))
        for stage in sim.train.stages
    }
    for _ in range(12):
        transitions_before = len(sim.atom_ledger.transitions)
        snapshot = sim.step()
        surface = dict(
            getattr(sim, "_surface_backpressure_diagnostic", {}) or {}
        )
        terms = surface.get("closed_form_terms") or {}
        term = terms.get("CrO2")
        cr_term = terms.get("Cr")
        evaporation_diagnostic = dict(
            getattr(sim, "_last_evaporation_flux_diagnostic", {}) or {}
        )
        series = evaporation_diagnostic.get(
            "evaporation_series_resistance", {}
        ) or {}
        cr_series = series.get("Cr")
        stage_cr = {
            str(stage.stage_number): float(stage.collected_kg.get("Cr", 0.0))
            for stage in sim.train.stages
        }
        stage_cr2o3 = {
            str(stage.stage_number): float(stage.collected_kg.get("Cr2O3", 0.0))
            for stage in sim.train.stages
        }
        rows.append(
            {
                "hour": snapshot.hour,
                "temperature_C": sim.melt.temperature_C,
                "surface_pO2_Pa": float(
                    (
                        getattr(sim, "_surface_backpressure_partials_Pa", {})
                        or {}
                    ).get("O2", 0.0)
                ),
                "CrO2_term": term,
                "Cr_term": cr_term,
                "Cr_series": cr_series,
                "Cr_surface_Pa": float(
                    (getattr(sim, "_surface_backpressure_partials_Pa", {}) or {})
                    .get("Cr", 0.0)
                ),
                "surface_total_pressure_Pa": surface.get("total_pressure_Pa"),
                "evap_flux_kg_hr": dict(snapshot.evap_flux.species_kg_hr),
                "overhead_O2_mol": sim.atom_ledger.mol_by_account(
                    "process.overhead_gas"
                ).get("O2", 0.0),
                "stage_Cr_delta_kg": {
                    key: stage_cr[key] - prior_stage_cr.get(key, 0.0)
                    for key in stage_cr
                },
                "stage_Cr2O3_delta_kg": {
                    key: stage_cr2o3[key] - prior_stage_cr2o3.get(key, 0.0)
                    for key in stage_cr2o3
                },
                "transition_reasons": [
                    transition.reason
                    for transition in sim.atom_ledger.transitions[transitions_before:]
                ],
                "mass_balance_error_pct": snapshot.mass_balance_error_pct,
            }
        )
        prior_stage_cr = stage_cr
        prior_stage_cr2o3 = stage_cr2o3
    print("PROBE-JSON-BEGIN")
    print(json.dumps({"probe": "lunar_cro2_surface_and_stage_trace", "rows": rows}, sort_keys=True, default=str))
    print("PROBE-JSON-END")
