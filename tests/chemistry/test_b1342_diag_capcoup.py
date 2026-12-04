from __future__ import annotations

import math

import pytest

from simulator.state import CampaignPhase
from tests.test_capacity_coupling import (
    _real_capacity_sim,
)


def test_report_hot_fe_split_cr_oxide_oxygen_effect(monkeypatch):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    monkeypatch.setattr(
        sim,
        "_compute_capacity_coupling_shadow",
        lambda _equilibrium: (_ for _ in ()).throw(
            AssertionError("default-off live path must not compute capacity")
        ),
    )
    route_results = []
    raw_flux_rates = {}
    original_route = sim.condensation_model.route
    original_depletion = sim._apply_analytic_evaporation_depletion

    def capture_route(*args, **kwargs):
        result = original_route(*args, **kwargs)
        route_results.append(result)
        return result

    def capture_depletion(flux, *args, **kwargs):
        raw_flux_rates.update(flux.species_kg_hr)
        return original_depletion(flux, *args, **kwargs)

    monkeypatch.setattr(sim.condensation_model, "route", capture_route)
    monkeypatch.setattr(
        sim,
        "_apply_analytic_evaporation_depletion",
        capture_depletion,
    )
    transition_start = len(sim.atom_ledger.transitions)
    opening_o2_mol = sim.atom_ledger.mol_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0)
    opening_cr2o3_kg = sim.atom_ledger.kg_by_account(
        "process.cleaned_melt"
    ).get("Cr2O3", 0.0)
    snapshot = sim.step()

    reservations = [
        result.overhead_o2_reservation
        for result in route_results
        if isinstance(result.overhead_o2_reservation, dict)
    ]
    assert reservations
    reservation = reservations[-1]
    new_transitions = sim.atom_ledger.transitions[transition_start:]
    cr_vapour_rows = []
    o2_sequence = []
    flagged_lots = []
    for transition in new_transitions:
        if transition.name in {"evaporate_CrO2", "evaporate_CrO3"}:
            debit_mol = math.fsum(
                float(lot.species_moles_for().get("Cr2O3", 0.0))
                for lot in transition.debits
                if lot.account == "process.cleaned_melt"
            )
            credit_mol = math.fsum(
                float(lot.species_moles_for().get(transition.name.removeprefix(
                    "evaporate_"), 0.0))
                for lot in transition.credits
                if lot.account == "process.overhead_gas"
            )
            cr_vapour_rows.append(
                f"{transition.name}:Cr2O3_debit={debit_mol:.17g} mol, "
                f"vapour_credit={credit_mol:.17g} mol"
            )
        debit_o2 = sim._transition_species_mol(
            transition, side="debits", account="process.overhead_gas",
            species="O2",
        )
        credit_o2 = sim._transition_species_mol(
            transition, side="credits", account="process.overhead_gas",
            species="O2",
        )
        if debit_o2 or credit_o2:
            o2_sequence.append(
                f"{transition.name}:{credit_o2 - debit_o2:+.17g} mol"
            )
        for side, lots in (
            ("debit", transition.debits),
            ("credit", transition.credits),
        ):
            for lot in lots:
                for flag in lot.meta.get("flags", ()):
                    if flag.get("code") == "overhead_o2_supply_limited":
                        flagged_lots.append(
                            f"{transition.name}:{side}:{','.join(sorted(lot.species_kg))}:"
                            f"f={float(flag['f']):.17g}"
                        )

    from tests.studio_pin_support import capacity_pin_values

    pins = capacity_pin_values(snapshot)
    consumers = [
        f"{row['consumer']}/{row['species']}={float(row['demanded_mol']):.17g}"
        for row in reservation.get("consumers", ())
    ]
    pinned_flux_kg_hr = 0.06423669542196676
    closing_o2_mol = sim.atom_ledger.mol_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0)
    closing_cr2o3_kg = sim.atom_ledger.kg_by_account(
        "process.cleaned_melt"
    ).get("Cr2O3", 0.0)
    message = "\n".join((
        f"hour={snapshot.hour}; "
        f"non_phosphorus_kg_hr={pins['non_phosphorus_kg_hr']:.17g}",
        f"delta_from_green_pin="
        f"{pins['non_phosphorus_kg_hr'] - pinned_flux_kg_hr:+.17g} kg/hr",
        f"A={float(reservation['available_mol']):.17g}; "
        f"credits={reservation['unscaled_o2_credit_mol_by_species']}; "
        f"consumers=[{','.join(consumers)}]; "
        f"gross_D={float(reservation['gross_demanded_mol']):.17g}; "
        f"net_D={float(reservation['demanded_mol']):.17g}; "
        f"f={float(reservation['f']):.17g}; scaled={reservation['scaled_species']}",
        f"O2_open={opening_o2_mol:.17g}; O2_close={closing_o2_mol:.17g}; "
        f"Cr2O3_open={opening_cr2o3_kg:.17g} kg; "
        f"Cr2O3_close={closing_cr2o3_kg:.17g} kg",
        f"raw_CrO2={float(raw_flux_rates.get('CrO2', 0.0)):.17g} kg/hr; "
        f"raw_CrO3={float(raw_flux_rates.get('CrO3', 0.0)):.17g} kg/hr",
        f"flux_CrO2="
        f"{snapshot.evap_flux.species_kg_hr.get('CrO2', 0.0):.17g} kg/hr; "
        f"flux_CrO3={snapshot.evap_flux.species_kg_hr.get('CrO3', 0.0):.17g} kg/hr",
        f"Cr_vapour=[{','.join(cr_vapour_rows)}]; "
        f"O2_sequence=[{','.join(o2_sequence)}]",
        f"flagged_lots=[{','.join(flagged_lots)}]",
    ))
    assert len(message) < 4000, message
    pytest.fail(message)


def test_report_sso2_owner_first_tick_cr_oxide_oxygen_effect(monkeypatch):
    from simulator.condensation import CondensationModel
    from simulator.core import PyrolysisSimulator
    from simulator.optimize.sso2_evidence import (
        build_sso2_owner_recipe_execution,
    )

    route_results = []
    first_tick = {}
    raw_flux_rates = {}
    original_route = CondensationModel.route
    original_step = PyrolysisSimulator._step_one_hour
    original_depletion = (
        PyrolysisSimulator._apply_analytic_evaporation_depletion
    )

    def capture_route(self, *args, **kwargs):
        result = original_route(self, *args, **kwargs)
        route_results.append(result)
        return result

    def capture_depletion(self, flux, *args, **kwargs):
        if not raw_flux_rates:
            raw_flux_rates.update(flux.species_kg_hr)
        return original_depletion(self, flux, *args, **kwargs)

    def capture_first_tick(self, *args, **kwargs):
        transition_start = len(self.atom_ledger.transitions)
        first_tick["opening_o2_mol"] = self.atom_ledger.mol_by_account(
            "process.overhead_gas"
        ).get("O2", 0.0)
        first_tick["opening_cr2o3_kg"] = self.atom_ledger.kg_by_account(
            "process.cleaned_melt"
        ).get("Cr2O3", 0.0)
        snapshot = original_step(self, *args, **kwargs)
        if snapshot.hour == 1:
            first_tick["snapshot"] = snapshot
            first_tick["transitions"] = tuple(
                self.atom_ledger.transitions[transition_start:]
            )
        return snapshot

    monkeypatch.setattr(CondensationModel, "route", capture_route)
    monkeypatch.setattr(
        PyrolysisSimulator,
        "_apply_analytic_evaporation_depletion",
        capture_depletion,
    )
    monkeypatch.setattr(
        PyrolysisSimulator,
        "_step_one_hour",
        capture_first_tick,
    )
    execution = build_sso2_owner_recipe_execution(hours=1)
    sim = execution.simulator
    snapshot = first_tick["snapshot"]
    reservation = next(
        result.overhead_o2_reservation
        for result in route_results
        if isinstance(result.overhead_o2_reservation, dict)
    )
    transitions = first_tick["transitions"]
    consumers = [
        f"{row['consumer']}/{row['species']}={float(row['demanded_mol']):.17g}"
        for row in reservation.get("consumers", ())
    ]
    o2_sequence = []
    flagged_lots = []
    cr_vapour = []
    for transition in transitions:
        debit = sim._transition_species_mol(
            transition, side="debits", account="process.overhead_gas",
            species="O2",
        )
        credit = sim._transition_species_mol(
            transition, side="credits", account="process.overhead_gas",
            species="O2",
        )
        if debit or credit:
            o2_sequence.append(
                f"{transition.name}:{credit - debit:+.17g} mol"
            )
        if transition.name in {"evaporate_CrO2", "evaporate_CrO3"}:
            cr_vapour.append(transition.name)
        for side, lots in (
            ("debit", transition.debits),
            ("credit", transition.credits),
        ):
            for lot in lots:
                for flag in lot.meta.get("flags", ()):
                    if flag.get("code") == "overhead_o2_supply_limited":
                        flagged_lots.append(
                            f"{transition.name}:{side}:{','.join(sorted(lot.species_kg))}:"
                            f"f={float(flag['f']):.17g}"
                        )
    closing_o2 = sim.atom_ledger.mol_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0)
    closing_cr2o3 = sim.atom_ledger.kg_by_account(
        "process.cleaned_melt"
    ).get("Cr2O3", 0.0)
    message = "\n".join((
        f"hours=1; status={execution.status}; snapshot_hour={snapshot.hour}",
        f"A={float(reservation['available_mol']):.17g}; "
        f"pre_batch={float(reservation['pre_batch_available_mol']):.17g}; "
        f"credits={reservation['unscaled_o2_credit_mol_by_species']}; "
        f"consumers=[{','.join(consumers)}]; "
        f"SigmaD={float(reservation['demanded_mol']):.17g}; "
        f"f={float(reservation['f']):.17g}; scaled={reservation['scaled_species']}",
        f"O2_open={float(first_tick['opening_o2_mol']):.17g}; "
        f"O2_close={closing_o2:.17g}; "
        f"Cr2O3_open={float(first_tick['opening_cr2o3_kg']):.17g} kg; "
        f"Cr2O3_close={closing_cr2o3:.17g} kg",
        f"raw_CrO2={float(raw_flux_rates.get('CrO2', 0.0)):.17g} kg/hr; "
        f"raw_CrO3={float(raw_flux_rates.get('CrO3', 0.0)):.17g} kg/hr; "
        f"committed_CrO2="
        f"{snapshot.evap_flux.species_kg_hr.get('CrO2', 0.0):.17g} kg/hr; "
        f"committed_CrO3={snapshot.evap_flux.species_kg_hr.get('CrO3', 0.0):.17g} kg/hr",
        f"Cr_vapour_transitions={cr_vapour}; O2_sequence=[{','.join(o2_sequence)}]; "
        f"flagged_lots=[{','.join(flagged_lots)}]",
    ))
    assert len(message) < 4000, message
    pytest.fail(message)
