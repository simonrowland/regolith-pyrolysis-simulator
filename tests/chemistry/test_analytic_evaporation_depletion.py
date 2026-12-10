"""Regression tests for sub-tick analytic evaporation depletion."""

from __future__ import annotations

import math
from dataclasses import replace

import pytest

import simulator.chemistry.phase_context as phase_context_module
from simulator.accounting import resolve_species_formula
from simulator.condensation import CondensationRouteResult
from simulator.reduced_real_determinism import _authoritative_melt_fO2_log
from simulator.engine_binding_admission import write_gate_curve_memo_record
from simulator.state import CampaignPhase, EvaporationFlux
from tests.chemistry.conftest import _build_sim


def _species_data(sim, species: str) -> dict:
    return (
        sim.vapor_pressures.get("metals", {}).get(species, {})
        or sim.vapor_pressures.get("oxide_vapors", {}).get(species, {})
    )


def _flux(species_kg_hr: dict[str, float]) -> EvaporationFlux:
    flux = EvaporationFlux(species_kg_hr=dict(species_kg_hr))
    flux.update_totals()
    return flux


@pytest.mark.parametrize("initial_fO2_log", [-2.1, -20.0])
def test_evaporation_batch_redox_is_independent_of_carrier_commit_order(
    vapor_pressure_data, feedstocks_data, setpoints_data, monkeypatch,
    initial_fO2_log,
):
    results = []
    for mode in ("single_canonical_reference", "canonical", "producer_first"):
        sim = _build_sim(
            "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data,
            setpoints_data,
        )
        sim.melt.temperature_C = 1900.0
        sim.melt.p_total_mbar = 10.0
        monkeypatch.setattr(
            sim, "_freeze_gate_curve_record",
            lambda: write_gate_curve_memo_record(sim, {
                "source": "test", "solidus_T_C": 1000.0,
                "liquidus_T_C": 1700.0,
                "path": ((1000.0, 0.0), (1700.0, 1.0)),
            }, provider_outcome="produced"),
        )
        sim._refresh_oxygen_reservoir_without_exchange(
            melt_intrinsic_fO2_log=initial_fO2_log,
            reference_T_K=2173.15,
        )
        # A fixed tangent isolates batch integration from the capacity model.
        # These atom-balanced oxide vapors send all removed oxygen out with
        # the vapor/O2 products, so they create no melt redox source.
        monkeypatch.setattr(
            sim, "_melt_redox_source_capacity_mol_per_ln_fO2",
            lambda **kwargs: 1.0,
        )
        flux = _flux({"TiO": 0.01, "Fe": 1.0, "Mg": 0.01})
        sim._configure_condensation_operating_conditions(flux)
        route = sim.condensation_model.route

        canonical_order = ("Mg", "Fe", "TiO")

        def stage3_route(*args, **kwargs):
            result = route(*args, **kwargs)
            assert result.wall_route_species_order == canonical_order
            if mode == "producer_first":
                return replace(
                    result,
                    stage3_reactive_alkali_by_species={
                        "Na": {"uptake_mol": 1.0},
                    },
                )
            return result

        committed = {}
        applied = []
        reader_values = []
        dispatch = sim._dispatch_only
        route_species = sim._route_evaporated_species_to_condensation
        apply_redox = sim._apply_evaporative_redox_source_terms

        def record_dispatch(*args, **kwargs):
            # This is the same reader used by PT-0 quantized_controls.
            reader_values.append(_authoritative_melt_fO2_log(sim))
            return dispatch(*args, **kwargs)

        def record_route(result, species, rate, **kwargs):
            outcome = route_species(result, species, rate, **kwargs)
            if outcome.get("evaporation_transition") is not None:
                committed[species] = outcome["evaporation_transition"]
            return outcome

        def record_apply(transition, **kwargs):
            applied.append(transition)
            return apply_redox(transition, **kwargs)

        monkeypatch.setattr(sim, "_dispatch_only", record_dispatch)
        monkeypatch.setattr(sim, "_route_evaporated_species_to_condensation", record_route)
        monkeypatch.setattr(sim, "_apply_evaporative_redox_source_terms", record_apply)
        monkeypatch.setattr(sim.condensation_model, "route", stage3_route)
        if mode == "single_canonical_reference":
            # Independent orchestration: bypass the batch method under test,
            # commit the fixed allocation, then invoke the unchanged clamp
            # owner exactly once per carrier in canonical order.
            result = stage3_route(flux, sim.melt)
            for species in canonical_order:
                record_route(
                    result, species, flux.species_kg_hr[species],
                    apply_evaporative_redox_source_terms=False,
                )
            for species in canonical_order:
                record_apply(
                    committed[species],
                    exchange_direction="redox_source:evaporative_loss",
                )
        else:
            sim._route_to_condensation(flux)
            assert set(sim._ledger_committed_evap_flux_this_tick.species_kg_hr) == set(flux.species_kg_hr)
        assert tuple(committed) == canonical_order
        assert not any(
            label.startswith("redox_source:evaporative_")
            for label in sim._redox_source_terms_this_hr
        )
        assert sim.atom_ledger.mol_by_account(
            "reservoir.fo2_buffer"
        ).get("O2", 0.0) == pytest.approx(0.0, abs=1e-12)
        results.append((
            sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log,
            sim.atom_ledger.mol_by_account("reservoir.fo2_buffer").get("O2", 0.0),
            sim.atom_ledger.mol_by_account(),
            committed, applied, reader_values,
        ))

    reference, canonical, producer_first = results
    for result in (canonical, producer_first):
        assert result[0] == pytest.approx(reference[0], rel=1e-14, abs=1e-14)
        assert result[1] == pytest.approx(reference[1], rel=1e-14, abs=1e-14)
        assert result[2].keys() == reference[2].keys()
        for account in reference[2]:
            assert result[2][account] == pytest.approx(
                reference[2][account], rel=1e-14, abs=1e-14,
            )
    for _, _, _, committed, applied, reader_values in results:
        assert len(applied) == len(committed) == 3
        for transition in committed.values():
            assert sum(item is transition for item in applied) == 1
        assert [id(item) for item in applied] == [
            id(committed[species]) for species in canonical_order
        ]
        assert len(reader_values) == 6  # evaporation + condensation per carrier
        assert reader_values == [initial_fO2_log] * len(reader_values)


def test_parent_grouped_analytic_depletion_is_shared_and_deterministic(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    available_sio2_kg = sim.atom_ledger.kg_by_account(
        "process.cleaned_melt"
    )["SiO2"]
    stoich_si = sim._evaporation_stoich("Si", _species_data(sim, "Si"))
    stoich_sio = sim._evaporation_stoich("SiO", _species_data(sim, "SiO"))
    raw_rates = {
        "Si": 3.0 * available_sio2_kg / stoich_si["oxide_per_product_kg"],
        "SiO": 2.0 * available_sio2_kg / stoich_sio["oxide_per_product_kg"],
    }

    first = sim._apply_analytic_evaporation_depletion(_flux(raw_rates))
    second = sim._apply_analytic_evaporation_depletion(
        _flux({"SiO": raw_rates["SiO"], "Si": raw_rates["Si"]})
    )

    assert first.species_kg_hr == pytest.approx(second.species_kg_hr)
    parent_draw_kg = (
        first.species_kg_hr["Si"] * stoich_si["oxide_per_product_kg"]
        + first.species_kg_hr["SiO"] * stoich_sio["oxide_per_product_kg"]
    )
    expected_parent_draw_kg = available_sio2_kg * (-math.expm1(-5.0))
    assert parent_draw_kg == pytest.approx(expected_parent_draw_kg, rel=1e-12)
    assert parent_draw_kg < available_sio2_kg
    assert (
        first.species_kg_hr["Si"] * stoich_si["oxide_per_product_kg"]
        / parent_draw_kg
    ) == pytest.approx(3.0 / 5.0, rel=1e-12)


def test_three_titanium_carriers_share_one_parent_debit_and_o2_overhead(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    carriers = ("Ti", "TiO", "TiO2_gas")
    stoich = {
        species: sim._evaporation_stoich(species, _species_data(sim, species))
        for species in carriers
    }
    available_tio2_kg = sim.atom_ledger.kg_by_account(
        "process.cleaned_melt"
    )["TiO2"]
    # Give every channel one full-parent-equivalent raw demand. The grouped
    # limiter must see total exposure=3 and allocate one smoothed parent pool,
    # not let each channel independently debit the same inventory.
    raw_rates = {
        species: available_tio2_kg / row["oxide_per_product_kg"]
        for species, row in stoich.items()
    }
    smoothed = sim._apply_analytic_evaporation_depletion(_flux(raw_rates))
    expected_parent_draw_kg = available_tio2_kg * (-math.expm1(-3.0))
    actual_parent_draw_kg = sum(
        smoothed.species_kg_hr[species]
        * stoich[species]["oxide_per_product_kg"]
        for species in carriers
    )
    assert actual_parent_draw_kg == pytest.approx(
        expected_parent_draw_kg, rel=1e-12
    )
    assert actual_parent_draw_kg < available_tio2_kg

    parent_before_mol = sim.atom_ledger.mol_by_account(
        "process.cleaned_melt"
    )["TiO2"]
    overhead_before_kg = sim.atom_ledger.kg_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0)
    buffer_before_kg = sim.atom_ledger.kg_by_account(
        "reservoir.fo2_buffer"
    ).get("O2", 0.0)
    sim._configure_condensation_operating_conditions(smoothed)
    sim._route_to_condensation(smoothed)
    sim._update_melt_composition(smoothed)
    parent_after_mol = sim.atom_ledger.mol_by_account(
        "process.cleaned_melt"
    ).get("TiO2", 0.0)
    overhead_after_kg = sim.atom_ledger.kg_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0)
    buffer_after_kg = sim.atom_ledger.kg_by_account(
        "reservoir.fo2_buffer"
    ).get("O2", 0.0)

    # One Ti per parent formula and one Ti per gas carrier: parent Ti removed
    # must equal the SUM of carrier Ti, with no hidden per-row full debit.
    carrier_ti_mol = sum(
        sim._atom_moles_for_kg(species, smoothed.species_kg_hr[species])["Ti"]
        for species in carriers
    )
    assert parent_before_mol - parent_after_mol == pytest.approx(
        carrier_ti_mol, rel=1e-12
    )
    expected_o2_kg = sum(
        smoothed.species_kg_hr[species]
        * stoich[species]["O2_per_product_kg"]
        for species in carriers
    )
    projected_source = sim._project_evaporation_overhead_source_mol_hr(
        smoothed.species_kg_hr,
        stoich,
    )
    o2_molar_mass = sim.species_formula_registry["O2"].molar_mass_kg_per_mol()
    assert projected_source["O2"] == pytest.approx(
        expected_o2_kg / o2_molar_mass,
        rel=1e-12,
    )
    # All three competing Ti channels credit their different oxygen yields to
    # one overhead reservoir; the fO2 buffer must not hide the elemental branch.
    actual_o2_kg = overhead_after_kg - overhead_before_kg
    assert actual_o2_kg == pytest.approx(
        expected_o2_kg, rel=1e-12
    )
    assert buffer_after_kg == pytest.approx(buffer_before_kg, abs=1e-15)
    transitions = {
        transition.name: transition
        for transition in sim.atom_ledger.transitions
        if transition.name in {
            "evaporate_Ti",
            "evaporate_TiO",
            "evaporate_TiO2_gas",
        }
    }
    assert set(transitions) == {
        "evaporate_Ti",
        "evaporate_TiO",
        "evaporate_TiO2_gas",
    }
    ti_terms = sim._evaporative_redox_source_terms_from_transition(
        transitions["evaporate_Ti"]
    )
    tio_terms = sim._evaporative_redox_source_terms_from_transition(
        transitions["evaporate_TiO"]
    )
    tio2_terms = sim._evaporative_redox_source_terms_from_transition(
        transitions["evaporate_TiO2_gas"]
    )
    assert ti_terms == {}
    assert tio_terms == {}
    assert tio2_terms == {}
    assert abs(sim._make_snapshot().mass_balance_error_pct) <= 5e-12


def test_titanium_evaporation_caps_to_near_exhausted_live_parent(
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    initial_parent_kg = sim.atom_ledger.kg_by_account(
        "process.cleaned_melt"
    )["TiO2"]
    tio2_data = _species_data(sim, "TiO2_gas")
    tio2_stoich = sim._evaporation_stoich("TiO2_gas", tio2_data)
    first_rate = (
        initial_parent_kg * (1.0 - 1.0e-6)
        / tio2_stoich["oxide_per_product_kg"]
    )
    _credited, first_transition = sim._credit_evaporation_transition(
        "TiO2_gas",
        first_rate,
        first_rate,
        tio2_data,
        return_transition=True,
    )
    assert first_transition is not None

    parent_after_kg = sim.atom_ledger.kg_by_account(
        "process.cleaned_melt"
    )["TiO2"]
    assert 1.0e-12 < parent_after_kg < initial_parent_kg * 2.0e-6
    tio_data = _species_data(sim, "TiO")
    tio_stoich = sim._evaporation_stoich("TiO", tio_data)
    requested_rate = (
        8.0 * parent_after_kg / tio_stoich["oxide_per_product_kg"]
    )
    route_result = replace(
        CondensationRouteResult(),
        remaining_by_species={"TiO": requested_rate},
    )
    parent_formula = resolve_species_formula(
        "TiO2", sim.species_formula_registry
    )
    parent_molar_mass = parent_formula.molar_mass_kg_per_mol()
    parent_formula_origin_book = sim.atom_ledger.origin_atom_moles_by_account()[
        "process.cleaned_melt"
    ]
    parent_origin_cap_mol = min(
        math.fsum(parent_formula_origin_book.get(element, {}).values())
        / float(atoms_per_parent)
        for element, atoms_per_parent in parent_formula.elements.items()
    )

    outcome = sim._route_evaporated_species_to_condensation(
        route_result,
        "TiO",
        requested_rate,
        apply_evaporative_redox_source_terms=False,
    )

    transition = outcome["evaporation_transition"]
    assert transition is not None
    parent_debit_mol = transition.debits[0].species_moles_for(
        sim.species_formula_registry
    )["TiO2"]
    parent_before_mol = parent_after_kg / parent_molar_mass
    parent_after_mol = sim.atom_ledger.mol_by_account(
        "process.cleaned_melt"
    )["TiO2"]
    committed_rate = float(outcome["committed_rate_kg_hr"])
    diagnostic = sim._last_evaporation_flux_diagnostic[
        "parent_oxide_limited_vapor"
    ]["TiO"]
    # Premise: the requested TiO rate was computed before the near-exhausted
    # same-hour parent inventory was read. Algebra: parent debit is
    # rate[kg product/h] * kg-parent/kg-product / kg-parent-per-mol, and must
    # not exceed live parent mol or the tighter per-element origin cap; the
    # withheld kg/h is requested-committed. Limit: one-hour extent, no later
    # parent draw and no unresolved atoms in this constructed input.
    assert parent_debit_mol <= parent_before_mol
    assert parent_debit_mol <= parent_origin_cap_mol
    assert parent_after_mol >= 0.0
    assert committed_rate < requested_rate
    assert outcome["withheld_rate_kg_hr"] == pytest.approx(
        requested_rate - committed_rate, rel=1.0e-12, abs=1.0e-18
    )
    assert diagnostic["rate_kg_hr"] == pytest.approx(
        requested_rate - committed_rate, rel=1.0e-12, abs=1.0e-18
    )
    assert diagnostic["predicted_rate_kg_hr"] == pytest.approx(
        requested_rate, rel=1.0e-12, abs=1.0e-18
    )
    assert diagnostic["committed_rate_kg_hr"] == pytest.approx(
        committed_rate, rel=1.0e-12, abs=1.0e-18
    )
    assert abs(sim._make_snapshot().mass_balance_error_pct) <= 5.0e-12


def test_depletion_output_ignores_tier_one_phase_context_fields(
    vapor_pressure_data, feedstocks_data, setpoints_data, monkeypatch,
):
    baseline = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    migrated = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    flux = _flux({"Na": 0.01})
    expected = baseline._apply_analytic_evaporation_depletion(flux)

    monkeypatch.setattr(
        phase_context_module,
        "PhaseContext",
        lambda *args, **kwargs: {
            "Na2O": {
                "liquid_fraction": 0.0,
                "activity_basis": "forbidden_tier_one_value",
                "provenance": {"selected_tier": "grind_cache_assemblage"},
            }
        },
    )
    actual = migrated._apply_analytic_evaporation_depletion(_flux({"Na": 0.01}))

    assert actual.species_kg_hr == expected.species_kg_hr
    assert actual.total_kg_hr == expected.total_kg_hr


def test_o2_consuming_vapors_share_overhead_o2_reactant(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    available_o2_kg = 0.001
    sim.atom_ledger.load_external(
        "process.overhead_gas", {"O2": available_o2_kg},
        source="test O2 reactant",
        material_origin="feedstock",
    )
    stoich = sim._evaporation_stoich("CrO2", _species_data(sim, "CrO2"))
    available_cr2o3_kg = sim.atom_ledger.kg_by_account(
        "process.cleaned_melt"
    )["Cr2O3"]
    raw_rate = 3.0 * available_cr2o3_kg / stoich["oxide_per_product_kg"]

    parent_smoothed = sim._apply_analytic_evaporation_depletion(
        _flux({"CrO2": raw_rate})
    )
    required_o2_kg = parent_smoothed.species_kg_hr["CrO2"] * abs(
        stoich["O2_per_product_kg"])
    parent_only_product_kg = (
        available_cr2o3_kg
        * (-math.expm1(-3.0))
        / stoich["oxide_per_product_kg"]
    )
    parent_only_o2_draw_kg = parent_only_product_kg * abs(
        stoich["O2_per_product_kg"])
    expected_fraction = max(
        0.0,
        min(
            math.nextafter(1.0, 0.0),
            -math.expm1(-(parent_only_o2_draw_kg / available_o2_kg)),
        ),
    )
    expected_o2_draw_kg = available_o2_kg * expected_fraction

    assert required_o2_kg <= available_o2_kg
    assert required_o2_kg < parent_only_o2_draw_kg
    assert required_o2_kg == pytest.approx(expected_o2_draw_kg, rel=1e-12)


def test_same_hour_o2_producer_funds_consuming_vapor_before_ledger_commit(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.start_campaign(CampaignPhase.C2A)
    assert sim.atom_ledger.kg_by_account("process.overhead_gas").get(
        "O2", 0.0
    ) == 0.0
    producer = "TiO"
    consumer = "CrO2"
    stoich = {
        species: sim._evaporation_stoich(
            species, _species_data(sim, species)
        )
        for species in (producer, consumer)
    }
    assert stoich[producer]["O2_per_product_kg"] > 0.0
    assert stoich[consumer]["O2_per_product_kg"] < 0.0
    raw_rates = {consumer: 1e-3, producer: 1e-3}

    # Premise: TiO releases 0.5 mol O2/mol TiO, while CrO2 consumes 0.25
    # mol O2/mol CrO2. At these equal kg/h rates the TiO coproduct exceeds
    # the CrO2 demand. Algebra: sum(rate_i * O2_per_product_i) is kg O2/h;
    # the parent-depleted source credits fund the consumer in the same tick.
    # Unit check: kg vapor/h * kg O2/kg vapor = kg O2/h. Without a starting
    # overhead O2 stock, a remaining positive CrO2 rate proves that the
    # same-hour producer was included; no source leaves CrO2 at exact zero.
    smoothed = sim._apply_analytic_evaporation_depletion(_flux(raw_rates))
    assert smoothed.species_kg_hr[producer] > 0.0
    assert smoothed.species_kg_hr[consumer] > 0.0
    net_o2_kg_hr = sum(
        smoothed.species_kg_hr[species]
        * stoich[species]["O2_per_product_kg"]
        for species in (producer, consumer)
    )
    assert net_o2_kg_hr > 0.0

    sim._configure_condensation_operating_conditions(smoothed)
    sim._route_to_condensation(smoothed)
    sim._update_melt_composition(smoothed)
    evaporation_order = [
        transition.name
        for transition in sim.atom_ledger.transitions
        if transition.name in {"evaporate_TiO", "evaporate_CrO2"}
    ]
    assert evaporation_order == ["evaporate_TiO", "evaporate_CrO2"]
    assert sim.atom_ledger.kg_by_account("process.overhead_gas").get(
        "O2", 0.0
    ) > 0.0
    assert abs(sim._make_snapshot().mass_balance_error_pct) <= 5e-12


def test_representative_c2a_parent_pool_depletes_as_tail_not_dump(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.start_campaign(CampaignPhase.C2A)
    sim.melt.temperature_C = 1400.0
    sp_data = _species_data(sim, "SiO")
    stoich = sim._evaporation_stoich("SiO", sp_data)
    available_sio2_kg = sim.atom_ledger.kg_by_account(
        "process.cleaned_melt"
    )["SiO2"]
    raw_rate = 1.5 * available_sio2_kg / stoich["oxide_per_product_kg"]
    effective_rates = []
    mass_balance = []

    for _ in range(2):
        smoothed = sim._apply_analytic_evaporation_depletion(
            _flux({"SiO": raw_rate})
        )
        effective_rates.append(smoothed.species_kg_hr.get("SiO", 0.0))
        sim._configure_condensation_operating_conditions(smoothed)
        sim._route_to_condensation(smoothed)
        sim._update_melt_composition(smoothed)
        mass_balance.append(abs(sim._make_snapshot().mass_balance_error_pct))

    assert effective_rates[0] > effective_rates[1] > 1e-12
    assert effective_rates[0] / effective_rates[1] < 10.0
    assert max(mass_balance) <= 5e-12
