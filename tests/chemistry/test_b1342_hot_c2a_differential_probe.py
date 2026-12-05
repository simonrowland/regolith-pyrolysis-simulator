from __future__ import annotations

import copy
import json

from simulator.core import PyrolysisSimulator
from simulator.melt_backend.base import InternalAnalyticalBackend
from simulator.state import CampaignPhase
from tests.chemistry.test_chromium_cro2_provider_behavior import _load_yaml


CLEANED_MELT = "process.cleaned_melt"
OVERHEAD_GAS = "process.overhead_gas"


def _species_moles(lots, account: str, species: str, registry) -> float:
    return sum(
        lot.species_moles_for(registry).get(species, 0.0)
        for lot in lots
        if lot.account == account
    )


def _channel_pressure(report, species: str, field: str):
    channel = (report or {}).get("channels_by_species", {}).get(species, {})
    pressure = channel.get(field, {})
    value = pressure.get("pa") if pressure.get("kind") == "value" else None
    return float(value) if value is not None else None


def test_hot_c2a_fe_redox_and_chromium_hourly_differential_probe():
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
        OVERHEAD_GAS,
        {"O2": 1.0},
        source="IW pO2 buffer",
        material_origin="feedstock",
    )
    sim.melt.temperature_C = 1500.0
    sim.start_campaign(CampaignPhase.C2A)

    previous_stage_cr = {
        str(stage.stage_number): float(stage.collected_kg.get("Cr", 0.0))
        for stage in sim.train.stages
    }
    registry = sim.species_formula_registry

    for hour in range(1, 13):
        transition_count = len(sim.atom_ledger.transitions)
        sim.step()
        new_transitions = sim.atom_ledger.transitions[transition_count:]
        redox_transitions = [
            transition
            for transition in new_transitions
            if transition.reason == "fe_redox_respeciation"
        ]
        applied_extent_mol = sum(
            _species_moles(t.credits, CLEANED_MELT, "Fe2O3", registry)
            - _species_moles(t.debits, CLEANED_MELT, "Fe2O3", registry)
            for t in redox_transitions
        )
        # Positive O2 debit means consumption; an O2 credit is reported as
        # negative debit so reduction remains visible in the same field.
        o2_debit_mol = sum(
            _species_moles(t.debits, OVERHEAD_GAS, "O2", registry)
            - _species_moles(t.credits, OVERHEAD_GAS, "O2", registry)
            for t in redox_transitions
        )

        melt = sim.atom_ledger.mol_by_account(CLEANED_MELT)
        feo_mol = float(melt.get("FeO", 0.0))
        fe2o3_mol = float(melt.get("Fe2O3", 0.0))
        stage_cr = {
            str(stage.stage_number): float(stage.collected_kg.get("Cr", 0.0))
            for stage in sim.train.stages
        }
        stage_delta_cr = {
            stage: amount - previous_stage_cr.get(stage, 0.0)
            for stage, amount in stage_cr.items()
        }
        previous_stage_cr = stage_cr
        vapour_report = sim._last_vapour_batch_report or {}
        print("B1342_C2A_DIFF " + json.dumps({
            "hour": hour,
            "fe_redox_extent_mol_fe2o3": applied_extent_mol,
            "fe_redox_o2_debit_mol": o2_debit_mol,
            "fe_redox_transition_count": len(redox_transitions),
            "melt_FeO_mol": feo_mol,
            "melt_Fe2O3_mol": fe2o3_mol,
            "melt_Fe3_mol": 2.0 * fe2o3_mol,
            "melt_Fe3_to_Fe2": (
                2.0 * fe2o3_mol / feo_mol if feo_mol else None
            ),
            "melt_Cr2O3_mol": float(melt.get("Cr2O3", 0.0)),
            "CrO2_P_eq_Pa": _channel_pressure(
                vapour_report, "CrO2", "pressure",
            ),
            "CrO3_P_eq_Pa": _channel_pressure(
                vapour_report, "CrO3", "pressure",
            ),
            "CrO2_selected_runtime_pressure_Pa": _channel_pressure(
                vapour_report, "CrO2", "selected_runtime_pressure",
            ),
            "CrO3_selected_runtime_pressure_Pa": _channel_pressure(
                vapour_report, "CrO3", "selected_runtime_pressure",
            ),
            "Cr_captured_by_stage_kg": stage_delta_cr,
            "Cr_captured_cumulative_by_stage_kg": stage_cr,
        }, sort_keys=True), flush=True)
