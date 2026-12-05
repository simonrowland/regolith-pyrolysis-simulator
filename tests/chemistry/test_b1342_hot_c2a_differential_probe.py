from __future__ import annotations

import copy
import json
import math

import simulator.condensation as condensation_module
from simulator.accounting.formulas import resolve_species_formula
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


def _cr_atom_moles_by_account(sim):
    result = {}
    for account in sim.atom_ledger.kg_by_account():
        chromium_mol = float(
            sim.atom_ledger.atom_moles_by_account(account).get("Cr", 0.0)
        )
        if chromium_mol != 0.0:
            result[account] = chromium_mol
    return result


def _cr_atom_mole_delta(before, after):
    result = {}
    for account in before.keys() | after.keys():
        delta = float(after.get(account, 0.0)) - float(before.get(account, 0.0))
        if delta != 0.0:
            result[account] = delta
    return result


def _cr_species_moles_by_account(sim):
    result = {}
    for account, species_moles in sim.atom_ledger.mol_by_account().items():
        cr_species = {}
        for species, raw_mol in species_moles.items():
            formula = resolve_species_formula(
                species, sim.species_formula_registry,
            )
            if formula.elements.get("Cr", 0.0) and float(raw_mol) != 0.0:
                cr_species[species] = float(raw_mol)
        if cr_species:
            result[account] = cr_species
    return result


def _cr_species_mole_delta(before, after):
    result = {}
    for account in before.keys() | after.keys():
        delta = {
            species: float(after.get(account, {}).get(species, 0.0))
            - float(before.get(account, {}).get(species, 0.0))
            for species in (
                before.get(account, {}).keys()
                | after.get(account, {}).keys()
            )
        }
        nonzero = {species: value for species, value in delta.items() if value}
        if nonzero:
            result[account] = nonzero
    return result


def _cr_atoms_by_category(accounts):
    categories = {
        "melt": {},
        "overhead_gas": {},
        "condenser_stages_ledger": {},
        "wall_deposit": {},
        "terminal_offgas": {},
        "other": {},
    }
    for account, chromium_mol in accounts.items():
        if account == CLEANED_MELT:
            category = "melt"
        elif account == OVERHEAD_GAS:
            category = "overhead_gas"
        elif account == "process.condensation_train":
            category = "condenser_stages_ledger"
        elif (
            account == "process.wall_deposit"
            or account.startswith("process.wall_deposit_segment_")
        ):
            category = "wall_deposit"
        elif account.startswith("terminal.") or account == "vent":
            category = "terminal_offgas"
        else:
            category = "other"
        categories[category][account] = float(chromium_mol)
    return categories


def _stage_cr_atom_moles(sim):
    registry = sim.species_formula_registry
    by_stage = {}
    for stage in sim.train.stages:
        chromium_mol = 0.0
        for species, mass_kg in stage.collected_kg.items():
            formula = resolve_species_formula(species, registry)
            chromium_atoms = float(formula.elements.get("Cr", 0.0))
            if chromium_atoms and float(mass_kg) != 0.0:
                chromium_mol += (
                    float(mass_kg)
                    / formula.molar_mass_kg_per_mol()
                    * chromium_atoms
                )
        if chromium_mol != 0.0:
            by_stage[str(stage.stage_number)] = chromium_mol
    return by_stage


def _stage_cr_species_moles(sim):
    registry = sim.species_formula_registry
    by_stage = {}
    for stage in sim.train.stages:
        cr_species = {}
        for species, mass_kg in stage.collected_kg.items():
            formula = resolve_species_formula(species, registry)
            if formula.elements.get("Cr", 0.0) and float(mass_kg) != 0.0:
                cr_species[species] = (
                    float(mass_kg) / formula.molar_mass_kg_per_mol()
                )
        if cr_species:
            by_stage[str(stage.stage_number)] = cr_species
    return by_stage


def _cr_atoms_in_lots(lots, registry):
    result = {}
    for lot in lots:
        chromium_mol = float(lot.atom_moles_for(registry).get("Cr", 0.0))
        if chromium_mol != 0.0:
            result[lot.account] = result.get(lot.account, 0.0) + chromium_mol
    return result


def _cr_species_moles_in_lots(lots, registry):
    result = {}
    for lot in lots:
        for species, raw_mol in lot.species_moles_for(registry).items():
            formula = resolve_species_formula(species, registry)
            if formula.elements.get("Cr", 0.0) and float(raw_mol) != 0.0:
                account_species = result.setdefault(lot.account, {})
                account_species[species] = (
                    account_species.get(species, 0.0) + float(raw_mol)
                )
    return result


def _o2_moles_in_lots(lots, registry):
    result = {}
    for lot in lots:
        amount = float(lot.species_moles_for(registry).get("O2", 0.0))
        if amount != 0.0:
            result[lot.account] = result.get(lot.account, 0.0) + amount
    return result


def _chromium_transition_rows(transitions, registry):
    rows = []
    for transition in transitions:
        debit_cr = _cr_atoms_in_lots(transition.debits, registry)
        credit_cr = _cr_atoms_in_lots(transition.credits, registry)
        debit_cr_species = _cr_species_moles_in_lots(
            transition.debits, registry,
        )
        credit_cr_species = _cr_species_moles_in_lots(
            transition.credits, registry,
        )
        debit_o2 = _o2_moles_in_lots(transition.debits, registry)
        credit_o2 = _o2_moles_in_lots(transition.credits, registry)
        if not (debit_cr or credit_cr or debit_o2 or credit_o2):
            continue
        rows.append({
            "name": transition.name,
            "reason": transition.reason,
            "cr_species_mol_debit_by_account": debit_cr_species,
            "cr_species_mol_credit_by_account": credit_cr_species,
            "cr_atom_mol_debit_by_account": debit_cr,
            "cr_atom_mol_credit_by_account": credit_cr,
            "cr_atom_closure_delta_mol": math.fsum(
                credit_cr.values()
            ) - math.fsum(
                debit_cr.values()
            ),
            "o2_mol_debit_by_account": debit_o2,
            "o2_mol_credit_by_account": credit_o2,
        })
    return rows


def _overhead_cr_species_moles(sim):
    overhead = sim.atom_ledger.mol_by_account(OVERHEAD_GAS)
    return {
        species: float(overhead.get(species, 0.0))
        for species in ("CrO2", "CrO3", "Cr", "CrO")
    }


def test_hot_c2a_fe_redox_and_chromium_hourly_differential_probe(
    monkeypatch, capsys,
):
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

    registry = sim.species_formula_registry
    reservation_rows = []
    route_result_type = getattr(
        condensation_module, "CondensationRouteResult", None,
    )
    reserve = getattr(route_result_type, "_reserve_overhead_oxygen", None)
    if callable(reserve):
        def trace_reserve(self, available_mol, *args, **kwargs):
            result = reserve(self, available_mol, *args, **kwargs)
            reservation_rows.append({
                "status": result.get("status"),
                "available_mol": result.get("available_mol", available_mol),
                "demanded_mol": result.get("demanded_mol"),
                "f": result.get("f"),
                "residual_mol": result.get("o2_draw_residual_mol"),
                "consumers": [
                    {
                        key: row.get(key)
                        for key in (
                            "consumer", "species", "surface", "account",
                            "demanded_mol", "reserved_mol",
                        )
                        if key in row
                    }
                    for row in result.get("consumers", ())
                ],
            })
            return result

        monkeypatch.setattr(
            route_result_type, "_reserve_overhead_oxygen", trace_reserve,
        )

    for hour in range(1, 4):
        cr_start = _cr_atom_moles_by_account(sim)
        cr_species_start = _cr_species_moles_by_account(sim)
        stages_start = _stage_cr_atom_moles(sim)
        stage_species_start = _stage_cr_species_moles(sim)
        melt_start = sim.atom_ledger.mol_by_account(CLEANED_MELT)
        overhead_cr_start = _overhead_cr_species_moles(sim)
        o2_start = float(
            sim.atom_ledger.mol_by_account(OVERHEAD_GAS).get("O2", 0.0)
        )
        transition_count = len(sim.atom_ledger.transitions)
        reservation_count = len(reservation_rows)
        sim.step()
        new_transitions = sim.atom_ledger.transitions[transition_count:]
        cr_end = _cr_atom_moles_by_account(sim)
        cr_species_end = _cr_species_moles_by_account(sim)
        stages_end = _stage_cr_atom_moles(sim)
        stage_species_end = _stage_cr_species_moles(sim)
        melt_end = sim.atom_ledger.mol_by_account(CLEANED_MELT)
        overhead_cr_end = _overhead_cr_species_moles(sim)
        cr_delta = _cr_atom_mole_delta(cr_start, cr_end)
        cr_species_delta = _cr_species_mole_delta(
            cr_species_start, cr_species_end,
        )
        stage_delta = _cr_atom_mole_delta(stages_start, stages_end)
        stage_species_delta = _cr_species_mole_delta(
            stage_species_start, stage_species_end,
        )
        closure_delta_mol = math.fsum(cr_delta.values())
        overhead_cr_delta = {
            species: overhead_cr_end[species] - overhead_cr_start[species]
            for species in overhead_cr_end
        }
        o2_end = float(
            sim.atom_ledger.mol_by_account(OVERHEAD_GAS).get("O2", 0.0)
        )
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
        vapour_report = sim._last_vapour_batch_report or {}
        output = "B1342_C2A_DIFF " + json.dumps({
            "hour": hour,
            "overhead_O2_start_mol": o2_start,
            "overhead_O2_end_mol": o2_end,
            "shared_o2_reservations": reservation_rows[reservation_count:],
            "overhead_Cr_atom_mol_start_by_species": overhead_cr_start,
            "overhead_Cr_atom_mol_end_by_species": overhead_cr_end,
            "overhead_Cr_atom_mol_delta_by_species": overhead_cr_delta,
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
            "melt_Cr2O3_start_mol": float(melt_start.get("Cr2O3", 0.0)),
            "melt_Cr2O3_end_mol": float(melt_end.get("Cr2O3", 0.0)),
            "melt_Cr2O3_delta_mol": (
                float(melt_end.get("Cr2O3", 0.0))
                - float(melt_start.get("Cr2O3", 0.0))
            ),
            "cr_atom_mol_by_account_start": cr_start,
            "cr_atom_mol_by_account_end": cr_end,
            "cr_atom_mol_delta_by_account": cr_delta,
            "cr_species_mol_by_account_start": cr_species_start,
            "cr_species_mol_by_account_end": cr_species_end,
            "cr_species_mol_delta_by_account": cr_species_delta,
            "cr_atom_mol_start_by_category": _cr_atoms_by_category(cr_start),
            "cr_atom_mol_end_by_category": _cr_atoms_by_category(cr_end),
            "cr_atom_mol_delta_by_category": _cr_atoms_by_category(cr_delta),
            "cr_atom_closure_delta_mol": closure_delta_mol,
            "cr_atom_closure_relative": (
                closure_delta_mol
                / math.fsum(cr_start.values())
                if cr_start
                else None
            ),
            # Stage collections are a projection of process.condensation_train;
            # report them separately for localization, not as extra closure terms.
            "condenser_stage_cr_atom_mol_start": stages_start,
            "condenser_stage_cr_atom_mol_end": stages_end,
            "condenser_stage_cr_atom_mol_delta": stage_delta,
            "condenser_stage_cr_species_mol_start": stage_species_start,
            "condenser_stage_cr_species_mol_end": stage_species_end,
            "condenser_stage_cr_species_mol_delta": stage_species_delta,
            "cr_transition_ledger": _chromium_transition_rows(
                new_transitions, registry,
            ),
        }, sort_keys=True)
        with capsys.disabled():
            print(output, flush=True)
