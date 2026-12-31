import math
import sys
import types

import pytest

import simulator.evaporation as evaporation_module
from simulator.accounting import AccountingError, MaterialLot
from simulator.campaigns import C2A_STAGED_PN2_SWEEP_MIN_MBAR
from simulator.condensation import CondensationRouteResult, GAS_CONSTANT_J_MOL_K
from simulator.core import PyrolysisSimulator
from simulator.melt_backend.base import InternalAnalyticalBackend
from simulator.physical_constants import PA_PER_BAR
from simulator.state import (
    Atmosphere,
    CampaignPhase,
    EvaporationFlux,
    GAS_CONSTANT,
    MOLAR_MASS,
    PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS,
)
from simulator.vapour_rail.batch import (
    FluxEligible,
    PressureValue,
    VapourAnswer,
    VapourBatch,
)


def _install_passthrough_vapour_batch(sim):
    """Test seam: carry the independently supplied equilibrium Pa in answers."""

    sim._last_vapour_batch_resolve_error = {}
    for group_name in ("metals", "oxide_vapors"):
        for species_data in sim.vapor_pressures.get(group_name, {}).values():
            species_data.setdefault("evaporation_alpha", {"value": 1.0})

    def _resolve(equilibrium, *, temperature_K, effective_pressure_source):
        del temperature_K
        channels = {
            species_id: VapourAnswer(
                species_id=species_id,
                pressure=PressureValue(pa=float(pressure_pa)),
                selected_runtime_pressure=PressureValue(pa=float(pressure_pa)),
                flux=FluxEligible(alpha_ref=f"alpha:{species_id}"),
                source_label="test_passthrough",
                formula_id=species_id,
                source_account="process.cleaned_melt",
                solve_group_id=f"test:{species_id}",
                state_fingerprint="state:test",
                validation_status="pending_validation",
            )
            for species_id, pressure_pa in equilibrium.vapor_pressures_Pa.items()
        }
        batch = VapourBatch(
            requested_species_ids=frozenset(channels),
            channels_by_species=channels,
            flux_active_species_ids=frozenset(channels),
        )
        assert batch.flux_active_species_ids == effective_pressure_source.species_ids
        return batch

    sim._resolve_evaporation_vapour_batch = _resolve
    return sim


def _disable_test_surface_gas_film(sim):
    series = sim.setpoints.setdefault("chemistry_kernel", {}).setdefault(
        "evaporation_series_resistance", {}
    )
    series["gas_resistance_enabled"] = False


def _gas_train_sim(mass_kg=100.0):
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        {"campaigns": {}},
        {"oxide": {"label": "Oxide", "composition_wt_pct": {"FeO": 100.0}}},
        {
            "metals": {
                "Fe": {
                    "parent_oxide": "FeO",
                },
            },
            "oxide_vapors": {},
        },
    )
    sim.load_batch("oxide", mass_kg=mass_kg)
    return sim


def test_carrier_balance_zero_pressure_zero_flow_uses_closed_limit():
    sim = _gas_train_sim()
    record = {
        "species": "Na",
        "r_interface": 1.0,
        "r_melt": 0.0,
        "r_gas": 0.0,
        "molar_mass_kg_mol": MOLAR_MASS["Na"] / 1000.0,
        "p_eq_ref_Pa": 1.0,
        "p_o2_exponent": 0.0,
        "p_o2_ref_Pa": 1.0,
        "nu_o2": 0.0,
    }
    solve_args = {
        "records": [record],
        "oxygen_partial_Pa": 0.0,
        "area_m2": 1.0,
        "reference_film_pressure_Pa": 1.0,
    }

    closed_flows, _, closed_terms = (
        sim.overhead_model._carrier_flows_at_denominator(
            denominator_mol_s=0.0,
            total_pressure_Pa=0.0,
            **solve_args,
        )
    )
    assert closed_flows["Na"] == 0.0
    assert closed_terms["Na"]["q_mol_s"] == 0.0
    assert closed_terms["Na"]["C_mol_s_Pa"] is None

    vacuum_flows, _, vacuum_terms = (
        sim.overhead_model._carrier_flows_at_denominator(
            denominator_mol_s=1.0,
            total_pressure_Pa=0.0,
            **solve_args,
        )
    )
    assert vacuum_flows["Na"] == pytest.approx(
        vacuum_terms["Na"]["K_mol_s_Pa"]
    )
    assert math.isinf(vacuum_terms["Na"]["C_mol_s_Pa"])


def test_carrier_transform_withhold_keeps_positive_solved_rate():
    sim = _sio_train_sim()
    record = {
        "species": "SiO",
        "r_interface": 1.0,
        "r_melt": 0.0,
        "r_gas": 0.0,
        "molar_mass_kg_mol": MOLAR_MASS["SiO"] / 1000.0,
        "p_eq_ref_Pa": 1.0,
        "p_o2_exponent": 0.0,
        "p_o2_ref_Pa": 1.0,
        "nu_o2": 0.5,
    }

    flows, _oxygen_flow, terms = sim.overhead_model._carrier_flows_at_denominator(
        [record],
        denominator_mol_s=1.0,
        total_pressure_Pa=10.0,
        oxygen_partial_Pa=0.0,
        area_m2=1.0,
        reference_film_pressure_Pa=1.0,
        flow_transform=lambda _raw: {},
    )

    # Premise: the carrier law solves a positive SiO q, then this inventory
    # transform omits it. Algebra: q=K*P_eq*S/(S+K*P)>0; keep q and its
    # equivalent q*M*3600 rate beside the committed zero. Units are mol/s
    # and kg/h. Limit: the withhold row is emitted only for positive solved
    # flow whose transformed commitment is zero.
    assert flows == {}
    term = terms["SiO"]
    expected_q_mol_s = (
        term["K_mol_s_Pa"]
        * term["P_eq_Pa"]
        * (term["C_mol_s_Pa"] * 10.0)
        / (
            term["C_mol_s_Pa"] * 10.0
            + term["K_mol_s_Pa"] * 10.0
        )
    )
    assert term["q_mol_s"] == pytest.approx(expected_q_mol_s)
    assert terms["SiO"]["q_after_inventory_mol_s"] == 0.0
    assert terms["SiO"]["inventory_transform_withhold_rate_mol_s"] == (
        pytest.approx(terms["SiO"]["q_mol_s"])
    )
    assert terms["SiO"]["inventory_transform_withhold_rate_kg_hr"] == (
        pytest.approx(
            terms["SiO"]["q_mol_s"]
            * record["molar_mass_kg_mol"]
            * 3600.0
        )
    )


def _sio_train_sim():
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        {"campaigns": {}},
        {"silica": {"label": "Silica", "composition_wt_pct": {"SiO2": 100.0}}},
        {
            "metals": {},
            "oxide_vapors": {
                "SiO": {
                    "parent_oxide": "SiO2",
                    "stoich_oxide_per_vapor": (
                        MOLAR_MASS["SiO2"] / MOLAR_MASS["SiO"]),
                    "stoich_O2_per_vapor": (
                        0.5 * MOLAR_MASS["O2"] / MOLAR_MASS["SiO"]),
                    "condensation_products_mol_per_mol_vapor": {
                        "Si": 0.5,
                        "SiO2": 0.5,
                    },
                },
            },
        },
    )
    sim.load_batch("silica", mass_kg=1000.0)
    return sim


def _sio_o2_kg(sio_kg):
    return sio_kg * 0.5 * MOLAR_MASS["O2"] / MOLAR_MASS["SiO"]


def _cro2_train_sim():
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    cr2o3_mw = MOLAR_MASS["Cr2O3"]
    cro2_mw = MOLAR_MASS["CrO2"]
    o2_mw = MOLAR_MASS["O2"]
    sim = PyrolysisSimulator(
        backend,
        {"campaigns": {}},
        {"chromia": {"label": "Chromia", "composition_wt_pct": {"Cr2O3": 100.0}}},
        {
            "metals": {},
            "oxide_vapors": {
                "CrO2": {
                    "formula": "CrO2",
                    "molar_mass_g_mol": cro2_mw * 1000.0,
                    "parent_oxide": "Cr2O3",
                    "fit_target": "pure_component_psat",
                    "condensation_T_C_at_1mbar": 1800.0,
                    "antoine": {"A": 10.0, "B": 20000.0, "C": 0.0},
                    "valid_range_K": [1500.0, 2200.0],
                    "stoich_oxide_per_vapor": 0.5 * cr2o3_mw / cro2_mw,
                    "stoich_O2_per_vapor": -0.25 * o2_mw / cro2_mw,
                    "condensation_products_mol_per_mol_vapor": {
                        "Cr2O3": 0.5,
                        "O2": 0.25,
                    },
                    "condensation_product_accounts": {
                        "Cr2O3": "terminal.chromium_condensed_oxide_stored",
                        "O2": "process.overhead_gas",
                    },
                },
            },
        },
    )
    sim.load_batch("chromia", mass_kg=1000.0)
    sim.condensation_model.condensation_temperatures_C["CrO2"] = 1800.0
    return sim


def test_analytic_oxygen_withhold_publishes_predicted_vapour_rate():
    sim = _cro2_train_sim()
    sim._last_evaporation_flux_diagnostic = None
    requested = EvaporationFlux(
        species_kg_hr={"CrO2": 0.1},
        total_kg_hr=0.1,
    )
    requested.update_totals()

    depleted = sim._apply_analytic_evaporation_depletion(requested)

    # Premise: CrO2 evaporation consumes overhead O2, and this simulator has
    # no O2 in that account. Algebra: its positive pre-withhold rate has a
    # positive O2 demand, so the committed rate is zero while the diagnostic
    # retains the predicted kg/h. Units are kg product/h and kg O2/h. Limit:
    # at zero O2 no part of the consuming transition is committed.
    assert depleted.species_kg_hr == {}
    oxygen_flag = sim._last_evaporation_flux_diagnostic[
        "oxygen_limited_vapor"
    ]["CrO2"]
    assert oxygen_flag["rate_kg_hr"] > 0.0
    assert oxygen_flag["oxygen_demand_kg_hr"] > 0.0
    assert oxygen_flag["available_oxygen_kg"] == 0.0
    assert sim._last_evaporation_flux_diagnostic[
        "analytic_evaporation_depletion_notices"
    ][0]["withheld_rates_kg_hr"]["CrO2"] == pytest.approx(
        oxygen_flag["rate_kg_hr"]
    )


def test_partial_oxygen_withhold_publishes_pre_scale_rate(monkeypatch):
    sim = _cro2_train_sim()
    sim._last_evaporation_flux_diagnostic = None
    # This synthetic O2/product ratio exercises the debit-floor branch: the
    # current catalog's consuming ratios are too small to bring the admitted
    # product below 1e-12 kg/h while the O2 inventory stays above 1e-12 kg.
    monkeypatch.setattr(
        sim,
        "_evaporation_stoich",
        lambda _species, _data: {
            "parent_oxide": "Cr2O3",
            "oxide_per_product_kg": 1.0,
            "O2_per_product_kg": -2.0,
            "oxygen_destination": "process.overhead_gas",
        },
    )
    o2_inventory_kg = 1.1e-12
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": o2_inventory_kg / (MOLAR_MASS["O2"] / 1000.0)},
        source="test partial oxygen inventory",
        material_origin="feedstock",
    )
    requested = EvaporationFlux(
        species_kg_hr={"CrO2": 1.0},
        total_kg_hr=1.0,
    )
    requested.update_totals()
    parent_stock_kg = sim.atom_ledger.kg_by_account(
        "process.cleaned_melt"
    )["Cr2O3"]
    parent_depletion_rate_per_hr = 1.0 / parent_stock_kg
    parent_mean_rate_factor = -math.expm1(
        -parent_depletion_rate_per_hr
    ) / parent_depletion_rate_per_hr

    depleted = sim._apply_analytic_evaporation_depletion(requested)

    # Premise: the 1 kg/h predicted product rate needs 2 kg O2/kg product,
    # while only 1.1e-12 kg O2 is available. Algebra: the allowed product is
    # about 1.1e-12/2 = 5.5e-13 kg/h, below the 1e-12 kg/h debit floor; the
    # Parent depletion runs first: k = 1 kg/h / 1000 kg = 1e-3 h^-1,
    # then the one-hour mean rate is raw * (1-exp(-k))/k. Units are h^-1
    # inside the exponential and kg/h outside. Oxygen scaling withholds this
    # post-parent positive rate. Limit: the synthetic O2 ratio isolates the
    # debit floor and changes no committed transition.
    assert depleted.species_kg_hr == {}
    diagnostic = sim._last_evaporation_flux_diagnostic
    oxygen_flag = diagnostic["oxygen_limited_vapor"]["CrO2"]
    notice = diagnostic["analytic_evaporation_depletion_notices"][0]
    assert oxygen_flag["available_oxygen_kg"] > 1.0e-12
    assert oxygen_flag["rate_kg_hr"] == pytest.approx(
        parent_mean_rate_factor, rel=1.0e-12
    )
    assert oxygen_flag["rate_kg_hr"] == pytest.approx(
        notice["withheld_rates_kg_hr"]["CrO2"]
    )
    assert notice["withheld_rates_kg_hr"]["CrO2"] == pytest.approx(
        parent_mean_rate_factor, rel=1.0e-12
    )

    # Premise: the direct caller applies parent depletion before the O2 cap.
    # Algebra: raw 1 kg/h over 1000 kg parent gives k=0.001 h^-1 and a
    # one-hour mean rate of raw*(-expm1(-k)/k)=0.9995001666 kg/h; oxygen
    # scaling withholds that rate before it is committed. Units: k is h^-1
    # and the published rate is kg/h. Limit: the value is pre-O2-scale, not
    # pre-parent-depletion; the synthetic ratio isolates this ordering.
    sim._last_evaporation_flux_diagnostic = None
    direct = (
        evaporation_module.EvaporationMixin._analytic_evaporation_depletion_rates(
            sim,
            {"CrO2": 1.0},
            dt_hr=1.0,
            phase_scalar=1.0,
            cleaned_melt_kg=sim.atom_ledger.kg_by_account(
                "process.cleaned_melt"
            ),
            available_o2_kg=o2_inventory_kg,
        )
    )
    assert direct == {}
    direct_flag = sim._last_evaporation_flux_diagnostic[
        "oxygen_limited_vapor"
    ]["CrO2"]
    assert direct_flag["rate_kg_hr"] == pytest.approx(
        parent_mean_rate_factor, rel=1.0e-12
    )


def test_empty_parent_withhold_publishes_predicted_rate(monkeypatch):
    sim = _cro2_train_sim()
    sim._last_evaporation_flux_diagnostic = None
    original_kg_by_account = sim.atom_ledger.kg_by_account

    def _empty_cleaned_melt(account=None):
        if account == "process.cleaned_melt":
            return {}
        return original_kg_by_account(account)

    monkeypatch.setattr(sim.atom_ledger, "kg_by_account", _empty_cleaned_melt)
    requested = EvaporationFlux(
        species_kg_hr={"CrO2": 0.1},
        total_kg_hr=0.1,
    )
    requested.update_totals()

    depleted = sim._apply_analytic_evaporation_depletion(requested)

    # Premise: the parent group predicts positive CrO2 but has zero Cr2O3
    # inventory. Algebra: requested parent draw is product rate times the
    # dimensionless oxide/product ratio; with no parent, the committed rate
    # is zero and the typed parent limiter must retain 0.1 kg/h. Units are
    # kg/h product and kg parent for a one-hour interval. Limit: no debit is
    # created from the empty account.
    assert depleted.species_kg_hr == {}
    parent_flag = sim._last_evaporation_flux_diagnostic[
        "parent_oxide_limited_vapor"
    ]["CrO2"]
    assert parent_flag["rate_kg_hr"] == pytest.approx(0.1)
    assert parent_flag["parent_oxide"] == "Cr2O3"
    assert parent_flag["available_parent_kg"] == 0.0
    notice = sim._last_evaporation_flux_diagnostic[
        "analytic_evaporation_depletion_notices"
    ][0]
    assert notice["withheld_rates_kg_hr"]["CrO2"] == pytest.approx(0.1)

    # Premise: this direct call uses the same zero-parent input and predicted
    # 0.1 kg/h rate. Algebra: the empty-parent branch returns a zero debit but
    # records the predicted rate. Units are product kg/h and parent kg for a
    # one-hour interval. Limit: no inventory notice list is available here.
    sim._last_evaporation_flux_diagnostic = None
    direct = (
        evaporation_module.EvaporationMixin._analytic_evaporation_depletion_rates(
            sim,
            {"CrO2": 0.1},
            dt_hr=1.0,
            phase_scalar=1.0,
            cleaned_melt_kg={},
            available_o2_kg=0.0,
        )
    )
    assert direct == {}
    assert sim._last_evaporation_flux_diagnostic[
        "parent_oxide_limited_vapor"
    ]["CrO2"]["rate_kg_hr"] == pytest.approx(0.1)


def test_production_router_flags_drained_parent_rate(monkeypatch):
    sim = _cro2_train_sim()
    sim._last_evaporation_flux_diagnostic = None
    original_kg_by_account = sim.atom_ledger.kg_by_account

    def _empty_cleaned_melt(account=None):
        if account == "process.cleaned_melt":
            return {}
        return original_kg_by_account(account)

    monkeypatch.setattr(sim.atom_ledger, "kg_by_account", _empty_cleaned_melt)
    route_result = CondensationRouteResult(
        remaining_by_species={"CrO2": 0.1},
        condensed_by_stage_species={},
    )

    result = sim._route_evaporated_species_to_condensation(
        route_result, "CrO2", 0.1
    )

    # Premise: the production router receives a positive CrO2 prediction but
    # its Cr2O3 parent is drained. Algebra: requested parent is 0.1 kg/h times
    # the stoichiometric kg Cr2O3/kg CrO2; the router must withhold the vapor
    # and retain 0.1 kg/h in the typed parent bucket. Units are parent kg and
    # product kg/h. Limit: this branch commits no transition but returns a
    # typed zero-commit/predicted-withhold pair to its caller.
    assert result["committed_rate_kg_hr"] == 0.0
    assert result["withheld_rate_kg_hr"] == pytest.approx(
        0.1, rel=0.0, abs=1.0e-15
    )
    assert result["evaporation_transition"] is None
    flag = sim._last_evaporation_flux_diagnostic[
        "parent_oxide_limited_vapor"
    ]["CrO2"]
    assert flag["rate_kg_hr"] == pytest.approx(0.1)
    assert flag["parent_oxide"] == "Cr2O3"
    assert flag["available_parent_kg"] == 0.0


def test_dust_parent_withhold_publishes_pre_scale_rate(monkeypatch):
    sim = _cro2_train_sim()
    sim._last_evaporation_flux_diagnostic = None
    original_kg_by_account = sim.atom_ledger.kg_by_account

    def _dust_cleaned_melt(account=None):
        if account == "process.cleaned_melt":
            return {"Cr2O3": 5.0e-13}
        return original_kg_by_account(account)

    monkeypatch.setattr(sim.atom_ledger, "kg_by_account", _dust_cleaned_melt)
    requested = EvaporationFlux(
        species_kg_hr={"CrO2": 0.1},
        total_kg_hr=0.1,
    )
    requested.update_totals()

    depleted = sim._apply_analytic_evaporation_depletion(requested)

    # Premise: positive dust parent stock is below the 1e-12 kg debit floor.
    # Algebra: first-order depletion leaves a positive product estimate, but
    # the parent group cannot commit; retain the original 0.1 kg/h prediction
    # in withheld_rates_kg_hr. Units are kg parent and kg product/h. Limit:
    # neither the raw prediction nor the subfloor estimate becomes a debit.
    assert 0.0 < 5.0e-13 <= 1.0e-12
    assert depleted.species_kg_hr == {}
    notice = sim._last_evaporation_flux_diagnostic[
        "analytic_evaporation_depletion_notices"
    ][0]
    assert notice["limiter"] == "parent_oxide"
    assert notice["available_kg"] == pytest.approx(5.0e-13)
    assert notice["withheld_rates_kg_hr"]["CrO2"] == pytest.approx(0.1)
    flag = sim._last_evaporation_flux_diagnostic[
        "parent_oxide_limited_vapor"
    ]["CrO2"]
    assert flag["rate_kg_hr"] == pytest.approx(0.1)


def test_transition_withhold_on_empty_parent_flags_predicted_rate(monkeypatch):
    sim = _cro2_train_sim()
    sim._last_evaporation_flux_diagnostic = None
    original_kg_by_account = sim.atom_ledger.kg_by_account

    def _empty_cleaned_melt(account=None):
        if account == "process.cleaned_melt":
            return {}
        return original_kg_by_account(account)

    monkeypatch.setattr(sim.atom_ledger, "kg_by_account", _empty_cleaned_melt)
    rate_kg_hr = 0.1
    sp_data = sim.vapor_pressures["oxide_vapors"]["CrO2"]
    stoich = sim._evaporation_stoich("CrO2", sp_data)
    requested_parent_kg = rate_kg_hr * float(stoich["oxide_per_product_kg"])
    transitions_before = len(sim.atom_ledger.transitions)

    credited, transition = sim._credit_evaporation_transition(
        "CrO2",
        rate_kg_hr,
        rate_kg_hr,
        sp_data,
        return_transition=True,
    )

    # Premise: requested_parent_kg is above the ledger floor but available
    # parent stock is zero. Algebra: the transition cannot book the predicted
    # product, so the typed flag keeps its positive kg/h rate. Units are kg
    # parent per one-hour tick and kg product/h. Limit: no transition is
    # committed while the parent's stock is subfloor.
    assert requested_parent_kg > 1.0e-12
    assert credited == 0.0 and transition is None
    assert len(sim.atom_ledger.transitions) == transitions_before
    parent_flag = sim._last_evaporation_flux_diagnostic[
        "parent_oxide_limited_vapor"
    ]["CrO2"]
    assert parent_flag["rate_kg_hr"] == pytest.approx(rate_kg_hr)
    assert parent_flag["available_parent_kg"] <= 1.0e-12
    assert parent_flag["requested_parent_kg"] == pytest.approx(
        requested_parent_kg
    )


def test_coupled_leg_withhold_creates_missing_flux_diagnostic():
    sim = _sio_train_sim()
    sim._last_evaporation_flux_diagnostic = None
    rate_kg_hr = 2.0e-12
    sio_data = sim.vapor_pressures["oxide_vapors"]["SiO"]
    stoich = sim._evaporation_stoich("SiO", sio_data)
    oxygen_leg_kg = rate_kg_hr * float(stoich["O2_per_product_kg"])

    credited, transition = sim._credit_evaporation_transition(
        "SiO",
        rate_kg_hr,
        rate_kg_hr,
        sio_data,
        return_transition=True,
    )

    # Premise: product and parent legs exceed the 1e-12 kg debit floor, but
    # the SiO oxygen coproduct does not. Algebra: 2e-12 kg/h times the
    # stoichiometric kg O2/kg SiO is a positive <=1e-12 kg one-hour leg.
    # Units are kg/h times kg/kg times h = kg. Limit: the provider withholds
    # the whole transition, and the typed flag retains its predicted rate.
    assert transition is None
    assert credited == 0.0
    floor_flag = sim._last_evaporation_flux_diagnostic[
        "coupled_stoichiometric_leg_floor"
    ]["SiO"]
    assert floor_flag["rate_kg_hr"] == pytest.approx(rate_kg_hr)
    assert floor_flag["subfloor_legs_kg"]["oxygen_coproduct"] == pytest.approx(
        oxygen_leg_kg
    )
    assert 0.0 < oxygen_leg_kg <= 1.0e-12


def _bypass_analytic_depletion(sim):
    sim._apply_analytic_evaporation_depletion = lambda flux: flux
    sim.campaign_mgr.check_endpoint = lambda *args, **kwargs: False


def test_overhead_model_does_not_recompute_provider_partition():
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        {"campaigns": {}},
        {"oxide": {"label": "Oxide", "composition_wt_pct": {"SiO2": 100.0}}},
        {"metals": {}, "oxide_vapors": {}},
    )
    sim.load_batch("oxide")
    flux = EvaporationFlux(species_kg_hr={"SiO": 100.0}, total_kg_hr=100.0)
    overhead = sim.overhead_model.update(
        flux,
        sim.melt,
        sim.train,
        actual_O2_kg_hr=2.0,
    )

    assert overhead.O2_vented_kg_hr == 0.0
    assert overhead.turbine_flow_kg_hr == 0.0
    assert overhead.melt_offgas_O2_mol_hr == pytest.approx(
        2.0 / (MOLAR_MASS["O2"] / 1000.0)
    )


@pytest.mark.parametrize(
    ("finite_headspace_enabled", "expected_force_drain"),
    [(True, False), (False, True)],
)
def test_provider_partition_projection_tracks_changes_on_both_runtime_paths(
    finite_headspace_enabled,
    expected_force_drain,
):
    sim = _sio_train_sim()
    sim.melt.campaign = CampaignPhase.C2A
    sim._overhead_headspace_config["enabled"] = finite_headspace_enabled
    sim.overhead_model._finite_headspace_enabled = finite_headspace_enabled
    sim._update_temperature = lambda: None
    sim._get_equilibrium = lambda: object()
    sim._calculate_evaporation = lambda equilibrium: EvaporationFlux()
    _bypass_analytic_depletion(sim)
    partitions = iter(((1.0, 2.0), (4.0, 5.0)))
    force_drain_values = []

    def _provider_result(**kwargs):
        force_drain_values.append(bool(kwargs.get("force_drain_all", False)))
        admitted_mol, vented_mol = next(partitions)
        return types.SimpleNamespace(
            diagnostic={
                "bled_o2_mol": admitted_mol + vented_mol,
                "bled_o2_kg": (
                    admitted_mol + vented_mol
                ) * MOLAR_MASS["O2"],
                "melt_o2_bled_mol": admitted_mol + vented_mol,
                "o2_stored_mol": admitted_mol,
                "o2_vented_mol": vented_mol,
                "melt_o2_vented_mol": vented_mol,
                "external_o2_vented_mol": 0.0,
                "o2_admitted_mol": admitted_mol,
                "o2_relieved_mol": vented_mol,
                "o2_held_mol": 0.0,
                "physical_o2_debited_mol": admitted_mol + vented_mol,
            }
        )

    sim._dispatch_overhead_bleed = _provider_result

    sim.step()
    assert sim.overhead.turbine_flow_mol_hr == pytest.approx(1.0)
    assert sim.overhead.O2_vented_mol_hr == pytest.approx(2.0)

    sim.step()
    assert sim.overhead.turbine_flow_mol_hr == pytest.approx(4.0)
    assert sim.overhead.O2_vented_mol_hr == pytest.approx(5.0)
    assert force_drain_values == [expected_force_drain, expected_force_drain]


@pytest.mark.parametrize("finite_headspace_enabled", [True, False])
def test_real_provider_partition_changes_across_two_ticks_on_both_paths(
    finite_headspace_enabled,
    monkeypatch,
):
    # Unlike the synthetic-provider test above, this drives the REAL
    # OVERHEAD_BLEED provider through two full steps on each runtime path
    # and holds the projection mirrors to the per-tick LEDGER deltas — the
    # actual consumer contract — with evaporation that changes between
    # ticks so a stale (previous-tick) projection cannot pass.
    sim = _sio_train_sim()
    sim.melt.campaign = CampaignPhase.C2A
    headspace_config = dict(sim._overhead_headspace_config)
    headspace_config["enabled"] = finite_headspace_enabled
    if finite_headspace_enabled:
        # Premise: the finite-headspace branch computes stock pressure with
        # nRT/V, so enabling it requires a positive configured volume. Use a
        # one-cubic-metre test vessel; pressure units then remain Pa. Limit:
        # the disabled branch needs no volume and keeps its original setup.
        headspace_config["volume_m3"] = 1.0
    sim._configure_overhead_headspace(headspace_config=headspace_config)
    sim._update_temperature = lambda: None
    sim._get_equilibrium = lambda: object()
    fluxes = iter((
        EvaporationFlux(species_kg_hr={"SiO": 100.0}, total_kg_hr=100.0),
        EvaporationFlux(species_kg_hr={"SiO": 40.0}, total_kg_hr=40.0),
    ))
    sim._calculate_evaporation = lambda equilibrium: next(fluxes)
    _bypass_analytic_depletion(sim)
    o2_kg_per_mol = MOLAR_MASS["O2"] / 1000.0
    refreshed_surface_pO2_bar = []
    real_transport_refresh = sim._headspace_transport_pO2_bar_from_ledger

    def _capture_transport_refresh(surface_pO2_bar, **kwargs):
        refreshed_surface_pO2_bar.append(surface_pO2_bar)
        return real_transport_refresh(surface_pO2_bar, **kwargs)

    monkeypatch.setattr(
        sim,
        "_headspace_transport_pO2_bar_from_ledger",
        _capture_transport_refresh,
    )

    def _terminal_o2_mol(account):
        return sim.atom_ledger.kg_by_account(account).get(
            "O2", 0.0
        ) / o2_kg_per_mol

    stored_deltas = []
    for _tick in range(2):
        stored_before = _terminal_o2_mol("terminal.oxygen_melt_offgas_stored")
        vented_before = _terminal_o2_mol(
            "terminal.oxygen_melt_offgas_vented_to_vacuum"
        )

        refreshed_surface_pO2_bar.clear()
        sim.step()
        if finite_headspace_enabled and _tick:
            # The next passive exchange opens with the preceding stock.
            assert refreshed_surface_pO2_bar[0] == pytest.approx(retained / PA_PER_BAR)
        from tests.chemistry.test_condensation_green_pins import (
            deterministic_gate_payload,
        )

        deterministic_gate_payload(sim)

        stored_delta = _terminal_o2_mol(
            "terminal.oxygen_melt_offgas_stored"
        ) - stored_before
        vented_delta = _terminal_o2_mol(
            "terminal.oxygen_melt_offgas_vented_to_vacuum"
        ) - vented_before
        assert sim.overhead.turbine_flow_mol_hr == pytest.approx(stored_delta)
        assert sim.overhead.O2_vented_mol_hr == pytest.approx(vented_delta)
        if finite_headspace_enabled:
            from simulator.overhead import read_hour_wall_oxygen_partial_Pa

            solved = sim._surface_backpressure_partials_Pa["O2"]
            # Wall history predates bleed. Its joint solution remains the
            # hourly reference, while the next opening is nRT/V at V=1 m³.
            history = sim.condensation_model.operating_history[-1]
            diagnostic = sim._surface_backpressure_diagnostic
            assert solved == pytest.approx((416.008420, 166.403368)[_tick])
            _assert_stored_readers(diagnostic, history, solved)
            assert read_hour_wall_oxygen_partial_Pa(sim.melt) == pytest.approx(solved)
            retained = diagnostic["retained_partials_Pa"]["O2"]
            assert sim._overhead_holdup_mol()["O2"] == pytest.approx(
                retained / (GAS_CONSTANT * sim._headspace_temperature_K())
            )
            assert sim.melt.oxygen_reservoir.headspace_ledger_pO2_bar == pytest.approx(
                retained / PA_PER_BAR
            )
        stored_deltas.append(stored_delta)
        assert refreshed_surface_pO2_bar[-1] == pytest.approx(
            sim._surface_backpressure_partials_Pa.get("O2", 0.0)
            / PA_PER_BAR
        )

    assert stored_deltas[0] > 0.0
    assert all(delta > 0.0 for delta in stored_deltas)


def test_turbine_utilization_is_demand_over_capacity_and_flags_overload():
    # Consumer contract (state.OverheadGas.turbine_utilization_pct, read by
    # the Loop-3b >120% ramp throttle): utilization exceeds 100% exactly
    # when melt-side O2 demand exceeds the cold train's per-tick capacity.
    from simulator.thermal_train import FiniteCapacity

    sim = _sio_train_sim()
    sio_kg = 100.0
    flux = EvaporationFlux(species_kg_hr={"SiO": sio_kg}, total_kg_hr=sio_kg)
    sim._route_to_condensation(flux)

    # Default posture (NoColdTrain) mirrors the legacy no-turbine-spec
    # branch: utilization pinned at 0.0, no overload flag.
    result = sim._dispatch_overhead_bleed(force_drain_all=True)
    sim._project_overhead_bleed_partition(result)
    assert sim.overhead.turbine_utilization_pct == 0.0
    assert sim.overhead.turbine_limited is False

    sim = _sio_train_sim()
    sim._route_to_condensation(flux)
    _capacity, cold_train = sim._cold_train_capacity_policy()
    capacity_kg_hr = 1.0e-3
    sim._cold_train_capacity_policy = lambda: (
        FiniteCapacity(capacity_kg_hr),
        cold_train,
    )

    result = sim._dispatch_overhead_bleed(force_drain_all=True)
    sim._project_overhead_bleed_partition(result)

    diagnostic = result.diagnostic
    demand_mol = (
        diagnostic["o2_admitted_mol"]
        + diagnostic.get("o2_accumulated_mol", 0.0)
        + diagnostic["o2_relieved_mol"]
        + diagnostic["o2_held_mol"]
    )
    capacity_mol = capacity_kg_hr / (MOLAR_MASS["O2"] / 1000.0)
    assert demand_mol > capacity_mol
    assert sim.overhead.turbine_limited is True
    assert sim.overhead.turbine_utilization_pct == pytest.approx(
        demand_mol / capacity_mol * 100.0
    )
    assert sim.overhead.turbine_utilization_pct > 100.0


def test_accumulator_absorption_reports_overload_without_turbine_limited():
    # Design semantics pin (owner-ratified cistern cold-battery): while the
    # accumulator absorbs demand beyond per-tick capacity, utilization reads
    # >100% (honest demand-vs-freeze-capacity) but turbine_limited stays
    # False, so the Loop-3b ramp throttle must NOT engage — the cistern's
    # purpose is letting the bake-off run at peak while the cavern buffers.
    # Overflow only lands in relieved/held (=> limited=True) at cavern fill.
    from simulator.thermal_train import FiniteCapacity

    sim = _sio_train_sim()
    sio_kg = 100.0
    flux = EvaporationFlux(species_kg_hr={"SiO": sio_kg}, total_kg_hr=sio_kg)
    sim._route_to_condensation(flux)

    capacity_kg_hr = 1.0e-3
    cold_train = types.SimpleNamespace(
        accumulator_enabled=True,
        # k_relief must be finite-positive (fail-closed provider validation);
        # p_open far above any headspace pO2 keeps relief exactly zero.
        relief={
            "k_relief_kg_hr_Pa": 1.0e-9,
            "p_open_Pa": 1.0e12,
            "vessel_rating_Pa": 1.0e15,
        },
    )
    sim._cold_train_capacity_policy = lambda: (
        FiniteCapacity(capacity_kg_hr),
        cold_train,
    )

    result = sim._dispatch_overhead_bleed(force_drain_all=True)
    sim._project_overhead_bleed_partition(result)

    diagnostic = result.diagnostic
    assert diagnostic["o2_accumulated_mol"] > 0.0
    assert diagnostic["o2_relieved_mol"] == pytest.approx(0.0)
    assert diagnostic["o2_held_mol"] == pytest.approx(0.0)
    assert sim.overhead.turbine_utilization_pct > 100.0
    assert sim.overhead.turbine_limited is False


def test_mre_anode_o2_is_not_turbine_throughput():
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        {"campaigns": {}},
        {"oxide": {"label": "Oxide", "composition_wt_pct": {"SiO2": 100.0}}},
        {"metals": {}, "oxide_vapors": {}},
    )
    sim.load_batch("oxide")
    overhead = sim.overhead_model.update(
        EvaporationFlux(),
        sim.melt,
        sim.train,
        actual_O2_kg_hr=0.0,
        actual_O2_mol_hr=0.0,
        mre_anode_O2_mol_hr=10.0,
    )

    assert overhead.mre_anode_O2_mol_hr == pytest.approx(10.0)
    assert overhead.turbine_flow_kg_hr == pytest.approx(0.0)
    assert overhead.O2_vented_kg_hr == pytest.approx(0.0)


def test_gas_train_o2_routes_through_terminal_ledger_not_stage6():
    # Re-speciation contract: SiO still credits overhead O2; metal O stays internal.
    sim = _sio_train_sim()
    sio_kg = 100.0
    o2_from_sio_kg = _sio_o2_kg(sio_kg)
    flux = EvaporationFlux(species_kg_hr={"SiO": sio_kg}, total_kg_hr=sio_kg)

    sim._route_to_condensation(flux)
    sim._update_melt_composition(flux)

    assert sim.atom_ledger.kg_by_account("process.overhead_gas").get(
        "O2", 0.0
    ) == pytest.approx(o2_from_sio_kg)
    assert sim.atom_ledger.kg_by_account(
        "terminal.oxygen_melt_offgas_stored").get("O2", 0.0) == pytest.approx(0.0)
    assert sim._oxygen_total_kg() == pytest.approx(0.0)
    assert sim.oxygen_cumulative_kg == pytest.approx(0.0)
    assert all("O2" not in stage.collected_kg for stage in sim.train.stages)


def test_force_drain_uses_provider_storage_partition():
    # Re-speciation contract: use SiO to exercise overhead O2 vent routing.
    sim = _sio_train_sim()
    sio_kg = 100.0
    o2_from_sio_kg = _sio_o2_kg(sio_kg)
    flux = EvaporationFlux(species_kg_hr={"SiO": sio_kg}, total_kg_hr=sio_kg)

    sim._route_to_condensation(flux)
    overhead = sim.overhead_model.update(
        flux,
        sim.melt,
        sim.train,
        actual_O2_kg_hr=sim.atom_ledger.kg_by_account(
            "process.overhead_gas").get("O2", 0.0),
    )
    result = sim._dispatch_overhead_bleed(
        force_drain_all=True,
    )
    sim.overhead = overhead
    sim._project_overhead_bleed_partition(result)

    assert overhead.O2_vented_kg_hr == 0.0
    assert sim.atom_ledger.kg_by_account("terminal.oxygen_melt_offgas_stored")[
        "O2"
    ] == pytest.approx(o2_from_sio_kg)
    assert sim.atom_ledger.kg_by_account(
        "terminal.oxygen_melt_offgas_vented_to_vacuum"
    ).get("O2", 0.0) == 0.0
    assert sim._oxygen_total_kg() == pytest.approx(o2_from_sio_kg)
    assert sim.O2_stored_cumulative_kg == pytest.approx(o2_from_sio_kg)
    assert sim.O2_vented_cumulative_kg == 0.0


def test_vent_mirror_excludes_co_present_external_bubbler_oxygen():
    sim = _sio_train_sim()
    sio_kg = 1.0
    flux = EvaporationFlux(species_kg_hr={"SiO": sio_kg}, total_kg_hr=sio_kg)
    sim._route_to_condensation(flux)

    external_o2_mol = 4.0
    # With no finite train the full mixture enters storage. Draining
    # all gas removes all 4 mol reagent O2, with zero mol sent to vacuum
    # regardless of the amount of SiO coproduct in the mixed pool.
    sim.atom_ledger.load_external(
        "process.overhead_gas",
        {"O2": external_o2_mol * MOLAR_MASS["O2"] / 1000.0},
        source="test commanded bubbler inlet",
        material_origin="reagent",
    )

    result = sim._dispatch_overhead_bleed(force_drain_all=True)
    sim._project_overhead_bleed_partition(result)

    assert result.diagnostic["external_o2_bled_mol"] == pytest.approx(
        external_o2_mol
    )
    assert result.diagnostic["external_o2_vented_mol"] == 0.0
    assert result.diagnostic["melt_o2_vented_mol"] == pytest.approx(0.0)
    assert sim.overhead.O2_vented_mol_hr == pytest.approx(0.0)
    assert sim.overhead.O2_vented_kg_hr == pytest.approx(0.0)


def test_step_does_not_double_credit_gas_train_ledger_o2():
    # Re-speciation contract: SiO preserves the overhead O2 source for this invariant.
    sim = _sio_train_sim()
    sio_kg = 100.0
    o2_from_sio_kg = _sio_o2_kg(sio_kg)
    flux = EvaporationFlux(species_kg_hr={"SiO": sio_kg}, total_kg_hr=sio_kg)
    sim.melt.campaign = CampaignPhase.C2A
    sim._update_temperature = lambda: None
    sim._get_equilibrium = lambda: object()
    sim._calculate_evaporation = lambda equilibrium: flux
    _bypass_analytic_depletion(sim)

    sim.step()

    assert sim._oxygen_total_kg() == pytest.approx(o2_from_sio_kg)


def test_step_force_drain_stores_evaporation_o2_under_provider_authority():
    sim = _sio_train_sim()
    sio_kg = 100.0
    o2_from_sio_kg = _sio_o2_kg(sio_kg)
    flux = EvaporationFlux(species_kg_hr={"SiO": sio_kg}, total_kg_hr=sio_kg)
    sim.melt.campaign = CampaignPhase.C2A
    sim._update_temperature = lambda: None
    sim._get_equilibrium = lambda: object()
    sim._calculate_evaporation = lambda equilibrium: flux
    _bypass_analytic_depletion(sim)
    sim.step()

    assert sim.overhead.O2_vented_kg_hr == 0.0
    assert sim.atom_ledger.kg_by_account(
        "terminal.oxygen_melt_offgas_stored")["O2"] == pytest.approx(o2_from_sio_kg)
    assert sim.atom_ledger.kg_by_account(
        "terminal.oxygen_melt_offgas_vented_to_vacuum"
    ).get("O2", 0.0) == 0.0
    assert sim._oxygen_total_kg() == pytest.approx(o2_from_sio_kg)


def test_overhead_o2_not_double_counted_across_ticks():
    # Two consecutive steps with evaporation O2. Tick 1's overhead O2 is
    # left undrained (drain stubbed out), so it carries into tick 2's
    # process.overhead_gas holdup. The turbine/vent decision must be fed
    # the ledger holdup itself -- never holdup max()'d with a per-tick
    # production counter, which would let carried-over O2 read as fresh
    # throughput. The invariant: over tick 2, turbine throughput + vent
    # equals the ledger O2 delta into the terminal accounts.
    # Re-speciation contract: SiO still supplies overhead O2 across ticks.
    sim = _sio_train_sim()
    sio_kg = 100.0
    o2_from_sio_kg = _sio_o2_kg(sio_kg)
    flux = EvaporationFlux(species_kg_hr={"SiO": sio_kg}, total_kg_hr=sio_kg)
    sim.melt.campaign = CampaignPhase.C2A
    sim._update_temperature = lambda: None
    sim._get_equilibrium = lambda: object()
    sim._calculate_evaporation = lambda equilibrium: flux
    _bypass_analytic_depletion(sim)
    def _terminal_o2_kg():
        return sum(
            sim.atom_ledger.kg_by_account(acct).get("O2", 0.0)
            for acct in (
                "terminal.oxygen_stage0_stored",
                "terminal.oxygen_melt_offgas_stored",
                "terminal.oxygen_melt_offgas_vented_to_vacuum",
                "terminal.oxygen_mre_anode_stored",
            )
        )

    # Tick 1: leave the melt/offgas O2 sitting in process.overhead_gas.
    drained = sim._dispatch_overhead_bleed
    sim._dispatch_overhead_bleed = lambda *args, **kwargs: types.SimpleNamespace(
        diagnostic={}
    )
    sim.step()
    sim._dispatch_overhead_bleed = drained

    carried_over_kg = sim.atom_ledger.kg_by_account(
        "process.overhead_gas")["O2"]
    assert carried_over_kg == pytest.approx(o2_from_sio_kg)

    # Capture the O2 quantity the turbine model is actually fed on tick 2,
    # and the ledger holdup that exists at that instant.
    seen = {}
    real_update = sim.overhead_model.update

    def _spy_update(*args, **kwargs):
        seen["fed_kg"] = kwargs["actual_O2_kg_hr"]
        seen["holdup_kg"] = sim._ledger_o2_kg("process.overhead_gas")
        return real_update(*args, **kwargs)

    sim.overhead_model.update = _spy_update

    terminal_before = _terminal_o2_kg()
    sim.step()
    sim.overhead_model.update = real_update

    # The turbine sees exactly the finite ledger holdup -- carried-over O2
    # plus this tick's production -- and nothing else.
    assert seen["fed_kg"] == pytest.approx(seen["holdup_kg"])
    assert seen["fed_kg"] > carried_over_kg  # tick-2 production also present

    # Invariant: throughput + vent over tick 2 equals the ledger O2 delta
    # into terminal accounts (not holdup + per-tick production summed).
    o2_per_mol = MOLAR_MASS["O2"] / 1000.0
    throughput_mol_hr = (
        sim.overhead.turbine_flow_mol_hr + sim.overhead.O2_vented_mol_hr)
    terminal_delta_kg = _terminal_o2_kg() - terminal_before

    assert throughput_mol_hr * o2_per_mol == pytest.approx(terminal_delta_kg)
    assert terminal_delta_kg == pytest.approx(seen["holdup_kg"])
    # Carried-over O2 flowed through exactly once -- not double-counted.
    assert sim.atom_ledger.kg_by_account(
        "process.overhead_gas").get("O2", 0.0) == pytest.approx(0.0)


def _sio_authoritative_carrier():
    return {
        "species_id": "SiO",
        "pressure": {"kind": "value", "pa": 50.0},
        "flux": {"kind": "eligible"},
        "verdict_status": "authoritative",
        "certification_ceiling": "validated_point",
        "validation_status": "validated",
        "is_union_flux_eligible": True,
        "is_flux_active": True,
    }


def _sio_in_domain_train_sim():
    """SiO train with an executable wall-saturation row at Stage-3 T."""

    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sio_antoine = {
        "A": 11.817,
        "B": 18700.0,
        "C": 0.0,
        "valid_range_K": [1200.0, 2000.0],
    }
    sim = PyrolysisSimulator(
        backend,
        {"campaigns": {}},
        {"silica": {"label": "Silica", "composition_wt_pct": {"SiO2": 100.0}}},
        {
            "metals": {},
            "oxide_vapors": {
                "SiO": {
                    "parent_oxide": "SiO2",
                    "molar_mass_g_mol": MOLAR_MASS["SiO"],
                    "fit_target": "pure_component",
                    "antoine": dict(sio_antoine),
                    "pure_component_antoine": dict(sio_antoine),
                    "valid_range_K": [1200.0, 2000.0],
                    "stoich_oxide_per_vapor": (
                        MOLAR_MASS["SiO2"] / MOLAR_MASS["SiO"]
                    ),
                    "stoich_O2_per_vapor": (
                        0.5 * MOLAR_MASS["O2"] / MOLAR_MASS["SiO"]
                    ),
                    "condensation_products_mol_per_mol_vapor": {
                        "Si": 0.5,
                        "SiO2": 0.5,
                    },
                },
            },
        },
    )
    sim.load_batch("silica", mass_kg=1000.0)
    return sim


def test_partial_sio_condensation_keeps_overhead_gas_in_mass_balance():
    sim = _sio_in_domain_train_sim()
    flux = EvaporationFlux(
        species_kg_hr={"SiO": 100.0},
        total_kg_hr=100.0,
        carrier_authority_by_species={"SiO": _sio_authoritative_carrier()},
    )

    sim._route_to_condensation(flux)
    sim._update_melt_composition(flux)
    snapshot = sim._make_snapshot()

    condensed = sim.atom_ledger.kg_by_account("process.condensation_train")
    overhead = sim.atom_ledger.kg_by_account("process.overhead_gas")["SiO"]
    wall_total = sum(
        sum(sim.atom_ledger.kg_by_account(account).values())
        for account in PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS
    )
    stage_totals = sim.train.total_by_species()
    products = sim.product_ledger()
    condensed_total = sum(condensed.values())

    assert overhead > 0.0
    assert "SiO" not in stage_totals
    assert stage_totals["Si"] == pytest.approx(condensed["Si"])
    assert stage_totals["SiO2"] == pytest.approx(condensed["SiO2"])
    assert condensed_total + overhead + wall_total == pytest.approx(100.0)
    assert products["SiO"] == pytest.approx(overhead)
    assert products["Si"] == pytest.approx(condensed["Si"])
    assert products["SiO2"] == pytest.approx(condensed["SiO2"])
    assert snapshot.mass_balance_error_pct == pytest.approx(0.0)


def test_sio_declared_capture_keeps_missing_carrier_status_with_balance_o2():
    """Unavailable saturation predicts capture without inventing certification."""

    sim = _sio_train_sim()
    flux = EvaporationFlux(species_kg_hr={"SiO": 100.0}, total_kg_hr=100.0)

    sim._route_to_condensation(flux)
    sim._update_melt_composition(flux)

    condensed = sim.atom_ledger.kg_by_account("process.condensation_train")
    overhead = sim.atom_ledger.kg_by_account("process.overhead_gas")
    stage_totals = sim.train.total_by_species()
    authority = sim.condensation_model.last_condensation_authority_by_species

    assert condensed["Si"] > 0.0 and condensed["SiO2"] > 0.0
    assert stage_totals["Si"] == pytest.approx(condensed["Si"])
    assert overhead.get("SiO", 0.0) < 100.0
    wall_total = sum(sum(sim.atom_ledger.kg_by_account(account).values())
                     for account in PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS)
    assert sum(condensed.values()) + overhead.get("SiO", 0.0) + wall_total == pytest.approx(100.0)
    assert sim.condensation_model.species_partial_pressures_mbar["O2"] > 0.0
    assert authority["SiO"]["status"] == "missing"
    assert authority["SiO"]["authoritative_for_condensation"] is False


def test_step_drains_uncondensed_overhead_vapor_each_tick():
    sim = _sio_train_sim()
    flux = EvaporationFlux(species_kg_hr={"SiO": 100.0}, total_kg_hr=100.0)
    sim.melt.campaign = CampaignPhase.C2A
    sim._update_temperature = lambda: None
    sim._get_equilibrium = lambda: object()
    sim._calculate_evaporation = lambda equilibrium: flux
    _bypass_analytic_depletion(sim)
    sim.step()
    first_terminal = sim.atom_ledger.kg_by_account(
        "terminal.offgas").get("SiO", 0.0)
    sim.step()

    assert sim.atom_ledger.kg_by_account(
        "process.overhead_gas").get("SiO", 0.0) == pytest.approx(0.0)
    assert sim.atom_ledger.kg_by_account("terminal.offgas")[
        "SiO"
    ] == pytest.approx(2.0 * first_terminal)


def test_condensation_projection_waits_for_ledger_credit():
    sim = _sio_train_sim()
    flux = EvaporationFlux(species_kg_hr={"SiO": 100.0}, total_kg_hr=100.0)
    ledger_melt = sim.atom_ledger.kg_by_account("process.cleaned_melt")
    sim.atom_ledger.transfer(
        "empty_cleaned_melt_before_route",
        debits=(
            MaterialLot(
                "process.cleaned_melt",
                ledger_melt,
                source="test empties ledger melt",
            ),
        ),
        credits=(
            MaterialLot(
                "terminal.slag",
                ledger_melt,
                source="test empties ledger melt",
            ),
        ),
        reason="force no available parent oxide",
    )

    sim._route_to_condensation(flux)

    assert sim.atom_ledger.kg_by_account(
        "process.condensation_train").get("SiO", 0.0) == pytest.approx(0.0)
    assert all(
        stage.collected_kg.get("SiO", 0.0) == pytest.approx(0.0)
        for stage in sim.train.stages
    )
    assert all(
        stage.collected_kg.get("Si", 0.0) == pytest.approx(0.0)
        and stage.collected_kg.get("SiO2", 0.0) == pytest.approx(0.0)
        for stage in sim.train.stages
    )


def test_sio_vapor_requires_explicit_stoich_metadata():
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        {"campaigns": {}},
        {"silica": {"label": "Silica", "composition_wt_pct": {"SiO2": 100.0}}},
        {
            "metals": {},
            "oxide_vapors": {
                "SiO": {
                    "parent_oxide": "SiO2",
                },
            },
        },
    )
    sim.load_batch("silica", mass_kg=1000.0)
    flux = EvaporationFlux(species_kg_hr={"SiO": 100.0}, total_kg_hr=100.0)

    with pytest.raises(AccountingError, match="SiO.*stoich"):
        sim._route_to_condensation(flux)

    assert all("SiO" not in stage.collected_kg for stage in sim.train.stages)


def test_vapor_species_without_parent_oxide_fails_before_flux():
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        {"campaigns": {}},
        {"oxide": {"label": "Oxide", "composition_wt_pct": {"FeO": 100.0}}},
        {
            "metals": {
                "Fe": {
                    "molar_mass_g_mol": MOLAR_MASS["Fe"],
                },
            },
            "oxide_vapors": {},
        },
    )
    sim.load_batch("oxide", mass_kg=1000.0)
    _install_passthrough_vapour_batch(sim)
    sim.melt.temperature_C = 1000.0
    equilibrium = types.SimpleNamespace(vapor_pressures_Pa={"Fe": 1.0e5})

    with pytest.raises(AccountingError, match="parent_oxide"):
        sim._calculate_evaporation(equilibrium)


def test_sio_vapor_explicit_stoich_must_mass_close():
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        {"campaigns": {}},
        {"silica": {"label": "Silica", "composition_wt_pct": {"SiO2": 100.0}}},
        {
            "metals": {},
            "oxide_vapors": {
                "SiO": {
                    "parent_oxide": "SiO2",
                    "stoich_oxide_per_vapor": 1.36,
                    "stoich_O2_per_vapor": 0.20,
                },
            },
        },
    )
    sim.load_batch("silica", mass_kg=1000.0)
    flux = EvaporationFlux(species_kg_hr={"SiO": 100.0}, total_kg_hr=100.0)

    with pytest.raises(AccountingError, match="conserve mass"):
        sim._route_to_condensation(flux)

    assert all("SiO" not in stage.collected_kg for stage in sim.train.stages)


def test_intact_oxide_vapor_allows_zero_o2_stoich():
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        {"campaigns": {}},
        {"feo": {"label": "FeO", "composition_wt_pct": {"FeO": 100.0}}},
        {
            "metals": {},
            "oxide_vapors": {
                "FeO": {
                    "parent_oxide": "FeO",
                    "condensation_T_C_at_1mbar": 1800.0,
                    "stoich_oxide_per_vapor": 1.0,
                    "stoich_O2_per_vapor": 0.0,
                },
            },
        },
    )
    sim.load_batch("feo", mass_kg=1000.0)
    melt_before = dict(sim.atom_ledger.kg_by_account("process.cleaned_melt"))
    assert melt_before.get("FeO", 0.0) == pytest.approx(1000.0)
    transition_count_before = len(sim.atom_ledger.transitions)
    flux = EvaporationFlux(species_kg_hr={"FeO": 100.0}, total_kg_hr=100.0)

    sim._route_to_condensation(flux)
    # 2026-08-17 1742cbb8 rebaseline: this fixture's FeO row has parent/stoich/
    # T_cond and NO Antoine (and the global catalog has no oxide_vapors["FeO"]
    # row). `_condensation_admission_refusal` therefore types
    # `antoine_data_unavailable`. Pre-fix, that refusal left remaining=rate
    # and status `missing`, so evaporation.py:2986-2998 still debited the
    # melt and booked 100 kg FeO product. After, condensation.py:4361-4366
    # promotes the admission refusal onto `refused`; Loop 2 retains the
    # 100 kg in source; the debit reader withholds. The intact-oxide /
    # zero-O2 stoich is not exercised until the carrier is admitted.
    # Invariant that still holds: atom/mass closure (error 0.0) and zero
    # O2 from a 0.0 stoich that never ran.
    refusal = sim.condensation_model.last_condensation_refusals_by_species["FeO"]
    assert (
        sim.condensation_model.last_condensation_authority_by_species["FeO"][
            "status"
        ]
        == "refused"
    )
    assert refusal["reason"] == "antoine_data_unavailable"
    assert refusal["mass_disposition"] == "retained_in_source_pending_authority"
    assert refusal["retained_in_source_mass_kg_hr"] == pytest.approx(100.0)
    assert refusal["remaining_mass_kg_hr"] == pytest.approx(0.0)
    assert refusal["mass_closure_error_kg_hr"] == pytest.approx(0.0)
    sim._update_melt_composition(flux)
    sim._dispatch_overhead_bleed(
        force_drain_all=True,
    )

    products = sim.product_ledger()
    # Moved: products["FeO"] 100 -> 0. Producer typed
    # antoine_data_unavailable; 1742cbb8 withholds the debit, so no
    # product is booked. Revert of the promote branch restores the 100 kg.
    assert products.get("FeO", 0.0) == pytest.approx(0.0)
    assert sim.atom_ledger.kg_by_account("process.cleaned_melt") == pytest.approx(
        melt_before
    )
    assert sim.atom_ledger.kg_by_account("process.cleaned_melt").get(
        "FeO", 0.0
    ) == pytest.approx(1000.0)
    assert [
        transition.name
        for transition in sim.atom_ledger.transitions[transition_count_before:]
        if transition.name.startswith("evaporate_")
    ] == []
    assert sim._oxygen_terminal_partition_kg()["total"] == pytest.approx(0.0)
    assert sim._make_snapshot().mass_balance_error_pct == pytest.approx(0.0)


def test_explicit_vapor_stoich_must_conserve_atoms_not_just_mass():
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        {"campaigns": {}},
        {"silica": {"label": "Silica", "composition_wt_pct": {"SiO2": 100.0}}},
        {
            "metals": {},
            "oxide_vapors": {
                "Fe": {
                    "parent_oxide": "SiO2",
                    "stoich_oxide_per_vapor": 2.0,
                    "stoich_O2_per_vapor": 1.0,
                },
            },
        },
    )
    sim.load_batch("silica", mass_kg=1000.0)
    flux = EvaporationFlux(species_kg_hr={"Fe": 100.0}, total_kg_hr=100.0)

    with pytest.raises(AccountingError, match="conserve .* atoms"):
        sim._route_to_condensation(flux)


def test_cro2_condenses_to_terminal_chromium_oxide_account():
    """Committed overhead O2 is the stored headspace stock.

    The 1 kg load is the committed snapshot. A commanded cover of
    0.0 only marks that partial known. It must not enter the
    species-partial map. Finite headspace is on, with the
    equipment-derived volume, so the stored partial is nRT/V of
    that stock. Captured vapour, baffle and liner, closes as Cr2O3
    by the reductive stoich. The liner's Cr2O3 stays on the wall
    account.
    """

    sim = _cro2_train_sim()
    headspace = dict(sim._overhead_headspace_config)
    headspace["enabled"] = True
    # Premise: this case asserts the finite headspace's stored nRT/V partial.
    # Algebra requires a positive V; a missing equipment value leaves the
    # stock unpriced. Units are m^3. Limit: this is a test vessel, not a plant
    # geometry pin.
    headspace["volume_m3"] = 1.0
    sim._configure_overhead_headspace(headspace_config=headspace)
    sim._get_turbine_spec()
    sim.melt.pO2_mbar = 0.0
    sim.atom_ledger.load_external(
        "process.overhead_gas", {"O2": 1.0}, source="test pO2 buffer",
        material_origin="feedstock",
    )
    committed_o2_mol = sim.atom_ledger.physical_mol_by_account(
        "process.overhead_gas"
    )["O2"]
    flux = EvaporationFlux(species_kg_hr={"CrO2": 1.0}, total_kg_hr=1.0)

    sim._route_to_condensation(flux)
    sim._update_melt_composition(flux)

    chromium = sim.atom_ledger.kg_by_account(
        "terminal.chromium_condensed_oxide_stored"
    )
    train = sim.atom_ledger.kg_by_account("process.condensation_train")
    stage_totals = sim.train.total_by_species()

    wall_cro2_by_account_kg = {}
    for account in PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS:
        cro2_kg = sim.atom_ledger.kg_by_account(account).get("CrO2", 0.0)
        if cro2_kg > 0.0:
            wall_cro2_by_account_kg[account] = cro2_kg
    # The liner books Cr2O3, not leftover CrO2 vapour.
    assert wall_cro2_by_account_kg == {}
    authority = sim.condensation_model.last_condensation_authority_by_species["CrO2"]
    assert authority["mass_closure_error_kg_hr"] == pytest.approx(0.0, abs=1e-12)
    captured_cro2_kg = (
        flux.species_kg_hr["CrO2"]
        - authority["remaining_mass_kg_hr"]
        - authority["retained_in_source_mass_kg_hr"]
    )
    # 0.5 mol Cr2O3 per mol CrO2. The baffle credits the chromia
    # terminal. The liner credits its own wall account. Neither
    # destination is the other's mass.
    cro2_to_cr2o3 = 0.5 * MOLAR_MASS["Cr2O3"] / MOLAR_MASS["CrO2"]
    wall_cr2o3_kg = sum(
        sim.atom_ledger.kg_by_account(account).get("Cr2O3", 0.0)
        for account in PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS
    )
    assert chromium["Cr2O3"] == pytest.approx(
        authority["stage_condensed_mass_kg_hr"] * cro2_to_cr2o3,
        rel=1e-12,
        abs=0.0,
    )
    assert wall_cr2o3_kg == pytest.approx(
        authority["wall_deposit_mass_kg_hr"] * cro2_to_cr2o3,
        rel=1e-12,
        abs=0.0,
    )
    assert chromium["Cr2O3"] + wall_cr2o3_kg == pytest.approx(
        captured_cro2_kg * cro2_to_cr2o3, rel=1e-12, abs=0.0,
    )
    # 0.9047611677 kg is 0.5*M_Cr2O3/M_CrO2 applied to 1 kg of CrO2.
    # f30g expected that mass because remaining_mass_kg_hr collapsed
    # under the fold29 bug; the ledger obtained 0.8940675235 kg.
    # The pin above is the stoich identity, not that collapsed mass.
    assert "Cr2O3" not in train
    assert stage_totals["Cr2O3"] == pytest.approx(chromium["Cr2O3"])
    assert stage_totals.get("O2", 0.0) == pytest.approx(0.0)
    assert "O2" not in sim.condensation_model.species_partial_pressures_mbar
    history = sim.condensation_model.operating_history[-1]
    assert history["mixture_input_path"] == "committed_oxygen_with_transport_carrier"
    inlet_partials = history["inlet_species_partial_pressures_pa"]
    # Equipment-derived volume. The stored partial is nRT/V of the
    # committed stock. The cover is 0, so the floor does not move it.
    assert sim._overhead_headspace_enabled() is True
    assert sim._headspace_volume_m3() > 0.0
    stock_pa = _headspace_stock_pa(sim, committed_o2_mol)
    assert stock_pa > 0.0
    assert history["wall_pO2_Pa"] == stock_pa
    assert history["stream_po2_pa"] == stock_pa
    assert inlet_partials["O2"] == stock_pa
    assert committed_o2_mol > 0.0


def test_explicit_ferric_to_wustite_vapor_stoich_is_atom_checked():
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    oxide_per_feo = 0.5 * MOLAR_MASS["Fe2O3"] / MOLAR_MASS["FeO"]
    o2_per_feo = 0.25 * MOLAR_MASS["O2"] / MOLAR_MASS["FeO"]
    sim = PyrolysisSimulator(
        backend,
        {"campaigns": {}},
        {
            "ferric": {
                "label": "Ferric",
                "composition_wt_pct": {"FeO": 0.0, "Fe2O3": 100.0},
                "composition_basis": {
                    "FeO": {
                        "method": "synthetic all-ferric test composition",
                        "source": "test_explicit_ferric_to_wustite_vapor_stoich_is_atom_checked",
                    },
                    "Fe2O3": {
                        "method": "synthetic all-ferric test composition",
                        "source": "test_explicit_ferric_to_wustite_vapor_stoich_is_atom_checked",
                    },
                },
            }
        },
        {
            "metals": {},
            "oxide_vapors": {
                "FeO": {
                    "parent_oxide": "Fe2O3",
                    "condensation_T_C_at_1mbar": 1800.0,
                    "stoich_oxide_per_vapor": oxide_per_feo,
                    "stoich_O2_per_vapor": o2_per_feo,
                },
            },
        },
    )
    sim.load_batch("ferric", mass_kg=1000.0)
    melt_before = dict(sim.atom_ledger.kg_by_account("process.cleaned_melt"))
    assert melt_before.get("Fe2O3", 0.0) == pytest.approx(1000.0)
    transition_count_before = len(sim.atom_ledger.transitions)
    flux = EvaporationFlux(species_kg_hr={"FeO": 100.0}, total_kg_hr=100.0)

    sim._route_to_condensation(flux)
    # 2026-08-17 1742cbb8 rebaseline: same no-Antoine FeO identity as
    # test_intact_oxide_vapor_allows_zero_o2_stoich (custom v1 keys are
    # parent_oxide / stoich / T_cond only). Admission types
    # `antoine_data_unavailable`. Pre-fix the debit reader treated
    # remaining=rate + status `missing` as successful evaporation:
    # Fe2O3 was consumed and FeO+O2 were booked (100 kg product,
    # 100*o2_per_feo terminal O2). After, condensation.py:4361-4366
    # promotes that typed refusal onto `refused`; evaporation.py:2986-2998
    # then returns no transition. oxide_per_feo / o2_per_feo remain the
    # ferric→wüstite stoich that would apply IF the carrier were admitted
    # (Antoine or compiled evaluator, not flux_dormant); they are not
    # live on this fixture. Invariant that still holds: mass/atom
    # closure is 0.0 with the 100 kg retained in the Fe2O3 melt.
    refusal = sim.condensation_model.last_condensation_refusals_by_species["FeO"]
    assert (
        sim.condensation_model.last_condensation_authority_by_species["FeO"][
            "status"
        ]
        == "refused"
    )
    assert refusal["reason"] == "antoine_data_unavailable"
    assert refusal["mass_disposition"] == "retained_in_source_pending_authority"
    assert refusal["retained_in_source_mass_kg_hr"] == pytest.approx(100.0)
    assert refusal["remaining_mass_kg_hr"] == pytest.approx(0.0)
    assert refusal["mass_closure_error_kg_hr"] == pytest.approx(0.0)
    sim._update_melt_composition(flux)
    sim._dispatch_overhead_bleed(
        force_drain_all=True,
    )

    products = sim.product_ledger()
    # Moved: products["FeO"] 100 -> 0 and terminal O2 100*o2_per_feo -> 0.
    # The producer is `_condensation_admission_refusal` (no Antoine), not
    # an admitted FeO stoich path. Revert of the promote branch restores
    # both the FeO product and the stoich O2 credit.
    assert products.get("FeO", 0.0) == pytest.approx(0.0)
    assert sim.atom_ledger.kg_by_account("process.cleaned_melt") == pytest.approx(
        melt_before
    )
    assert sim.atom_ledger.kg_by_account("process.cleaned_melt").get(
        "Fe2O3", 0.0
    ) == pytest.approx(1000.0)
    assert [
        transition.name
        for transition in sim.atom_ledger.transitions[transition_count_before:]
        if transition.name.startswith("evaporate_")
    ] == []
    assert sim._oxygen_terminal_partition_kg()["total"] == pytest.approx(0.0)
    assert sim._make_snapshot().mass_balance_error_pct == pytest.approx(0.0)


def test_condensation_route_cannot_return_more_remaining_vapor_than_input():
    sim = _sio_train_sim()
    sp_data = sim.vapor_pressures["oxide_vapors"]["SiO"]

    with pytest.raises(AccountingError, match="unphysical remaining"):
        sim._credit_evaporation_transition("SiO", 100.0, 100.1, sp_data)


def test_elemental_stoich_fallback_is_mass_and_atom_checked(monkeypatch):
    sim = _gas_train_sim()
    monkeypatch.setitem(evaporation_module.STOICH_RATIOS, "FeO", (0.70, 0.25))

    with pytest.raises(AccountingError, match="STOICH_RATIOS"):
        sim._evaporation_stoich("Fe", {"parent_oxide": "FeO"})


def _sio_o2_train_sim():
    """SiO + O2 train with explicit Antoine data so the builtin
    _internal_analytical_equilibrium actually emits a SiO vapor pressure and the
    SiO √pO₂ suppression path is exercised."""
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        {
            "campaigns": {},
            "chemistry_kernel": {
                "allow_fallback_vapor": True,
                "allow_unmeasured_alpha_fallback": True,
            },
        },
        {"silica": {"label": "Silica", "composition_wt_pct": {"SiO2": 100.0}}},
        {
            "metals": {},
            "oxide_vapors": {
                "SiO": {
                    "parent_oxide": "SiO2",
                    "molar_mass_g_mol": MOLAR_MASS["SiO"],
                    "antoine": {"A": 11.817, "B": 18700, "C": 0},
                    "valid_range_K": [1400, 2200],
                    "stoich_oxide_per_vapor": (
                        MOLAR_MASS["SiO2"] / MOLAR_MASS["SiO"]),
                    "stoich_O2_per_vapor": (
                        0.5 * MOLAR_MASS["O2"] / MOLAR_MASS["SiO"]),
                    "condensation_products_mol_per_mol_vapor": {
                        "Si": 0.5,
                        "SiO2": 0.5,
                    },
                },
            },
        },
    )
    sim.load_batch("silica", mass_kg=1000.0)
    return sim


def test_internal_analytical_equilibrium_ok_paths_are_vapor_only_without_liquid_fraction():
    sim = _sio_o2_train_sim()

    sim.melt.temperature_C = 25.0
    cold = sim._internal_analytical_equilibrium()
    assert cold.status == "ok"
    assert cold.liquid_fraction is None
    assert cold.phase_assemblage_available is False

    sim.melt.temperature_C = 1600.0
    hot = sim._internal_analytical_equilibrium()
    assert hot.status == "ok"
    assert hot.liquid_fraction is None
    assert hot.phase_assemblage_available is False
    assert hot.vapor_pressures_Pa


def test_fe_redox_and_sio_use_coupled_oxygen_reservoirs():
    """SSO-R Phase 1 couples, but does not force-equalize, melt/headspace O2.

    The old pin asserted independent intrinsic and commanded oxygen signals.
    That was the bug: Fe-redox and SiO transport could read unrelated values in
    the same tick. The corrected physical invariant is non-equilibrium with a
    conserved O2 exchange that reduces the oxygen-potential gap.
    """
    sim = _sio_o2_train_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.campaign = CampaignPhase.C2B
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.pO2_mbar = 1.5
    sim.melt.p_total_mbar = 1.5
    sim._overhead_headspace_config["enabled"] = True

    sim.vapor_pressures["metals"]["Fe"] = {
        "parent_oxide": "FeO",
        "molar_mass_g_mol": MOLAR_MASS["Fe"],
        "antoine": {"A": 10.0, "B": 20000.0, "C": 0.0},
        "valid_range_K": [1400.0, 2200.0],
    }
    feo_kg = 0.1
    headspace_o2_mol = 0.1
    sim.inventory.melt_oxide_kg["FeO"] = feo_kg
    sim.melt.composition_kg["FeO"] = feo_kg
    sim.atom_ledger.load_external_mol(
        "process.cleaned_melt",
        {"FeO": feo_kg / (MOLAR_MASS["FeO"] / 1000.0)},
        source="test FeO redox capacity",
        material_origin="feedstock",
    )
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": headspace_o2_mol},
        source="test finite headspace O2 holdup",
        material_origin="feedstock",
    )
    surface_pO2_bar = 0.01
    sim._surface_backpressure_partials_Pa = {
        "O2": surface_pO2_bar * PA_PER_BAR
    }
    sim._melt_headspace_composition_mbar = {
        "O2": surface_pO2_bar * 1000.0
    }

    before_fO2 = sim._compute_intrinsic_melt_fO2()
    before_headspace = sim._headspace_transport_pO2_bar_from_ledger(
        surface_pO2_bar
    )
    before_gap = abs(math.log10(before_headspace) - before_fO2)

    reservoir = sim._apply_oxygen_reservoir_exchange()

    assert reservoir.exchange_transition_name == "oxygen_reservoir_exchange"
    assert reservoir.exchange_clamped is False
    assert reservoir.exchange_direction in {
        "melt_to_headspace",
        "headspace_to_melt",
    }
    transitions = [
        t for t in sim.atom_ledger.transitions
        if t.name == "oxygen_reservoir_exchange"
    ]
    assert transitions
    transitions[-1].validate_conservation(sim.atom_ledger.registry)
    touched = {
        lot.account
        for lot in transitions[-1].debits + transitions[-1].credits
    }
    assert touched == {"reservoir.fo2_buffer", "process.overhead_gas"}

    after_gap = abs(
        math.log10(reservoir.headspace_transport_pO2_bar)
        - reservoir.melt_intrinsic_fO2_log
    )
    assert after_gap < before_gap
    assert reservoir.headspace_transport_pO2_bar != pytest.approx(
        10.0 ** reservoir.melt_intrinsic_fO2_log
    )

    real_transport = sim._headspace_transport_pO2_bar
    calls = []

    def _spy_transport():
        value = real_transport()
        calls.append(value)
        return value

    sim._headspace_transport_pO2_bar = _spy_transport

    equilibrium = sim._internal_analytical_equilibrium()
    assert calls, "_internal_analytical_equilibrium must consult _headspace_transport_pO2_bar"
    assert calls[0] == pytest.approx(reservoir.headspace_transport_pO2_bar)
    assert equilibrium.fO2_log == pytest.approx(
        reservoir.melt_intrinsic_fO2_log
    )
    assert equilibrium.activity_coefficients["Fe"] > 0.0
    assert equilibrium.vapor_pressures_Pa.get("SiO", 0.0) > 0.0

    sim._headspace_transport_pO2_bar = real_transport


def test_midstep_o2_reader_uses_surface_balance_after_evaporation_credit():
    sim = _sio_o2_train_sim()
    sim.melt.temperature_C = 1600.0
    sim._configure_overhead_headspace(
        headspace_config={"enabled": True, "volume_m3": 1.0e-3}
    )
    rate_kg_hr = 100.0
    sio_data = sim.vapor_pressures["oxide_vapors"]["SiO"]
    candidate_flux = EvaporationFlux(species_kg_hr={"SiO": rate_kg_hr})
    balanced_source = sim._surface_backpressure_source_flux(candidate_flux)
    o2_flux = EvaporationFlux(
        species_kg_hr={"O2": balanced_source.species_kg_hr["O2"]}
    )
    balance = sim.overhead_model.surface_backpressure_partials(
        o2_flux,
        sim.melt,
        sim.train,
        cover_partials_Pa={},
        declared_escape_conductance_mol_s_Pa={"O2": 1.0},
        sink_pressures_Pa={"O2": 0.0},
        species_formula_registry=sim.species_formula_registry,
        species_ids=("O2",),
    )
    surface_o2_Pa = balance["partial_pressures_Pa"]["O2"]
    sim._surface_backpressure_partials_Pa = {"O2": surface_o2_Pa}
    sim._melt_headspace_composition_mbar = {
        "O2": surface_o2_Pa / 100.0
    }

    _credited, transition = sim._credit_evaporation_transition(
        "SiO",
        rate_kg_hr,
        rate_kg_hr,
        sio_data,
        apply_evaporative_redox_source_terms=False,
        return_transition=True,
    )
    overhead_credit = next(
        lot
        for lot in transition.credits
        if lot.account == "process.overhead_gas"
    )
    staged_o2_mol = overhead_credit.species_moles_for()["O2"]
    assert staged_o2_mol == pytest.approx(
        balanced_source.species_kg_hr["O2"]
        / (MOLAR_MASS["O2"] / 1000.0)
    )

    reservoir = sim._refresh_oxygen_reservoir_transport_pO2_for_vapor()
    assert reservoir.headspace_ledger_pO2_bar > (
        surface_o2_Pa / PA_PER_BAR * 1.0e6
    )
    assert reservoir.headspace_transport_pO2_bar == pytest.approx(
        surface_o2_Pa / PA_PER_BAR
    )
    assert sim._headspace_transport_pO2_bar() == pytest.approx(
        surface_o2_Pa / PA_PER_BAR
    )
    assert sim._commanded_pO2_bar() == pytest.approx(
        surface_o2_Pa / PA_PER_BAR
    )


def test_evaporation_flux_does_not_reapply_commanded_po2():
    """EVAPORATION_FLUX consumes P_eq; pO2 is owned by VAPOR_PRESSURE."""
    sim = _sio_o2_train_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.pO2_mbar = 1.5
    sim.overhead.composition = {"O2": 1.5}
    sim._overhead_headspace_config["enabled"] = True
    _install_passthrough_vapour_batch(sim)

    real_commanded = sim._commanded_pO2_bar
    calls = []

    def _spy_commanded():
        calls.append(True)
        return real_commanded()

    sim._commanded_pO2_bar = _spy_commanded
    equilibrium = sim._internal_analytical_equilibrium()
    calls.clear()
    flux = sim._calculate_evaporation(equilibrium)
    sim._commanded_pO2_bar = real_commanded

    assert flux is not None
    assert not calls, "_calculate_evaporation must not reapply gas pO2"
    assert equilibrium.vapor_pressures_Pa
    assert sim._last_vapour_batch_flux_overlay["selection_source"] == (
        evaporation_module.PRE_RG_EFFECTIVE_PRESSURE_SOURCE_ID
    )


def test_equilibrium_does_not_emit_o2_vapor_species():
    """_internal_analytical_equilibrium only ever writes metal + declared oxide vapors
    into vapor_pressures_Pa -- never an 'O2' key. This pins the
    Finding 2 dead-branch removal in _calculate_evaporation: the
    `if species == 'O2'` ambient-pressure branch was unreachable because
    'O2' is never a vapor species. Do not re-add it."""
    sim = _sio_o2_train_sim()
    sim.melt.temperature_C = 1600.0

    equilibrium = sim._get_equilibrium()

    assert "O2" not in equilibrium.vapor_pressures_Pa
    # The suppression path is still exercised: a real oxide vapor is there.
    assert equilibrium.vapor_pressures_Pa.get("SiO", 0.0) > 0.0


def test_commanded_po2_has_no_synthetic_floor_in_hard_vacuum():
    """An uncontrolled hard-vacuum run must NOT get a synthetic setpoint
    floor on pO₂ -- the setpoint only floors under active O₂ control. Under
    HARD_VACUUM the commanded pO₂ is the numerical vacuum floor for the
    whole campaign (the turbine-control feedback loop is not wired)."""
    sim = _sio_o2_train_sim()
    sim.melt.atmosphere = Atmosphere.HARD_VACUUM
    sim.melt.pO2_mbar = 1.5  # stale/irrelevant setpoint under hard vacuum
    sim.overhead.composition = {"O2": 0.0}

    # Only the numerical divide-by-zero guard applies, never the setpoint.
    assert sim._commanded_pO2_bar() == pytest.approx(1e-9)

    # Under active O₂ control the same setpoint DOES floor the value.
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    assert sim._commanded_pO2_bar() == pytest.approx(1.5 / 1000.0)


# ---------------------------------------------------------------------------
# 0.5.4 W4 — Phase A commanded-pO2 floor: full atmosphere × headspace
# decision matrix (0.5.3 Phase A P3 deferral)
# ---------------------------------------------------------------------------
#
# Phase A introduced the commanded-pO2 floor in TWO places, each gated on
# the atmosphere being in ``_O2_CONTROLLED_ATMOSPHERES``:
#
#  1. ``simulator/equilibrium.py::_commanded_pO2_bar`` — the value read
#     by the SiO suppression path (1/√pO2 Ellingham) and the metal-
#     activity-from-fO2 math. Both branches (headspace ON / OFF) apply
#     the floor only in CONTROLLED_O2 / CONTROLLED_O2_FLOW /
#     O2_BACKPRESSURE.
#  2. ``simulator/overhead.py::_update_finite_headspace`` — the writer
#     that ensures the gas inventory and reported P_total honour a
#     non-trivial commanded setpoint. Only fires under the same three
#     atmospheres + ``melt.pO2_mbar > 0.001``.
#
# Phase A landed both via integration-level tests (golden-fixture regen).
# W4 adds explicit branch unit tests pinning the decision matrix so any
# future change to the atmosphere set or the threshold trips a focused
# unit-test failure rather than a fixture-regen surprise.


_O2_FLOORED = (
    Atmosphere.CONTROLLED_O2,
    Atmosphere.CONTROLLED_O2_FLOW,
    Atmosphere.O2_BACKPRESSURE,
)
_O2_NOT_FLOORED = (
    Atmosphere.HARD_VACUUM,
    Atmosphere.PN2_SWEEP,
    # Like the PN2 sweep, inert Ar flow supplies no commanded oxygen boundary.
    Atmosphere.ARGON_FLOW,
    Atmosphere.CO2_BACKPRESSURE,
)


def test_phase_a_atmosphere_partition_covers_all_enum_values():
    """Self-guard against future ``Atmosphere`` enum additions silently
    missing the matrix. Adding a new atmosphere value MUST be paired
    with a routing decision in W4's decision matrix; this test trips
    the coverage gap loudly. Codex chunk-review P3 — pin the
    invariant explicitly."""
    full_set = set(_O2_FLOORED) | set(_O2_NOT_FLOORED)
    assert full_set == set(Atmosphere), (
        f"W4 atmosphere partition out of sync with Atmosphere enum: "
        f"missing {set(Atmosphere) - full_set}, "
        f"extra {full_set - set(Atmosphere)}"
    )


def _force_headspace_branch(sim, *, enabled: bool, diagnostic_o2_bar: float = 0.0):
    """Helper: pin the two `_commanded_pO2_bar` branches.

    Both settings now read the d-485 surface partial. `enabled` remains
    in the fixture so the old decision matrix checks both configurations.

    For `enabled=False`: callers exercise the persisted upstream map
    fallback. `overhead.composition` remains downstream residual data.

    For `enabled=True`: seed a chosen surface O₂ partial directly.
    """
    sim._overhead_headspace_config = {"enabled": enabled}
    if enabled:
        sim._surface_backpressure_partials_Pa = {
            "O2": float(diagnostic_o2_bar) * PA_PER_BAR,
        }


@pytest.mark.parametrize("headspace_enabled", [False, True])
@pytest.mark.parametrize("atmosphere", _O2_FLOORED)
def test_commanded_po2_floored_in_o2_controlled_atmospheres(
    atmosphere, headspace_enabled
):
    """Decision matrix row — for each of the three O₂-controlled
    atmospheres AND for BOTH headspace branches (ON / OFF),
    ``melt.pO2_mbar`` is applied as a floor on the commanded pO₂ read
    by ``_commanded_pO2_bar``. Codex chunk-review P2 fix: covers
    both equilibrium.py:62-80 (headspace ON, holdup-derived) AND
    equilibrium.py:82-85 (legacy, gas.composition['O2'] reads)."""
    sim = _sio_o2_train_sim()
    sim.melt.atmosphere = atmosphere
    sim.melt.pO2_mbar = 1.5
    sim.overhead.composition = {"O2": 0.0}
    _force_headspace_branch(sim, enabled=headspace_enabled,
                            diagnostic_o2_bar=0.0)
    # 1.5 mbar setpoint = 0.0015 bar floor; numerical 1e-9 bar guard
    # is dwarfed; holdup-derived 0.0 bar is dwarfed; setpoint wins
    # in both branches.
    assert sim._commanded_pO2_bar() == pytest.approx(1.5 / 1000.0)


@pytest.mark.parametrize("headspace_enabled", [False, True])
@pytest.mark.parametrize("atmosphere", _O2_NOT_FLOORED)
def test_commanded_po2_no_synthetic_floor_outside_o2_control(
    atmosphere, headspace_enabled
):
    """Decision matrix complement — for each non-O₂-controlled
    atmosphere AND for BOTH headspace branches, the setpoint is NOT
    applied as a floor. Effective pO₂ collapses to ``max(holdup-or-
    gas-composition-O₂, 1e-9 bar)``. Codex chunk-review P2 fix:
    exercises both branches; a stale ``pO2_mbar=1.5`` setpoint under
    HARD_VACUUM / PN2_SWEEP / CO2_BACKPRESSURE is ignored regardless
    of headspace toggle (turbine-control feedback loop not wired in
    these modes)."""
    sim = _sio_o2_train_sim()
    sim.melt.atmosphere = atmosphere
    sim.melt.pO2_mbar = 1.5  # stale/irrelevant
    sim.overhead.composition = {"O2": 0.0}
    _force_headspace_branch(sim, enabled=headspace_enabled,
                            diagnostic_o2_bar=0.0)
    assert sim._commanded_pO2_bar() == pytest.approx(1e-9)


def test_commanded_po2_uses_upstream_o2_when_above_setpoint():
    sim = _sio_o2_train_sim()
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.pO2_mbar = 0.5
    sim._melt_headspace_composition_mbar = {"O2": 10.0}
    sim.overhead.composition = {"O2": 0.001}
    assert sim._commanded_pO2_bar() == pytest.approx(0.01)


def test_overhead_total_pressure_covers_additive_partial_floors():
    from simulator.state import (
        CondensationTrain,
        EvaporationFlux,
        MeltState,
    )
    from simulator.overhead import OverheadGasModel

    melt = MeltState()
    melt.atmosphere = Atmosphere.CONTROLLED_O2
    melt.pO2_mbar = 1.0
    melt.p_total_mbar = 1.0
    melt.temperature_C = 1500.0
    flux = EvaporationFlux(total_kg_hr=0.1, species_kg_hr={"Na": 0.1})

    gas = OverheadGasModel({"enabled": False}).update(
        flux,
        melt,
        CondensationTrain.create_default(),
    )

    partial_sum = sum(max(0.0, float(v)) for v in gas.composition.values())
    assert gas.pressure_mbar + 1e-12 >= partial_sum


def test_overhead_product_partials_use_mole_fractions_not_mass_fractions():
    from simulator.state import (
        CondensationTrain,
        EvaporationFlux,
        MeltState,
        MOLAR_MASS,
    )
    from simulator.overhead import OverheadGasModel

    melt = MeltState()
    melt.temperature_C = 1500.0
    melt.p_total_mbar = 0.0
    flux = EvaporationFlux(
        total_kg_hr=2.0,
        species_kg_hr={"Na": 1.0, "Fe": 1.0},
    )

    gas = OverheadGasModel({"enabled": False}).update(
        flux,
        melt,
        CondensationTrain.create_default(),
    )

    na_mol_hr = 1.0 / (MOLAR_MASS["Na"] / 1000.0)
    fe_mol_hr = 1.0 / (MOLAR_MASS["Fe"] / 1000.0)
    expected_na_fraction = na_mol_hr / (na_mol_hr + fe_mol_hr)
    total_product_pressure = gas.composition["Na"] + gas.composition["Fe"]

    assert gas.composition["Na"] / total_product_pressure == pytest.approx(
        expected_na_fraction
    )
    assert gas.composition["Na"] > gas.composition["Fe"]


def test_overhead_oxide_proxy_includes_formula_resolved_mno():
    from engines.builtin.overhead_gas_equilibrium import (
        BuiltinOverheadGasEquilibriumProvider,
    )
    from benchmarks.melt_activity_benchmark import _oxide_mole_fractions

    composition = {"SiO2": 50.0, "MnO": 50.0}
    expected = _oxide_mole_fractions(composition)

    assert BuiltinOverheadGasEquilibriumProvider._oxide_activity_proxy_gamma_1(
        composition
    ) == pytest.approx(expected)
    assert expected["SiO2"] == pytest.approx(0.5414213110781737)
    assert expected["MnO"] == pytest.approx(0.4585786889218264)


def test_condensation_residual_drives_overhead_partial_pressures(monkeypatch):
    sim = _gas_train_sim()
    sim.vapor_pressures["oxide_vapors"]["FeO"] = {
        "parent_oxide": "FeO",
        "stoich_oxide_per_vapor": 1.0,
        "stoich_O2_per_vapor": 0.0,
    }
    flux = EvaporationFlux(
        total_kg_hr=2.0,
        species_kg_hr={"Fe": 1.0, "FeO": 1.0},
    )
    monkeypatch.setattr(
        sim.condensation_model,
        "route",
        lambda _flux, _melt: CondensationRouteResult(
            remaining_by_species={"Fe": 0.25, "FeO": 0.75},
            condensed_by_stage_species={
                "stage_1_fe_condenser": {"Fe": 0.75, "FeO": 0.25},
            },
            wall_deposit_by_species={"Fe": 0.15},
            wall_deposit_fraction_by_species={"Fe": 0.2},
            wall_deposit_account_fractions_by_species={
                "Fe": {PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS[0]: 1.0},
            },
        ),
    )

    residual_flux = sim._route_to_condensation(flux)
    captured_baffle_kg = sim.atom_ledger.kg_by_account(
        "process.condensation_train"
    ).get("Fe", 0.0)
    captured_wall_kg = sim.atom_ledger.kg_by_account(
        PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS[0]
    ).get("Fe", 0.0)
    monkeypatch.setattr(
        sim.overhead_model,
        "_vapor_pressure_mbar_from_flux",
        lambda *_args, **_kwargs: 10.0,
    )
    gas = sim.overhead_model.update(residual_flux, sim.melt, sim.train)

    fe_mol_hr = 0.25 / (MOLAR_MASS["Fe"] / 1000.0)
    feo_mol_hr = 0.75 / (MOLAR_MASS["FeO"] / 1000.0)
    expected_fe_mbar = 10.0 * fe_mol_hr / (fe_mol_hr + feo_mol_hr)
    expected_feo_mbar = 10.0 - expected_fe_mbar

    assert residual_flux.species_kg_hr == pytest.approx(
        {"Fe": 0.25, "FeO": 0.75}
    )
    assert captured_wall_kg > 0.0
    assert captured_baffle_kg + captured_wall_kg + residual_flux.species_kg_hr[
        "Fe"
    ] == pytest.approx(1.0, rel=1e-12)
    assert gas.composition["Fe"] == pytest.approx(expected_fe_mbar)
    assert gas.composition["FeO"] == pytest.approx(expected_feo_mbar)


def test_transport_saturation_uses_full_inlet_when_residual_is_nearly_captured():
    sim = _gas_train_sim()
    residual_flux = EvaporationFlux(
        total_kg_hr=1.0e-12,
        species_kg_hr={"Fe": 1.0e-12},
    )
    residual_transport = sim.overhead_model.estimate_transport_state(
        residual_flux, sim.melt
    )
    pipe_capacity_kg_hr = residual_transport["pipe_conductance_kg_hr"]
    inlet_flux = EvaporationFlux(
        total_kg_hr=1.5 * pipe_capacity_kg_hr,
        species_kg_hr={"Fe": 1.5 * pipe_capacity_kg_hr},
    )

    gas = sim.overhead_model.update(
        residual_flux,
        sim.melt,
        sim.train,
        transport_inlet_kg_hr=inlet_flux.total_kg_hr,
    )

    assert gas.transport_saturation_pct == pytest.approx(150.0)
    assert gas.evap_exceeds_transport is True
    assert gas.composition == pytest.approx({
        "Fe": residual_transport["vapor_pressure_mbar"],
    })

    sim.melt.campaign = CampaignPhase.C2A
    sim.melt.campaign_hour = 0.0
    sim.overhead = gas
    sim.campaign_mgr.get_temp_target = lambda *_args: (1600.0, 100.0)
    sim._update_temperature()

    assert sim._last_actual_ramp == pytest.approx(50.0)
    assert "pipe saturated" in sim._last_throttle_reason


def test_heavy_species_transport_uses_upstream_mixture_after_total_capture():
    from simulator.overhead import (
        DEFAULT_PIPE_M_AVG_KG_MOL,
        OverheadGasModel,
        _mean_molar_mass_kg_mol,
    )
    from simulator.state import CondensationTrain, MeltState

    model = OverheadGasModel({"enabled": False})
    melt = MeltState(temperature_C=1500.0, p_total_mbar=1.0)
    upstream_flux = EvaporationFlux(
        total_kg_hr=0.1,
        species_kg_hr={"CrO2": 0.1},
    )
    residual_flux = EvaporationFlux()

    upstream_transport = model.estimate_transport_state(upstream_flux, melt)
    fallback_transport = model.estimate_transport_state(residual_flux, melt)
    gas = model.update(
        residual_flux,
        melt,
        CondensationTrain.create_default(),
        transport_inlet_kg_hr=upstream_flux.total_kg_hr,
        transport_inlet_flux=upstream_flux,
    )

    assert _mean_molar_mass_kg_mol(upstream_flux.species_kg_hr) == pytest.approx(
        MOLAR_MASS["CrO2"] / 1000.0
    )
    assert MOLAR_MASS["CrO2"] / 1000.0 != pytest.approx(
        DEFAULT_PIPE_M_AVG_KG_MOL
    )
    assert gas.pipe_conductance_kg_hr == pytest.approx(
        upstream_transport["pipe_conductance_kg_hr"]
    )
    assert gas.pipe_conductance_kg_hr != pytest.approx(
        fallback_transport["pipe_conductance_kg_hr"]
    )
    assert gas.composition == {}


def test_condensation_residual_ignores_prior_holdup_drain_credit(monkeypatch):
    sim = _gas_train_sim()
    prior_holdup_kg = 2.0e-8
    evolved_kg = 3.0e-8
    condensed_kg = 1.0e-8
    residual_kg = evolved_kg - condensed_kg
    retained_wall_kg = 5.0e-13
    sim.atom_ledger.load_external(
        "process.condensation_retained_holdup",
        {"Fe": prior_holdup_kg},
        source="residual-regression prior retained holdup",
        material_origin="feedstock",
    )
    monkeypatch.setattr(
        sim.condensation_model,
        "route",
        lambda _flux, _melt: CondensationRouteResult(
            remaining_by_species={"Fe": residual_kg},
            wall_deposit_by_species={"Fe": retained_wall_kg},
            wall_deposit_fraction_by_species={
                "Fe": retained_wall_kg / condensed_kg,
            },
            wall_deposit_account_fractions_by_species={
                "Fe": {PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS[0]: 1.0},
            },
        ),
    )

    residual_flux = sim._route_to_condensation(EvaporationFlux(
        total_kg_hr=evolved_kg,
        species_kg_hr={"Fe": evolved_kg},
    ))

    # Premise: evolved minus condensed mass is the residual; binary subtraction
    # and the mol-to-kg report can each round by one ULP. The share book stores
    # composition and does not re-anchor physical mass. Units are kg/h; the
    # 5e-14 relative assertion is the existing ledger gate, with no absolute
    # floor.
    assert residual_flux.species_kg_hr["Fe"] == pytest.approx(
        residual_kg, rel=5.0e-14, abs=0.0
    )
    assert sim.atom_ledger.kg_by_account(
        "process.condensation_retained_holdup"
    ).get("Fe", 0.0) == pytest.approx(
        condensed_kg, rel=5.0e-14, abs=0.0
    )
    assert sim.atom_ledger.kg_by_account(
        "process.condensation_train"
    ).get("Fe", 0.0) == pytest.approx(
        prior_holdup_kg, rel=5.0e-14, abs=0.0
    )


def test_step_overhead_composition_uses_real_condensation_residual():
    sim = _gas_train_sim()
    evolved_kg = 1.0
    flux = EvaporationFlux(
        total_kg_hr=evolved_kg,
        species_kg_hr={"Fe": evolved_kg},
    )
    sim.melt.campaign = CampaignPhase.C2A
    sim._update_temperature = lambda: None
    sim._get_equilibrium = lambda: object()
    sim._calculate_evaporation = lambda _equilibrium: flux
    _bypass_analytic_depletion(sim)
    seen = {}
    real_update = sim.overhead_model.update

    def _spy_update(overhead_flux, *args, **kwargs):
        seen["flux"] = overhead_flux
        seen["transport_inlet_kg_hr"] = kwargs["transport_inlet_kg_hr"]
        return real_update(overhead_flux, *args, **kwargs)

    sim.overhead_model.update = _spy_update
    sim.step()

    residual_kg = seen["flux"].species_kg_hr["Fe"]
    assert 0.0 < residual_kg < evolved_kg
    expected_transport = sim.overhead_model.estimate_transport_state(
        flux, sim.melt
    )
    expected_saturation_pct = (
        evolved_kg / expected_transport["pipe_conductance_kg_hr"] * 100.0
    )
    assert seen["transport_inlet_kg_hr"] == pytest.approx(evolved_kg)
    assert sim.overhead.transport_saturation_pct == pytest.approx(
        expected_saturation_pct
    )
    residual_transport = sim.overhead_model.estimate_transport_state(
        seen["flux"], sim.melt
    )
    assert sim.overhead.composition["Fe"] == pytest.approx(
        residual_transport["vapor_pressure_mbar"]
    )


def test_next_tick_p_bulk_uses_upstream_headspace_after_near_total_capture(
    monkeypatch,
):
    sim = _gas_train_sim()
    evolved_kg = 1.0
    residual_kg = 1.0e-8
    flux = EvaporationFlux(
        total_kg_hr=evolved_kg,
        species_kg_hr={"Fe": evolved_kg},
    )
    monkeypatch.setattr(
        sim.condensation_model,
        "route",
        lambda _flux, _melt: CondensationRouteResult(
            remaining_by_species={"Fe": residual_kg},
            condensed_by_stage_species={
                "stage_1_fe_condenser": {"Fe": evolved_kg - residual_kg},
            },
        ),
    )
    sim.melt.campaign = CampaignPhase.C2A
    sim.melt.temperature_C = 1500.0
    sim._apply_native_fe_saturation_split = lambda **_kwargs: None
    sim._update_temperature = lambda: None
    sim._get_equilibrium = lambda: object()
    sim._calculate_evaporation = lambda _equilibrium: flux
    _bypass_analytic_depletion(sim)
    configured_inlet_partials = []
    real_configure = sim.condensation_model.configure_operating_conditions

    def _capture_configure(**kwargs):
        configured_inlet_partials.append(
            dict(kwargs["species_partial_pressures_mbar"])
        )
        return real_configure(**kwargs)

    monkeypatch.setattr(
        sim.condensation_model,
        "configure_operating_conditions",
        _capture_configure,
    )

    sim.step()
    from tests.chemistry.test_condensation_green_pins import (
        deterministic_gate_payload,
    )

    deterministic_gate_payload(sim)

    assert configured_inlet_partials
    assert configured_inlet_partials[-1]["Fe"] * 100.0 == pytest.approx(
        sim._surface_backpressure_partials_Pa["Fe"]
    )
    # The condenser operating pressure is the chamber total, not the
    # species-inlet sum. This C2A step's requested pressure is
    # free-molecular, so the melt total becomes the Knudsen floor
    # C2A_STAGED_PN2_SWEEP_MIN_MBAR and the transport pressure is that
    # floor. Green and 5bda set overhead equal to the inlet sum. The
    # inlet stays the surface partial, and it is the value P_bulk
    # reads below, not the floor.
    species_sum_mbar = sum(configured_inlet_partials[-1].values())
    assert sim.melt.p_total_mbar == pytest.approx(C2A_STAGED_PN2_SWEEP_MIN_MBAR)
    assert sim.condensation_model.overhead_pressure_mbar == pytest.approx(
        sim.melt.p_total_mbar
    )
    assert sim.condensation_model.overhead_pressure_mbar > species_sum_mbar
    assert sim._surface_backpressure_partials_Pa["Fe"] != pytest.approx(
        sim.condensation_model.overhead_pressure_mbar * 100.0
    )

    # Both projections are mbar: the upstream value is not a converted
    # downstream bar value. It must exceed the residual projection after
    # near-total capture, without requiring an arbitrary 1000x margin.
    assert sim._melt_headspace_composition_mbar["Fe"] > (
        sim.overhead.composition["Fe"]
    )
    assert sim.record.snapshots[-1].melt_headspace_composition_mbar == pytest.approx(
        sim._melt_headspace_composition_mbar
    )
    assert sim._evaporation_bulk_partial_pressure_pa("Fe") == pytest.approx(
        sim._melt_headspace_composition_mbar["Fe"] * 100.0
    )

    seen = {}

    def _capture_dispatch(_intent, *, control_inputs, redox_state=None):
        seen.update(control_inputs)
        return types.SimpleNamespace(
            status="ok",
            diagnostic={"evaporation_flux_kg_hr": {}},
        )

    sim._dispatch_only = _capture_dispatch
    _install_passthrough_vapour_batch(sim)
    equilibrium = types.SimpleNamespace(
        vapor_pressures_Pa={"Fe": 100.0},
        vapor_pressures_source={},
        activity_coefficients={},
        diagnostics={},
        liquid_fraction=1.0,
    )
    evaporation_module.EvaporationMixin._calculate_evaporation(sim, equilibrium)

    assert seen["overhead_partials_Pa"]["Fe"] == pytest.approx(
        sim._melt_headspace_composition_mbar["Fe"] * 100.0
    )
    assert seen["overhead_partials_Pa"]["Fe"] > 0.0
    assert seen["vapour_batch_flux_pressures_Pa"] == {"Fe": 100.0}


def test_controlled_o2_na_partial_uses_carrier_molar_flow():
    sim = _gas_train_sim()
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.background_gas_species = "Ar"
    # Premise: positive Ar carrier flow requires a positive Ar cover. Algebra:
    # the 0.4 mbar total minus 0.2 mbar O2 leaves 0.2 mbar background gas;
    # a mole fraction of one assigns that remainder to Ar. Units are mbar.
    # Limit: this is a positive-cover carrier-balance fixture, not zero cover.
    sim.melt.background_gas_mole_fraction = 1.0
    sim.melt.p_total_mbar = 0.4
    sim.melt.pO2_mbar = 0.2
    cover = sim.overhead_model.surface_cover_partials_Pa(sim.melt)
    carrier_molar_flow_mol_s = 0.01

    for rate_kg_hr in (0.009, 0.159, 0.0):
        flux = EvaporationFlux(
            species_kg_hr={"Na": rate_kg_hr} if rate_kg_hr else {},
            total_kg_hr=rate_kg_hr,
        )
        state = sim.overhead_model.surface_backpressure_partials(
            flux,
            sim.melt,
            sim.train,
            cover_partials_Pa=cover,
            carrier_molar_flow_mol_s=carrier_molar_flow_mol_s,
            species_formula_registry=sim.species_formula_registry,
            species_ids=("Na",),
        )
        na_molar_flow_mol_s = (
            rate_kg_hr / (MOLAR_MASS["Na"] / 1000.0) / 3600.0
        )
        # Premise: cover has 20 Pa Ar and 20 Pa O2, so inlet O2 flow is
        # n_sweep*pO2/pAr. Algebra: P_Na=40 Pa*n_Na/(n_sweep+nO2+n_Na).
        # Units are mol/s in the ratio and Pa after multiplying 40 Pa.
        # Limit: this is the one-species carrier-balance branch.
        inlet_o2_flow_mol_s = carrier_molar_flow_mol_s * 20.0 / 20.0
        expected_na_partial_Pa = 40.0 * na_molar_flow_mol_s / (
            carrier_molar_flow_mol_s
            + inlet_o2_flow_mol_s
            + na_molar_flow_mol_s
        )
        assert state["regime"] == "carrier_balance"
        assert state["partial_pressures_Pa"].get("Na", 0.0) == pytest.approx(
            expected_na_partial_Pa
        )
        assert state["partial_pressures_Pa"].get("Na", 0.0) < 20.0

    assert expected_na_partial_Pa == 0.0


def test_pn2_sweep_uses_flagged_default_carrier_throughput():
    from simulator.overhead import DEFAULT_PN2_SWEEP_CARRIER_MOLAR_FLOW_MOL_S

    sim = _gas_train_sim()
    sim.melt.atmosphere = Atmosphere.PN2_SWEEP
    sim.melt.p_total_mbar = 10.0
    sim.melt.pO2_mbar = 0.0
    cover = sim.overhead_model.surface_cover_partials_Pa(sim.melt)
    flux = EvaporationFlux(
        species_kg_hr={"Na": 0.009},
        total_kg_hr=0.009,
    )

    state = sim.overhead_model.surface_backpressure_partials(
        flux,
        sim.melt,
        sim.train,
        cover_partials_Pa=cover,
        species_formula_registry=sim.species_formula_registry,
        species_ids=("Na",),
    )
    na_molar_flow_mol_s = (
        0.009 / (MOLAR_MASS["Na"] / 1000.0) / 3600.0
    )
    expected_na_partial_Pa = 1000.0 * na_molar_flow_mol_s / (
        DEFAULT_PN2_SWEEP_CARRIER_MOLAR_FLOW_MOL_S
        + na_molar_flow_mol_s
    )

    assert state["regime"] == "carrier_balance"
    assert state["carrier_molar_flow_mol_s"] == pytest.approx(
        DEFAULT_PN2_SWEEP_CARRIER_MOLAR_FLOW_MOL_S
    )
    assert state["flags"] == [
        "molecular_long_tube_extrapolation", "sweep_throughput_defaulted",
    ]
    assert state["partial_pressures_Pa"]["Na"] == pytest.approx(
        expected_na_partial_Pa
    )
    expected_carrier_partial_Pa = 1000.0 * (
        DEFAULT_PN2_SWEEP_CARRIER_MOLAR_FLOW_MOL_S
        / (
            DEFAULT_PN2_SWEEP_CARRIER_MOLAR_FLOW_MOL_S
            + na_molar_flow_mol_s
        )
    )
    assert state["carrier_partial_pressure_Pa"] == pytest.approx(
        expected_carrier_partial_Pa
    )
    assert (
        state["carrier_partial_pressure_Pa"]
        + sum(state["partial_pressures_Pa"].values())
    ) == pytest.approx(sum(cover.values()))
    full_partials = sim.overhead_model.surface_balance_full_partials(
        sim.melt,
        cover,
        state["partial_pressures_Pa"],
        carrier_gas=state["carrier_gas"],
        carrier_molar_flow_mol_s=state["carrier_molar_flow_mol_s"],
        carrier_partial_pressure_Pa=state["carrier_partial_pressure_Pa"],
    )
    assert full_partials["N2"] == pytest.approx(expected_carrier_partial_Pa)
    assert sum(full_partials.values()) == pytest.approx(sum(cover.values()))
    committed_partials = sim._surface_backpressure_vector_for_flux(flux)
    assert committed_partials["N2"] == pytest.approx(
        expected_carrier_partial_Pa
    )
    assert committed_partials["Na"] == pytest.approx(expected_na_partial_Pa)
    assert sum(committed_partials.values()) == pytest.approx(sum(cover.values()))


def test_pn2_carrier_cover_is_replaced_by_fixed_total_balance_shares():
    sim = _gas_train_sim()
    sim.melt.atmosphere = Atmosphere.PN2_SWEEP
    sim.melt.p_total_mbar = 10.0
    sim.melt.pO2_mbar = 2.0
    cover = sim.overhead_model.surface_cover_partials_Pa(sim.melt)
    flux = EvaporationFlux(
        species_kg_hr={"Na": 0.009, "O2": 0.001},
        total_kg_hr=0.010,
    )
    state = sim.overhead_model.surface_backpressure_partials(
        flux,
        sim.melt,
        sim.train,
        cover_partials_Pa=cover,
        species_formula_registry=sim.species_formula_registry,
        species_ids=("Na", "O2"),
    )

    full_partials = sim.overhead_model.surface_balance_full_partials(
        sim.melt,
        cover,
        state["partial_pressures_Pa"],
        carrier_gas=state["carrier_gas"],
        carrier_molar_flow_mol_s=state["carrier_molar_flow_mol_s"],
        carrier_partial_pressure_Pa=state["carrier_partial_pressure_Pa"],
    )
    assert full_partials["O2"] == pytest.approx(
        state["partial_pressures_Pa"]["O2"]
    )
    assert full_partials["O2"] != pytest.approx(
        cover["O2"] + state["partial_pressures_Pa"]["O2"]
    )
    assert sum(full_partials.values()) == pytest.approx(sum(cover.values()))


def test_zero_pn2_carrier_throughput_uses_duct_balance():
    sim = _gas_train_sim()
    sim.melt.atmosphere = Atmosphere.PN2_SWEEP
    sim.melt.p_total_mbar = 10.0
    sim.melt.pO2_mbar = 0.0
    flux = EvaporationFlux(
        species_kg_hr={"Na": 0.009},
        total_kg_hr=0.009,
    )
    state = sim.overhead_model.surface_backpressure_partials(
        flux,
        sim.melt,
        sim.train,
        cover_partials_Pa=sim.overhead_model.surface_cover_partials_Pa(
            sim.melt
        ),
        carrier_molar_flow_mol_s=0.0,
        species_formula_registry=sim.species_formula_registry,
        species_ids=("Na",),
        carrier_gas="N2",
    )
    na_molar_flow_mol_s = (
        0.009 / (MOLAR_MASS["Na"] / 1000.0) / 3600.0
    )
    assert state["regime"] != "carrier_balance"
    assert state["partial_pressures_Pa"]["Na"] == pytest.approx(
        state["sink_pressures_Pa"]["Na"]
        + na_molar_flow_mol_s / state["conductance_mol_s_Pa"]["Na"]
    )


def _expected_duct_conductance(model, temperature, mass, upstream, downstream, kn):
    from simulator.transport_regime import dynamic_viscosity_sutherland_pa_s

    # Integrate Poiseuille over the pressure drop, then add molecular
    # speed times Knudsen's J (1 at vacuum). Divide m³/s by RT to get
    # mol/(s Pa), limited by sonic flow divided by ΔP. For d=.12 m
    # and L=1 m the transmission probability is .16.
    d, length = model.pipe_diameter_m, model.pipe_length_m
    area = math.pi * d**2 / 4
    rt = GAS_CONSTANT * temperature
    mean = (upstream + downstream) / 2
    viscosity = dynamic_viscosity_sutherland_pa_s(temperature)
    viscous = math.pi * d**4 * mean / (128 * viscosity * length)
    molecular = area * math.sqrt(8 * rt / (math.pi * mass)) / 4 * min(1., 4*d/(3*length))
    x = mean / (2 * upstream * kn)
    speed = viscous + molecular * (1 + 2.507*x) / (1 + 3.095*x)
    sonic = area * upstream * math.sqrt(1.3 / (rt * mass)) * (2/2.3)**(2.3/.6)
    return min(speed / rt, sonic / (upstream - downstream))


def test_c3_na_backpressure_keeps_defaulted_duct():
    """C3_NA is not the crown. The same cover stays on the defaulted duct."""

    from simulator.config import DEFAULT_DATA_DIR, load_config_bundle

    config = load_config_bundle(DEFAULT_DATA_DIR)
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        config.setpoints,
        config.feedstocks,
        config.vapor_pressures,
    )
    sim.load_batch("lunar_mare_low_ti", mass_kg=100.0)
    sim._get_turbine_spec()
    sim.melt.campaign = CampaignPhase.C3_NA
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.p_total_mbar = 0.2
    sim.melt.pO2_mbar = 0.2
    sim.melt.temperature_C = 1500.0
    cover = sim.overhead_model.surface_cover_partials_Pa(sim.melt)

    def _fixed_rate_boundary(rate_kg_hr):
        flux = EvaporationFlux(
            species_kg_hr={"Na": rate_kg_hr},
            total_kg_hr=rate_kg_hr,
        )
        guess_Pa = 0.0
        for _ in range(48):
            state = sim.overhead_model.surface_backpressure_partials(
                flux,
                sim.melt,
                sim.train,
                cover_partials_Pa=cover,
                partial_pressure_guess_Pa={"Na": guess_Pa},
                vapor_pressure_data=sim.vapor_pressures,
                species_formula_registry=sim.species_formula_registry,
                species_ids=("Na",),
                carrier_gas=sim._resolve_condensation_carrier_gas(),
            )
            next_guess_Pa = state["partial_pressures_Pa"]["Na"]
            if abs(next_guess_Pa - guess_Pa) <= 1.0e-11:
                return state
            guess_Pa = next_guess_Pa
        raise AssertionError("fixed-rate staged Na boundary did not converge")

    low_rate = _fixed_rate_boundary(0.009)
    high_rate = _fixed_rate_boundary(0.159)
    assert low_rate["regime"] == high_rate["regime"] == "transitional"
    assert low_rate["geometry_defaulted"] is True
    assert low_rate["flags"] == [
        "transitional_flow", "molecular_long_tube_extrapolation", "defaulted_duct_geometry",
        "sink_pressure_extrapolation",
        "sink_peq_unavailable",
    ]
    assert low_rate["sink_peq_unavailable"] == [{
        "species": "Na",
        "chosen_stage_key": "stage_4_alkali_mg_cyclone",
    }]
    assert high_rate["sink_peq_unavailable"] == (
        low_rate["sink_peq_unavailable"]
    )
    for state in (low_rate, high_rate):
        na_sink_flag = state["sink_extrapolations_by_species"]["Na"]
        assert na_sink_flag["flag"] == "sink_pressure_extrapolation"
        assert na_sink_flag["species"] == "Na"
        assert "Browning and Potter" in na_sink_flag["vapour_pressure_source"]
        assert na_sink_flag["certified_temperature_band_K"] == (864.0, 2499.0)
        assert na_sink_flag["temperature_evaluated_K"] == pytest.approx(523.15)
    assert low_rate["sink_pressures_Pa"]["Na"] == pytest.approx(
        0.2692418612, abs=1.0e-9
    )
    assert high_rate["sink_pressures_Pa"]["Na"] == pytest.approx(
        low_rate["sink_pressures_Pa"]["Na"]
    )
    temperature_K = sim.melt.temperature_C + 273.15
    for state, rate in ((low_rate, 0.009), (high_rate, 0.159)):
        sink = state["sink_pressures_Pa"]["Na"]
        pressure = state["partial_pressures_Pa"]["Na"]
        conductance = _expected_duct_conductance(
            sim.overhead_model, temperature_K, MOLAR_MASS["Na"] / 1000,
            sum(cover.values()) + pressure, sink, state["knudsen_number"],
        )
        assert state["conductance_mol_s_Pa"]["Na"] == pytest.approx(
            conductance, rel=1.0e-6
        )
        mol_s = rate / (MOLAR_MASS["Na"] / 1000.0) / 3600.0
        assert pressure == pytest.approx(sink + mol_s / conductance, rel=1.0e-6)
    assert sim.overhead_model.pipe_geometry_defaulted is True


def _prepare_c3_duct_hour(sim):
    """C3_NA on controlled oxygen. No carrier, and not the crown."""

    sim.melt.campaign = CampaignPhase.C3_NA
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.p_total_mbar = 0.2
    sim.melt.pO2_mbar = 0.2
    sim.melt.temperature_C = 1500.0
    return sim


def _duct_backpressure(
    sim,
    species,
    *,
    equilibrium_Pa=None,
    rate_kg_hr=1.0e-3,
    committed_overhead_mol=None,
    carrier_gas=None,
):
    cover = sim.overhead_model.surface_cover_partials_Pa(sim.melt)
    flux = EvaporationFlux(
        species_kg_hr={species: rate_kg_hr},
        total_kg_hr=rate_kg_hr,
    )
    equilibrium = {}
    if equilibrium_Pa is not None:
        equilibrium["equilibrium_pressures_Pa"] = {species: equilibrium_Pa}
    if carrier_gas is None:
        carrier_gas = sim._resolve_condensation_carrier_gas()
    state = sim.overhead_model.surface_backpressure_partials(
        flux,
        sim.melt,
        sim.train,
        cover_partials_Pa=cover,
        vapor_pressure_data=sim.vapor_pressures,
        species_formula_registry=sim.species_formula_registry,
        species_ids=(species,),
        carrier_gas=carrier_gas,
        committed_overhead_mol=committed_overhead_mol,
        **equilibrium,
    )
    return state, cover


def _stage_for_key(sim, stage_key):
    from simulator.condensation_routing import stage_key_for_stage

    for stage in sim.train.stages:
        resolved = stage_key_for_stage(
            stage, include_collector_fallback=True,
        )
        if resolved == stage_key:
            return stage
    raise AssertionError(stage_key)


def _cold_end_saturation_pa(sim, stage, species, wall_pO2_Pa):
    from simulator.condensation import (
        _antoine_psat_pa,
        _stage_cold_end_temperature_K,
    )

    temperature_K = _stage_cold_end_temperature_K(stage)
    pressure = _antoine_psat_pa(
        species,
        temperature_K,
        vapor_pressure_data=sim.vapor_pressures,
        enforce_hot_train_applicability=False,
        wall_pO2_Pa=wall_pO2_Pa,
    )
    return temperature_K, float(pressure)


def _series_flux_mol_s(sim, species, sink_Pa, equilibrium_Pa):
    """Series root at a fixed sink. K and C are the test's, not the duct's."""

    area_m2 = float(sim.melt.melt_surface_area_m2)
    molar_mass_kg_mol = MOLAR_MASS[species] / 1000.0
    interface_K = 5.0e-6
    escape = 1.0e-3
    record = {
        "species": species,
        "sink_Pa": sink_Pa,
        "p_eq_ref_Pa": equilibrium_Pa,
        "p_o2_exponent": 0.0,
        "p_o2_ref_Pa": 1.0,
        "r_interface": area_m2 / (interface_K * molar_mass_kg_mol),
        "r_melt": 0.0,
        "r_gas": 0.0,
        "molar_mass_kg_mol": molar_mass_kg_mol,
        "nu_o2": 0.0,
    }
    flow_mol_s, partial_Pa, term = sim.overhead_model._surface_inner_flux_mol_s(
        record,
        total_pressure_Pa=20.0,
        oxygen_partial_Pa=0.0,
        escape_conductance_mol_s_Pa=escape,
        area_m2=area_m2,
        reference_film_pressure_Pa=1.0,
    )
    if equilibrium_Pa > sink_Pa:
        expected = (
            interface_K * escape * (equilibrium_Pa - sink_Pa)
            / (interface_K + escape)
        )
    else:
        expected = 0.0
    return flow_mol_s, partial_Pa, term, expected


def test_duct_sink_uses_first_stage_that_can_capture_na():
    """Na at 0.03 Pa skips the 250 C collector and sinks on the K trap.

    The designated collector's cold-end Psat is above that partial, so
    the series root at the designated sink is q = 0. The first colder
    stage in visit order is below P_eq, so q is positive and the hour
    flags the stage change. Callers that omit P_eq keep the collector.
    """

    from simulator.condensation import stage_visit_key
    from simulator.condensation_routing import stage_key_for_stage
    from simulator.core import DEGRADED_PATH_ENGAGEMENT_KEYS

    sim = _prepare_c3_duct_hour(_c4_crown_simulator())
    equilibrium_Pa = 0.03
    state, cover = _duct_backpressure(
        sim, "Na", equilibrium_Pa=equilibrium_Pa,
    )
    assert state["regime"] not in {"crown_capture", "carrier_balance"}
    wall_pO2_Pa = cover.get("O2")
    collector = _stage_for_key(sim, "stage_4_alkali_mg_cyclone")
    trap = _stage_for_key(sim, "stage_4b_k_trap")
    collector_T, collector_psat = _cold_end_saturation_pa(
        sim, collector, "Na", wall_pO2_Pa,
    )
    trap_T, trap_psat = _cold_end_saturation_pa(
        sim, trap, "Na", wall_pO2_Pa,
    )
    assert collector_T == pytest.approx(523.15)
    assert collector_psat == pytest.approx(0.2692418612, abs=1.0e-9)
    assert collector_psat > equilibrium_Pa
    assert trap_T == pytest.approx(313.15)
    assert trap_psat < equilibrium_Pa
    # Visit order: the collector is the stage immediately before the trap.
    ordered = sorted(sim.train.active_stages, key=stage_visit_key)
    keys = [
        stage_key_for_stage(stage, include_collector_fallback=True)
        for stage in ordered
    ]
    collector_index = keys.index("stage_4_alkali_mg_cyclone")
    assert keys[collector_index + 1] == "stage_4b_k_trap"
    assert state["sink_pressures_Pa"]["Na"] == pytest.approx(
        trap_psat, rel=1.0e-12,
    )
    assert state["sink_pressures_Pa"]["Na"] < equilibrium_Pa
    row = state["sink_stage_differs_from_designated"]
    assert row == [{
        "species": "Na",
        "designated_stage_key": "stage_4_alkali_mg_cyclone",
        "chosen_stage_key": "stage_4b_k_trap",
    }]
    assert "sink_stage_differs_from_designated" in state["flags"]
    assert "sink_stage_differs_from_designated" not in (
        DEGRADED_PATH_ENGAGEMENT_KEYS
    )
    assert state["sink_peq_unavailable"] == []
    assert "sink_peq_unavailable" not in state["flags"]
    assert state["crown_wall_pO2_zero_limit"] == []
    assert "crown_wall_pO2_zero_limit" not in state["flags"]
    assert state["sink_wall_pO2_unavailable"] == []
    assert "sink_wall_pO2_unavailable" not in state["flags"]
    flow, _partial, _term, expected = _series_flux_mol_s(
        sim, "Na", state["sink_pressures_Pa"]["Na"], equilibrium_Pa,
    )
    assert expected > 0.0
    assert flow == pytest.approx(expected, rel=1.0e-12)
    designated_flow, _, _, designated_expected = _series_flux_mol_s(
        sim, "Na", collector_psat, equilibrium_Pa,
    )
    assert designated_expected == 0.0
    assert designated_flow == 0.0


def test_duct_sink_keeps_fe_on_its_designated_condenser():
    """Fe at 0.1 Pa stops on stage 1. That stage is a new duct value.

    Before the walk, stage 1 stored no stage_key, so Fe's duct sink
    was 0. Stage 1 is not an unchanged result. Stage 0 is hotter than
    0.1 Pa. The designated-stage lookup without P_eq still reads the
    stored ``stage_key``, so that legacy sink stays the pumped exhaust.
    The walk resolves ``stage_1_fe_condenser`` and uses its cold-end
    Psat. Chosen equals designated, so the hour is not flagged.
    """

    sim = _prepare_c3_duct_hour(_c4_crown_simulator())
    equilibrium_Pa = 0.1
    state, cover = _duct_backpressure(
        sim, "Fe", equilibrium_Pa=equilibrium_Pa,
    )
    wall_pO2_Pa = cover.get("O2")
    hot_duct = _stage_for_key(sim, "stage_0_hot_duct")
    condenser = _stage_for_key(sim, "stage_1_fe_condenser")
    _hot_T, hot_psat = _cold_end_saturation_pa(
        sim, hot_duct, "Fe", wall_pO2_Pa,
    )
    condenser_T, condenser_psat = _cold_end_saturation_pa(
        sim, condenser, "Fe", wall_pO2_Pa,
    )
    assert hot_psat > equilibrium_Pa
    assert condenser_psat < equilibrium_Pa
    assert condenser_T == pytest.approx(1373.15)
    assert state["sink_pressures_Pa"]["Fe"] == pytest.approx(
        condenser_psat, rel=1.0e-12,
    )
    assert state["sink_stage_differs_from_designated"] == []
    assert "sink_stage_differs_from_designated" not in state["flags"]
    assert state["sink_peq_unavailable"] == []
    assert "sink_peq_unavailable" not in state["flags"]
    assert state["crown_wall_pO2_zero_limit"] == []
    assert "crown_wall_pO2_zero_limit" not in state["flags"]
    assert state["sink_wall_pO2_unavailable"] == []
    assert "sink_wall_pO2_unavailable" not in state["flags"]
    flow, _partial, _term, expected = _series_flux_mol_s(
        sim, "Fe", state["sink_pressures_Pa"]["Fe"], equilibrium_Pa,
    )
    assert expected > 0.0
    assert flow == pytest.approx(expected, rel=1.0e-12)
    legacy, _legacy_cover = _duct_backpressure(sim, "Fe")
    assert legacy["sink_pressures_Pa"]["Fe"] == 0.0
    assert legacy["sink_stage_differs_from_designated"] == []
    assert legacy["sink_peq_unavailable"] == [{
        "species": "Fe",
        "chosen_stage_key": "pumped_exhaust",
    }]
    assert "sink_peq_unavailable" in legacy["flags"]


def test_duct_sink_absent_from_supplied_peq_map_is_pumped_exhaust():
    """A flowing species left out of a supplied P_eq map is not given
    the designated collector. A value that does not parse is the same
    miss. Both publish sink 0, the pumped-exhaust key, and the hour
    flag. q stays positive.
    """

    from simulator.core import DEGRADED_PATH_ENGAGEMENT_KEYS
    from simulator.overhead import PUMPED_EXHAUST_STAGE_KEY

    sim = _prepare_c3_duct_hour(_c4_crown_simulator())
    cover = sim.overhead_model.surface_cover_partials_Pa(sim.melt)
    collector = _stage_for_key(sim, "stage_4_alkali_mg_cyclone")
    _collector_T, collector_psat = _cold_end_saturation_pa(
        sim, collector, "Na", cover.get("O2"),
    )
    assert collector_psat > 0.03

    def _na_state(equilibrium):
        flux = EvaporationFlux(
            species_kg_hr={"Na": 1.0e-3},
            total_kg_hr=1.0e-3,
        )
        return sim.overhead_model.surface_backpressure_partials(
            flux,
            sim.melt,
            sim.train,
            cover_partials_Pa=cover,
            vapor_pressure_data=sim.vapor_pressures,
            species_formula_registry=sim.species_formula_registry,
            species_ids=("Na",),
            carrier_gas=sim._resolve_condensation_carrier_gas(),
            equilibrium_pressures_Pa=equilibrium,
        )

    for equilibrium in ({"K": 0.03}, {"Na": "not-a-pressure"}):
        state = _na_state(equilibrium)
        assert state["sink_pressures_Pa"]["Na"] == 0.0
        assert state["sink_peq_unavailable"] == [{
            "species": "Na",
            "chosen_stage_key": PUMPED_EXHAUST_STAGE_KEY,
        }]
        assert "sink_peq_unavailable" in state["flags"]
        assert "sink_peq_unavailable" not in DEGRADED_PATH_ENGAGEMENT_KEYS
        assert state["sink_stage_differs_from_designated"] == []
        flow, _partial, _term, expected = _series_flux_mol_s(
            sim, "Na", 0.0, 0.03,
        )
        assert expected > 0.0
        assert flow == pytest.approx(expected, rel=1.0e-12)


def test_duct_sink_is_pumped_exhaust_when_no_stage_captures():
    """A partial below every cold end uses the pumped-exhaust sink."""

    from simulator.condensation import stage_visit_key
    from simulator.overhead import PUMPED_EXHAUST_STAGE_KEY

    sim = _prepare_c3_duct_hour(_c4_crown_simulator())
    assert PUMPED_EXHAUST_STAGE_KEY == "pumped_exhaust"
    cover = sim.overhead_model.surface_cover_partials_Pa(sim.melt)
    wall_pO2_Pa = cover.get("O2")
    coldest = min(
        _cold_end_saturation_pa(sim, stage, "Na", wall_pO2_Pa)[1]
        for stage in sorted(sim.train.active_stages, key=stage_visit_key)
    )
    assert coldest > 1.0e-12
    equilibrium_Pa = coldest * 1.0e-3
    state, _cover = _duct_backpressure(
        sim, "Na", equilibrium_Pa=equilibrium_Pa,
    )
    assert state["sink_pressures_Pa"]["Na"] == 0.0
    assert state["sink_stage_differs_from_designated"] == [{
        "species": "Na",
        "designated_stage_key": "stage_4_alkali_mg_cyclone",
        "chosen_stage_key": "pumped_exhaust",
    }]
    assert "sink_stage_differs_from_designated" in state["flags"]
    assert state["sink_peq_unavailable"] == []
    flow, _partial, _term, expected = _series_flux_mol_s(
        sim, "Na", 0.0, equilibrium_Pa,
    )
    assert expected > 0.0
    assert flow == pytest.approx(expected, rel=1.0e-12)


def _duct_species_state(
    sim,
    rates_kg_hr,
    equilibrium_Pa,
    *,
    cover=None,
    committed_overhead_mol=None,
):
    if cover is None:
        cover = sim.overhead_model.surface_cover_partials_Pa(sim.melt)
    total = sum(rates_kg_hr.values())
    return sim.overhead_model.surface_backpressure_partials(
        EvaporationFlux(species_kg_hr=dict(rates_kg_hr), total_kg_hr=total),
        sim.melt,
        sim.train,
        cover_partials_Pa=cover,
        vapor_pressure_data=sim.vapor_pressures,
        species_formula_registry=sim.species_formula_registry,
        species_ids=tuple(rates_kg_hr),
        carrier_gas=sim._resolve_condensation_carrier_gas(),
        equilibrium_pressures_Pa=dict(equilibrium_Pa),
        committed_overhead_mol=committed_overhead_mol,
    )


def test_duct_cro2_known_zero_wall_po2_publishes_crown_zero_limit():
    """A known O2 mol of 0 publishes the crown release limit.

    An absent O2 key with a zero setpoint is unknown. The cover
    builder drops the non-positive partial, the walk stores None,
    and CrO2 is flagged sink_wall_pO2_unavailable at sink 0. An
    explicit cover entry of 0.0 Pa without a mol key is the same
    unknown. Passing committed overhead mol {"O2": 0.0} is a known
    n == 0: the first visit-order stage captures at
    sys.float_info.min and the hour publishes that zero-limit row.
    Fe has no oxygen wall route, so a zero cover does not move its
    sink.
    """

    from simulator.condensation import stage_visit_key
    from simulator.condensation_routing import stage_key_for_stage
    from simulator.overhead import SINK_WALL_PO2_UNAVAILABLE_DETAIL

    sim = _prepare_c3_duct_hour(_c4_crown_simulator())
    sim.melt.pO2_mbar = 0.0
    equilibrium_Pa = 1.0
    absent, cover = _duct_backpressure(
        sim, "CrO2", equilibrium_Pa=equilibrium_Pa,
    )
    assert "O2" not in cover
    assert absent["status"] == "ok"
    assert absent["duct_wall_pO2_Pa"] is None
    assert absent["sink_pressures_Pa"]["CrO2"] == 0.0
    assert absent["sink_wall_pO2_unavailable"] == [{
        "species": "CrO2",
        "chosen_stage_key": "pumped_exhaust",
        "detail": SINK_WALL_PO2_UNAVAILABLE_DETAIL,
    }]
    assert "sink_wall_pO2_unavailable" in absent["flags"]
    assert absent["crown_wall_pO2_zero_limit"] == []
    assert "crown_wall_pO2_zero_limit" not in absent["flags"]
    assert absent["sink_stage_differs_from_designated"] == []
    absent_flow, _partial, _term, absent_expected = _series_flux_mol_s(
        sim, "CrO2", 0.0, equilibrium_Pa,
    )
    assert absent_expected > 0.0
    assert absent_flow == pytest.approx(absent_expected, rel=1.0e-12)

    explicit = _duct_species_state(
        sim,
        {"CrO2": 1.0e-3},
        {"CrO2": equilibrium_Pa},
        cover={**cover, "O2": 0.0},
    )
    assert explicit["duct_wall_pO2_Pa"] is None
    assert explicit["sink_pressures_Pa"]["CrO2"] == 0.0
    assert explicit["sink_wall_pO2_unavailable"] == [{
        "species": "CrO2",
        "chosen_stage_key": "pumped_exhaust",
        "detail": SINK_WALL_PO2_UNAVAILABLE_DETAIL,
    }]
    assert explicit["crown_wall_pO2_zero_limit"] == []

    state, _known_cover = _duct_backpressure(
        sim,
        "CrO2",
        equilibrium_Pa=equilibrium_Pa,
        committed_overhead_mol={"O2": 0.0},
    )
    assert state["status"] == "ok"
    assert state["duct_wall_pO2_Pa"] == 0.0
    assert state["sink_pressures_Pa"]["CrO2"] == sys.float_info.min
    ordered = sorted(sim.train.active_stages, key=stage_visit_key)
    keys = [
        stage_key_for_stage(stage, include_collector_fallback=True)
        for stage in ordered
    ]
    assert keys[0] == "stage_0_hot_duct"
    assert state["sink_stage_differs_from_designated"] == [{
        "species": "CrO2",
        "designated_stage_key": "stage_2_cr_oxide_harvest",
        "chosen_stage_key": "stage_0_hot_duct",
    }]
    assert "sink_stage_differs_from_designated" in state["flags"]
    zero_rows = state["crown_wall_pO2_zero_limit"]
    assert len(zero_rows) == 1
    assert zero_rows[0]["species"] == "CrO2"
    assert zero_rows[0]["reaction_id"] == "reductive"
    assert zero_rows[0]["oxygen_stoichiometry"] == pytest.approx(-0.25)
    assert zero_rows[0]["outcome"] == "full_capture"
    assert "crown_wall_pO2_zero_limit" in state["flags"]
    assert state["sink_wall_pO2_unavailable"] == []
    assert "sink_wall_pO2_unavailable" not in state["flags"]
    flow, _partial, _term, expected = _series_flux_mol_s(
        sim, "CrO2", sys.float_info.min, equilibrium_Pa,
    )
    assert expected > 0.0
    assert flow == pytest.approx(expected, rel=1.0e-12)

    sim.melt.pO2_mbar = 0.2
    priced, _priced_cover = _duct_backpressure(
        sim, "Fe", equilibrium_Pa=0.1,
    )
    sim.melt.pO2_mbar = 0.0
    zero_fe, _zero_cover = _duct_backpressure(
        sim, "Fe", equilibrium_Pa=0.1,
    )
    assert zero_fe["sink_pressures_Pa"]["Fe"] == pytest.approx(
        priced["sink_pressures_Pa"]["Fe"], rel=1.0e-12,
    )
    assert zero_fe["crown_wall_pO2_zero_limit"] == []
    assert zero_fe["sink_stage_differs_from_designated"] == []


def test_duct_cro2_unavailable_wall_po2_flags_species_and_keeps_fe():
    """An unavailable wall pO2 refuses CrO2 only. The hour completes.

    The cover is unavailable and this hour has no committed overhead
    O2. Sink 0 is the pumped-exhaust bound, so q is positive and the
    flag says that bound overstates this species. Fe has no oxygen
    wall route, so its cold-end Psat is the priced stage-1 value.
    """

    from simulator.core import DEGRADED_PATH_ENGAGEMENT_KEYS
    from simulator.overhead import SINK_WALL_PO2_UNAVAILABLE_DETAIL

    sim = _prepare_c3_duct_hour(_c4_crown_simulator())
    priced_fe, _cover = _duct_backpressure(sim, "Fe", equilibrium_Pa=0.1)
    sim.melt.pO2_mbar = None
    state = _duct_species_state(
        sim,
        {"CrO2": 1.0e-3, "Fe": 1.0e-3},
        {"CrO2": 1.0, "Fe": 0.1},
    )
    assert state["status"] == "ok"
    assert state["sink_pressures_Pa"]["CrO2"] == 0.0
    assert state["sink_wall_pO2_unavailable"] == [{
        "species": "CrO2",
        "chosen_stage_key": "pumped_exhaust",
        "detail": SINK_WALL_PO2_UNAVAILABLE_DETAIL,
    }]
    assert "sink_wall_pO2_unavailable" in state["flags"]
    assert "sink_wall_pO2_unavailable" not in DEGRADED_PATH_ENGAGEMENT_KEYS
    assert state["sink_stage_differs_from_designated"] == []
    assert state["crown_wall_pO2_zero_limit"] == []
    assert "crown_wall_pO2_zero_limit" not in state["flags"]
    flow, _partial, _term, expected = _series_flux_mol_s(
        sim, "CrO2", 0.0, 1.0,
    )
    assert expected > 0.0
    assert flow == pytest.approx(expected, rel=1.0e-12)
    assert state["sink_pressures_Pa"]["Fe"] == pytest.approx(
        priced_fe["sink_pressures_Pa"]["Fe"], rel=1.0e-12,
    )
    assert "Fe" not in {
        row["species"] for row in state["sink_wall_pO2_unavailable"]
    }


def _duct_condenser_inlet_oxygen_pa(
    sim,
    rate_kg_hr,
    *,
    species_partial_mbar=None,
    carrier_gas=None,
):
    """Route the duct flux on the committed-oxygen path.

    The species map has no O2 key. ``species_partial_mbar`` is the
    vapour inlet. A partial below the chamber total leaves a carrier
    remainder when ``carrier_gas`` is not O2.
    """

    model = sim.condensation_model
    total_mbar = float(sim.melt.p_total_mbar)
    if species_partial_mbar is None:
        species_partial_mbar = {"CrO2": total_mbar}
    if carrier_gas is None:
        carrier_gas = sim._resolve_condensation_carrier_gas()
    diameters = {
        str(stage): float(value)
        for stage, value in sim.overhead_model.stage_hydraulic_diameter_m.items()
        if float(value) > 0.0
    }
    model.configure_operating_conditions(
        wall_temperature_C=1500.0,
        overhead_pressure_mbar=total_mbar,
        species_partial_pressures_mbar=dict(species_partial_mbar),
        pipe_diameter_m=sim.overhead_model.pipe_diameter_m,
        gas_temperature_C=1500.0,
        stage_area_m2_by_stage=sim.overhead_model.stage_area_m2_by_stage(),
        stage_hydraulic_diameter_m_by_stage=diameters or None,
        carrier_gas=carrier_gas,
        campaign_name="C3_NA",
    )
    assert "O2" not in model.species_partial_pressures_mbar
    model.route(
        EvaporationFlux(
            species_kg_hr={"CrO2": rate_kg_hr},
            total_kg_hr=rate_kg_hr,
        ),
        sim.melt,
    )
    assert "O2" not in model.species_partial_pressures_mbar
    history = model.operating_history[-1]
    assert history["mixture_input_path"] == "committed_oxygen_with_transport_carrier"
    return history["inlet_species_partial_pressures_pa"]["O2"]


def _headspace_stock_pa(sim, o2_mol):
    """n R T / V in Pa, from the headspace volume and temperature.

    The ledger helper returns bar, ``n R T / (V * 1e5)``. Pascals are
    that value times 1e5. The direct quotient is the same pressure.
    Neither number is the chamber command.
    """

    volume_m3 = sim._headspace_volume_m3()
    temperature_K = sim._headspace_temperature_K()
    assert volume_m3 > 0.0
    assert temperature_K > 0.0
    stock_pa = PA_PER_BAR * (
        float(o2_mol) * GAS_CONSTANT * temperature_K
        / (volume_m3 * PA_PER_BAR)
    )
    direct_pa = float(o2_mol) * GAS_CONSTANT * temperature_K / volume_m3
    assert stock_pa == pytest.approx(direct_pa, rel=1.0e-12, abs=0.0)
    return stock_pa


def _committed_hour_stock_pa(sim, loaded_mol):
    """nRT/V of the mol stored before this hour's vapour credit.

    The snapshot is that committed stock. A debit booked earlier in
    the hour, when the account can fund it, has already left the
    headspace. The loaded amount is not the partial.
    """

    committed_mol = sim.melt._hour_wall_oxygen_cache[0][1]
    assert committed_mol > 0.0
    assert (
        committed_mol < loaded_mol
        or committed_mol == pytest.approx(loaded_mol)
    )
    return _headspace_stock_pa(sim, committed_mol)


def test_duct_cro2_committed_oxygen_matches_condenser_inlet_partial():
    """Cover 0.0 and 1 kg committed O2 share one stored stock pressure.

    The partial is nRT/V of that stock. The commanded total is
    0.2 mbar and is not the partial. The walk and route() both read
    the stored value. CrO2 is not full-captured at stage_0_hot_duct.
    """

    sim = _prepare_c3_duct_hour(_c4_crown_simulator())
    sim.melt.pO2_mbar = 0.0
    sim.melt.p_total_mbar = 0.2
    sim.atom_ledger.load_external(
        "process.overhead_gas",
        {"O2": 1.0},
        source="test committed overhead oxygen",
        material_origin="feedstock",
    )
    snapshot = sim.atom_ledger.physical_mol_by_account("process.overhead_gas")
    assert snapshot["O2"] > 0.0
    rate_kg_hr = 1.0
    equilibrium_Pa = 1.0
    # 0.05 mbar × 100 = 5 Pa. The chamber is 0.2 mbar × 100 = 20 Pa.
    cro2_partial_mbar = 0.05
    state, cover = _duct_backpressure(
        sim,
        "CrO2",
        equilibrium_Pa=equilibrium_Pa,
        rate_kg_hr=rate_kg_hr,
        committed_overhead_mol=snapshot,
        carrier_gas="N2",
    )
    assert "O2" not in cover
    assert "O2" not in state["partial_pressures_Pa"]
    assert state["status"] == "ok"
    assert state["sink_pressures_Pa"]["CrO2"] != sys.float_info.min
    assert state["crown_wall_pO2_zero_limit"] == []
    assert "crown_wall_pO2_zero_limit" not in state["flags"]
    assert state["sink_wall_pO2_unavailable"] == []
    full_capture_at_hot_duct = (
        state["sink_stage_differs_from_designated"] == [{
            "species": "CrO2",
            "designated_stage_key": "stage_2_cr_oxide_harvest",
            "chosen_stage_key": "stage_0_hot_duct",
        }]
        and state["sink_pressures_Pa"]["CrO2"] == sys.float_info.min
    )
    assert not full_capture_at_hot_duct
    walk_pa = state["duct_wall_pO2_Pa"]
    inlet_pa = _duct_condenser_inlet_oxygen_pa(
        sim,
        rate_kg_hr,
        species_partial_mbar={"CrO2": cro2_partial_mbar},
        carrier_gas="N2",
    )
    stock_pa = _headspace_stock_pa(sim, snapshot["O2"])
    assert stock_pa > 20.0
    assert stock_pa != pytest.approx(sim.melt.p_total_mbar * 100.0)
    assert walk_pa == stock_pa
    assert inlet_pa == stock_pa
    assert walk_pa == inlet_pa
    history = sim.condensation_model.operating_history[-1]
    assert history["wall_pO2_Pa"] == stock_pa
    assert history["stream_po2_pa"] == stock_pa


def test_duct_cro2_positive_cover_and_empty_overhead_is_the_setpoint():
    """A 0.2 mbar cover over an empty account is 20 Pa, not an exact zero.

    The setpoint is virtual headspace capacity. It is not a 0 mol key
    on the overhead snapshot, and CrO2 is not full-captured at
    stage_0_hot_duct.
    """

    sim = _prepare_c3_duct_hour(_c4_crown_simulator())
    assert sim.melt.pO2_mbar == pytest.approx(0.2)
    equilibrium_Pa = 1.0
    state, cover = _duct_backpressure(
        sim, "CrO2", equilibrium_Pa=equilibrium_Pa,
    )
    assert cover.get("O2") == pytest.approx(20.0)
    assert state["duct_wall_pO2_Pa"] == pytest.approx(20.0)
    assert state["sink_pressures_Pa"]["CrO2"] != sys.float_info.min
    full_capture_at_hot_duct = (
        state["sink_stage_differs_from_designated"] == [{
            "species": "CrO2",
            "designated_stage_key": "stage_2_cr_oxide_harvest",
            "chosen_stage_key": "stage_0_hot_duct",
        }]
        and state["sink_pressures_Pa"]["CrO2"] == sys.float_info.min
    )
    assert not full_capture_at_hot_duct
    assert state["crown_wall_pO2_zero_limit"] == []
    assert "crown_wall_pO2_zero_limit" not in state["flags"]
    inlet_pa = _duct_condenser_inlet_oxygen_pa(sim, 1.0e-3)
    assert inlet_pa == pytest.approx(20.0)
    assert state["duct_wall_pO2_Pa"] == pytest.approx(inlet_pa, rel=0.0, abs=0.0)
    assert "O2" not in sim.condensation_model.species_partial_pressures_mbar
    assert "O2" not in sim.condensation_model.retained_vapor_mol


def test_duct_wall_po2_is_the_larger_of_setpoint_and_committed_share():
    """A 20 Pa cover floors a small stock and does not cap a large one.

    The chamber is 10 mbar, 1000 Pa. That command is not the partial.
    A committed stock is nRT/V. The wall is the larger of that stock
    and the control floor. A known 0 cover has floor 0, so the wall
    is the stock alone.
    """

    sim = _prepare_c3_duct_hour(_c4_crown_simulator())
    sim.melt.p_total_mbar = 10.0
    sim.melt.pO2_mbar = 0.2
    sim.atom_ledger.load_external(
        "process.overhead_gas",
        {"O2": 1.0},
        source="test committed overhead oxygen",
        material_origin="feedstock",
    )
    above_snapshot = sim.atom_ledger.physical_mol_by_account(
        "process.overhead_gas"
    )
    above, _cover = _duct_backpressure(
        sim,
        "CrO2",
        equilibrium_Pa=1.0,
        rate_kg_hr=0.0,
        committed_overhead_mol=above_snapshot,
    )
    above_stock_pa = _headspace_stock_pa(sim, above_snapshot["O2"])
    above_floor_pa = sim._headspace_control_floor_pO2_bar() * PA_PER_BAR
    assert above_floor_pa == pytest.approx(20.0)
    assert above_stock_pa > above_floor_pa
    assert above_stock_pa != pytest.approx(1000.0)
    assert above["duct_wall_pO2_Pa"] == above_stock_pa
    assert above["duct_wall_pO2_Pa"] > 20.0

    below_sim = _prepare_c3_duct_hour(_c4_crown_simulator())
    below_sim.melt.p_total_mbar = 10.0
    below_sim.melt.pO2_mbar = 0.2
    below_sim.atom_ledger.load_external(
        "process.overhead_gas",
        {"O2": 1.0e-4},
        source="test committed overhead oxygen below the cover",
        material_origin="feedstock",
    )
    below_snapshot = below_sim.atom_ledger.physical_mol_by_account(
        "process.overhead_gas"
    )
    assert below_snapshot["O2"] > 0.0
    below, _cover = _duct_backpressure(
        below_sim,
        "CrO2",
        equilibrium_Pa=1.0,
        rate_kg_hr=1.0,
        committed_overhead_mol=below_snapshot,
    )
    below_stock_pa = _headspace_stock_pa(
        below_sim, below_snapshot["O2"],
    )
    below_floor_pa = (
        below_sim._headspace_control_floor_pO2_bar() * PA_PER_BAR
    )
    assert below_floor_pa == pytest.approx(20.0)
    assert below["duct_wall_pO2_Pa"] == max(below_floor_pa, below_stock_pa)
    assert below["duct_wall_pO2_Pa"] != pytest.approx(1000.0)
    uncovered = _prepare_c3_duct_hour(_c4_crown_simulator())
    uncovered.melt.p_total_mbar = 10.0
    uncovered.melt.pO2_mbar = 0.0
    vacuum, _uncovered_cover = _duct_backpressure(
        uncovered,
        "CrO2",
        equilibrium_Pa=1.0,
        rate_kg_hr=1.0,
        committed_overhead_mol=below_snapshot,
    )
    vacuum_stock_pa = _headspace_stock_pa(uncovered, below_snapshot["O2"])
    assert uncovered._headspace_control_floor_pO2_bar() == 0.0
    assert vacuum["duct_wall_pO2_Pa"] == vacuum_stock_pa
    assert vacuum["duct_wall_pO2_Pa"] != pytest.approx(1000.0)


def _route_mass_kg(result, species):
    condensed = float(result.condensed_for_species(species))
    wall = float(result.wall_deposit_by_species.get(species, 0.0))
    remaining = float(result.remaining_by_species.get(species, 0.0))
    retained = float(result.retained_in_source_by_species.get(species, 0.0))
    return condensed, wall, remaining, retained


def test_na_partial_below_collector_psat_books_off_the_designated_stage():
    """The router books Na by its own saturation test, not by designation.

    The published duct partial cannot exceed P_eq. At 0.03 Pa the
    collector (250 C, Psat about 0.269 Pa) is undersaturated. The K
    trap is the first colder stage. Mass closes on that booking.
    """

    sim = _prepare_c3_duct_hour(_c4_crown_simulator())
    partial_Pa = 0.03
    oxygen_Pa = 20.0
    total_Pa = partial_Pa + oxygen_Pa
    diameters = {
        str(stage): float(value)
        for stage, value in sim.overhead_model.stage_hydraulic_diameter_m.items()
        if float(value) > 0.0
    }
    sim.condensation_model.configure_operating_conditions(
        wall_temperature_C=1500.0,
        overhead_pressure_mbar=total_Pa / 100.0,
        species_partial_pressures_mbar={
            "Na": partial_Pa / 100.0,
            "O2": oxygen_Pa / 100.0,
        },
        pipe_diameter_m=sim.overhead_model.pipe_diameter_m,
        gas_temperature_C=1500.0,
        stage_area_m2_by_stage=sim.overhead_model.stage_area_m2_by_stage(),
        stage_hydraulic_diameter_m_by_stage=diameters or None,
        carrier_gas="N2",
        campaign_name="C3_NA",
    )
    inlet_kg_hr = 0.01
    result = sim.condensation_model.route(
        EvaporationFlux(
            species_kg_hr={"Na": inlet_kg_hr},
            total_kg_hr=inlet_kg_hr,
        ),
        sim.melt,
    )
    condensed, wall, remaining, retained = _route_mass_kg(result, "Na")
    assert condensed + wall + remaining + retained == pytest.approx(
        inlet_kg_hr, rel=0.0, abs=1.0e-12,
    )
    assert result.condensed_by_stage_species.get(
        "stage_4_alkali_mg_cyclone", {},
    ).get("Na", 0.0) == 0.0
    assert wall == 0.0
    assert retained == 0.0
    cartridge = result.cartridge_capture_by_species["Na"]
    assert cartridge["p_local_pa"] == pytest.approx(partial_Pa, rel=1.0e-6)
    assert float(cartridge["p_sat_pa"]) < partial_Pa
    assert float(cartridge["f_eq"]) > 0.99
    trap_kg = result.condensed_by_stage_species["stage_4b_k_trap"]["Na"]
    assert trap_kg > 0.0
    assert trap_kg == pytest.approx(
        inlet_kg_hr * float(cartridge["eta"]), rel=1.0e-6, abs=1.0e-12,
    )


def test_c0_known_zero_wall_po2_books_cro2_off_the_gas():
    """A known O2 mol of 0 books the CrO2 release on the hot-duct liner.

    Before the condensation mark, an absent O2 key and a zero
    setpoint are unknown: the cover builder drops that zero, the
    walk stores None, and CrO2 is flagged sink_wall_pO2_unavailable
    at sink 0. Passing committed overhead mol {"O2": 0.0} is a known
    n == 0, so that walk captures at stage_0_hot_duct. The route
    mark then inserts the same 0.0 mol. Stage 0 has no capture
    surface, so the router's saturation test books the release on
    the hot-duct liner. The overhead residual of that capture is
    zero and the route mass closes. The deposit leg carries the
    crown zero-limit row and names b-588: the wall's own released
    O2 is not modelled. An unavailable setpoint does not insert the
    key. A partial the balance already stored is not replaced by 0.0.
    """

    from simulator.condensation_routing import pipe_segment_name
    from simulator.overhead import SINK_WALL_PO2_UNAVAILABLE_DETAIL

    sim = _prepare_c3_duct_hour(_c4_crown_simulator())
    sim.melt.campaign = CampaignPhase.C0
    sim.melt.atmosphere = Atmosphere.ARGON_FLOW
    sim.melt.background_gas_species = "Ar"
    sim.melt.pO2_mbar = 0.0
    sim.melt.p_total_mbar = 0.2
    sim.melt.temperature_C = 1500.0
    equilibrium_Pa = 1.0
    absent, cover = _duct_backpressure(
        sim, "CrO2", equilibrium_Pa=equilibrium_Pa,
    )
    assert "O2" not in cover
    assert absent["duct_wall_pO2_Pa"] is None
    assert absent["sink_pressures_Pa"]["CrO2"] == 0.0
    assert absent["sink_wall_pO2_unavailable"] == [{
        "species": "CrO2",
        "chosen_stage_key": "pumped_exhaust",
        "detail": SINK_WALL_PO2_UNAVAILABLE_DETAIL,
    }]
    assert absent["crown_wall_pO2_zero_limit"] == []
    assert absent["sink_stage_differs_from_designated"] == []
    known, _known_cover = _duct_backpressure(
        sim,
        "CrO2",
        equilibrium_Pa=equilibrium_Pa,
        committed_overhead_mol={"O2": 0.0},
    )
    assert known["duct_wall_pO2_Pa"] == 0.0
    assert known["sink_pressures_Pa"]["CrO2"] == sys.float_info.min
    assert known["sink_stage_differs_from_designated"] == [{
        "species": "CrO2",
        "designated_stage_key": "stage_2_cr_oxide_harvest",
        "chosen_stage_key": "stage_0_hot_duct",
    }]

    partial_Pa = 1.0
    inlet_kg_hr = 1.0e-4
    sim._surface_backpressure_vector_for_committed_flux = (
        lambda _flux: {"CrO2": partial_Pa}
    )
    headspace_before = dict(sim._melt_headspace_composition_mbar)
    sim._configure_condensation_operating_conditions(
        EvaporationFlux(
            species_kg_hr={"CrO2": inlet_kg_hr},
            total_kg_hr=inlet_kg_hr,
        )
    )
    condenser = sim.condensation_model.species_partial_pressures_mbar
    assert "O2" not in condenser
    assert sim.condensation_model.retained_vapor_mol["O2"] == 0.0
    assert condenser["CrO2"] == pytest.approx(partial_Pa / 100.0)
    assert sum(condenser.values()) == pytest.approx(condenser["CrO2"])
    assert sim._melt_headspace_composition_mbar == headspace_before
    assert "O2" not in sim.overhead_model.surface_cover_partials_Pa(sim.melt)

    result = sim.condensation_model.route(
        EvaporationFlux(
            species_kg_hr={"CrO2": inlet_kg_hr},
            total_kg_hr=inlet_kg_hr,
        ),
        sim.melt,
    )
    condensed, wall, remaining, retained = _route_mass_kg(result, "CrO2")
    assert condensed + wall + remaining + retained == pytest.approx(
        inlet_kg_hr, rel=0.0, abs=1.0e-12,
    )
    assert remaining == pytest.approx(0.0, abs=1.0e-12)
    assert retained == pytest.approx(0.0, abs=1.0e-12)
    assert condensed == pytest.approx(0.0, abs=1.0e-12)
    segment = pipe_segment_name(0, 1)
    assert segment == "stage_0_to_stage_1"
    assert result.wall_deposit_by_segment_species[segment]["CrO2"] == (
        pytest.approx(inlet_kg_hr, abs=1.0e-12)
    )
    assert wall == pytest.approx(inlet_kg_hr, abs=1.0e-12)
    account = f"process.wall_deposit_segment_{segment}"
    assert result.wall_deposit_account_fractions_by_species["CrO2"] == {
        account: pytest.approx(1.0),
    }
    assert result.condensed_by_stage_species.get(
        "stage_0_hot_duct", {},
    ).get("CrO2", 0.0) == 0.0
    booking = result.wall_reaction_booking_by_species["CrO2"]
    wall_legs = [
        leg for leg in booking["reaction_legs"]
        if leg["surface"] == "wall" and leg["account"] == account
    ]
    assert len(wall_legs) == 1
    deposit_leg = wall_legs[0]
    zero_rows = [
        notice for notice in deposit_leg["notices"]
        if isinstance(notice, dict)
    ]
    assert len(zero_rows) == 1
    assert zero_rows[0]["species"] == "CrO2"
    assert zero_rows[0]["reaction_id"] == "reductive"
    assert zero_rows[0]["oxygen_stoichiometry"] == pytest.approx(-0.25)
    assert zero_rows[0]["outcome"] == "full_capture"
    assert (
        "the wall's own released O2 is not modelled (b-588)"
        in deposit_leg["notices"]
    )
    judgements = [
        item for item in sim.condensation_model.last_cold_spot_diagnostic[
            "upstream_hot_wall_judgements"
        ]
        if item.get("species") == "CrO2" and item.get("segment") == segment
    ]
    assert len(judgements) == 1
    assert judgements[0]["saturation_pressure_pa"] == 0.0
    assert judgements[0]["crown_wall_pO2_zero_limit"] == zero_rows[0]
    findings = [
        finding for finding in sim.condensation_model.last_cold_spot_diagnostic[
            "upstream_hot_wall_findings"
        ]
        if finding.get("species") == "CrO2" and finding.get("segment") == segment
    ]
    assert len(findings) == 1
    assert (
        "the wall's own released O2 is not modelled (b-588)"
        in findings[0]["warning"]
    )

    sim.melt.pO2_mbar = None
    sim._configure_condensation_operating_conditions(
        EvaporationFlux(
            species_kg_hr={"CrO2": inlet_kg_hr},
            total_kg_hr=inlet_kg_hr,
        )
    )
    ledger_overhead = dict(
        sim.atom_ledger.physical_mol_by_account("process.overhead_gas")
    )
    assert "O2" not in sim.condensation_model.species_partial_pressures_mbar
    # An unavailable cover does not invent an O2 key. A mol the route
    # already committed is left as committed.
    assert sim.condensation_model.retained_vapor_mol == ledger_overhead

    sim.melt.pO2_mbar = 0.0
    stored_o2_Pa = 5.0
    sim._surface_backpressure_vector_for_committed_flux = (
        lambda _flux: {"CrO2": partial_Pa, "O2": stored_o2_Pa}
    )
    sim._configure_condensation_operating_conditions(
        EvaporationFlux(
            species_kg_hr={"CrO2": inlet_kg_hr},
            total_kg_hr=inlet_kg_hr,
        )
    )
    assert sim.condensation_model.species_partial_pressures_mbar[
        "O2"
    ] == pytest.approx(stored_o2_Pa / 100.0)


def test_c4_na_backpressure_closes_in_same_step():
    from simulator.config import DEFAULT_DATA_DIR, load_config_bundle

    config = load_config_bundle(DEFAULT_DATA_DIR)
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        config.setpoints,
        config.feedstocks,
        config.vapor_pressures,
    )
    sim.load_batch("lunar_mare_low_ti", mass_kg=100.0)
    sim._get_turbine_spec()
    sim.melt.campaign = CampaignPhase.C4
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.p_total_mbar = 0.2
    sim.melt.pO2_mbar = 0.2
    sim.melt.temperature_C = 1500.0
    cover = sim.overhead_model.surface_cover_partials_Pa(sim.melt)
    c4_source = EvaporationFlux(species_kg_hr={"Na": 0.009})
    controlled_capacity = sim._controlled_o2_transport_capacity(c4_source)
    assert controlled_capacity is not None
    assert sim.overhead_model.estimate_transport_state(
        c4_source,
        sim.melt,
        effective_transport_capacity=controlled_capacity,
    )["vapor_pressure_mbar"] == pytest.approx(0.2)

    def _fixed_rate_boundary(rate_kg_hr):
        flux = EvaporationFlux(
            species_kg_hr={"Na": rate_kg_hr},
            total_kg_hr=rate_kg_hr,
        )
        guess_Pa = 0.0
        for _ in range(48):
            state = sim.overhead_model.surface_backpressure_partials(
                flux,
                sim.melt,
                sim.train,
                cover_partials_Pa=cover,
                partial_pressure_guess_Pa={"Na": guess_Pa},
                vapor_pressure_data=sim.vapor_pressures,
                species_formula_registry=sim.species_formula_registry,
                species_ids=("Na",),
                carrier_gas=sim._resolve_condensation_carrier_gas(),
            )
            next_guess_Pa = state["partial_pressures_Pa"]["Na"]
            if abs(next_guess_Pa - guess_Pa) <= 1.0e-11:
                return state
            guess_Pa = next_guess_Pa
        raise AssertionError("fixed-rate staged Na boundary did not converge")

    low_rate = _fixed_rate_boundary(0.009)
    high_rate = _fixed_rate_boundary(0.159)
    # C4 is the crown campaign. Capture conductance does not depend on
    # the upstream pressure guess, so both rates share one C.
    assert low_rate["regime"] == high_rate["regime"] == "crown_capture"
    assert low_rate["geometry_defaulted"] is False
    assert "crown_geometry_defaulted" in low_rate["flags"]
    assert "defaulted_duct_geometry" not in low_rate["flags"]
    assert "sink_pressure_extrapolation" in low_rate["flags"]
    assert sim.overhead_model.pipe_geometry_defaulted is True
    crown = low_rate["crown_geometry"]
    assert crown["alpha_crown"] == 1.0
    assert crown["A_crown_m2"] == pytest.approx(sim.melt.melt_surface_area_m2)
    assert crown["defaulted_parameters"] == ["A_crown", "alpha_crown", "T_crown", "view_factor"]
    assert crown["view_factor"] == 0.9
    assert "crown_view_factor=0.9" in low_rate["flags"]
    temperature_K = float(crown["T_crown_K"])
    molar_mass_kg_mol = MOLAR_MASS["Na"] / 1000.0
    expected_conductance = crown["A_crown_m2"] / math.sqrt(
        2.0 * math.pi * molar_mass_kg_mol * GAS_CONSTANT_J_MOL_K * temperature_K
    )
    assert low_rate["conductance_mol_s_Pa"]["Na"] == pytest.approx(
        expected_conductance, rel=1.0e-12
    )
    assert high_rate["conductance_mol_s_Pa"]["Na"] == pytest.approx(
        expected_conductance, rel=1.0e-12
    )
    # Fink and Leibowitz, ANL/RE-95/2 (1995) §1.2 equation (1),
    # Browning and Potter. ln(P/MPa) = 11.9463 - 12633.73/T
    # - 0.4672*ln(T). P_Pa = 1e6 * exp(ln(P/MPa)). 550 K is above
    # T_m = 370.98 K, so there is no solid correction. The certified
    # band is 864–2499 K; this crown temperature is the extrapolation
    # the sink flag records. The review's figure is about 0.85 Pa.
    assert temperature_K == pytest.approx(550.0)
    browning_ln_p_mpa = (
        11.9463 - 12633.73 / temperature_K - 0.4672 * math.log(temperature_K)
    )
    browning_na_Pa = 1.0e6 * math.exp(browning_ln_p_mpa)
    for state in (low_rate, high_rate):
        na_sink_flag = state["sink_extrapolations_by_species"]["Na"]
        assert na_sink_flag["flag"] == "sink_pressure_extrapolation"
        assert na_sink_flag["species"] == "Na"
        assert na_sink_flag["temperature_evaluated_K"] == pytest.approx(
            temperature_K
        )
        assert state["sink_pressures_Pa"]["Na"] == pytest.approx(
            browning_na_Pa, rel=1.0e-12
        )
        assert state["sink_pressures_Pa"]["Na"] != sys.float_info.min
    na_molar_flow_mol_s = (
        0.009 / (MOLAR_MASS["Na"] / 1000.0) / 3600.0
    )
    # Wiring check only: the published partial is the impinging-flux
    # equivalent p = p_sink + q/C of the supplied rate. It is not the
    # crown transport root.
    assert low_rate["partial_pressures_Pa"]["Na"] == pytest.approx(
        low_rate["sink_pressures_Pa"]["Na"]
        + na_molar_flow_mol_s / expected_conductance,
        rel=1.0e-12,
    )
    vent = sim.overhead_model.surface_backpressure_partials(
        EvaporationFlux(),
        sim.melt,
        sim.train,
        cover_partials_Pa=cover,
        vapor_pressure_data=sim.vapor_pressures,
        species_formula_registry=sim.species_formula_registry,
        species_ids=("Ca", "O2"),
    )
    assert vent["regime"] == "crown_capture"
    assert vent["sink_pressures_Pa"]["O2"] == 0.0
    f = crown["view_factor"]
    assert vent["conductance_mol_s_Pa"]["O2"] == pytest.approx(
        crown["A_crown_m2"] * (1 - f**2) / f**2
        / math.sqrt(2 * math.pi * MOLAR_MASS["O2"] / 1000 * GAS_CONSTANT_J_MOL_K * crown["T_melt_K"])
    )
    assert vent["sink_pressures_Pa"]["Ca"] > 0.0
    assert math.isfinite(vent["sink_pressures_Pa"]["Ca"])
    assert "sink_pressure_extrapolation" in vent["flags"]
    # 550 K is below Ca's certified band. The vapour-rail evaluator
    # still returns a positive pressure and records this out-of-band
    # flag. The constant-dH pole continuation is only the path taken
    # when that evaluator refuses a non-positive Antoine denominator.
    ca_sink_flag = vent["sink_extrapolations_by_species"]["Ca"]
    assert ca_sink_flag["reason"] == (
        "wall_saturation_pressure_out_of_validated_range"
    )
    assert ca_sink_flag["authority_level"] == "extrapolated"
    assert ca_sink_flag["temperature_K"] == pytest.approx(temperature_K)

    na_flux = EvaporationFlux(
        species_kg_hr={"Na": 0.009},
        total_kg_hr=0.009,
    )
    sim._surface_backpressure_partials_Pa = dict(cover)
    sim._configure_condensation_operating_conditions(na_flux)
    assert sim.condensation_model.species_partial_pressures_mbar[
        "Na"
    ] * 100.0 == pytest.approx(
        low_rate["partial_pressures_Pa"]["Na"], rel=1.0e-6
    )

    sim._surface_backpressure_partials_Pa = dict(cover)
    sim._surface_backpressure_partials_Pa["Na"] = (
        low_rate["partial_pressures_Pa"]["Na"]
    )
    sim._configure_condensation_operating_conditions(na_flux)
    condenser_na_Pa = (
        sim.condensation_model.species_partial_pressures_mbar["Na"] * 100.0
    )
    assert condenser_na_Pa == pytest.approx(
        low_rate["partial_pressures_Pa"]["Na"], rel=1.0e-6
    )
    assert condenser_na_Pa != pytest.approx(19.77)
    # Na impingement drives capture but adds zero to chamber gas pressure.
    # Only the cover contributes, with 100 Pa per mbar.
    assert "O2" not in sim.condensation_model.species_partial_pressures_mbar
    assert sim.condensation_model.overhead_pressure_mbar == pytest.approx(
        sum(cover.values()) / 100.0
    )

    sim._apply_analytic_evaporation_depletion = lambda flux: flux
    _install_passthrough_vapour_batch(sim)
    equilibrium_Pa = 4.0
    surface_K_mol_s_Pa = 5.0e-6
    molar_mass_kg_mol = MOLAR_MASS["Na"] / 1000.0
    resistance = (
        sim.melt.melt_surface_area_m2
        / (surface_K_mol_s_Pa * molar_mass_kg_mol)
    )
    provider_inputs = []

    def _dispatch(_intent, *, control_inputs, redox_state=None):
        del redox_state
        partials = dict(control_inputs["overhead_partials_Pa"])
        p_na = float(partials.get("Na", 0.0))
        provider_inputs.append(p_na)
        rate_kg_hr = (
            surface_K_mol_s_Pa
            * max(0.0, equilibrium_Pa - p_na)
            * molar_mass_kg_mol
            * 3600.0
        )
        return types.SimpleNamespace(
            status="ok",
            diagnostic={
                "evaporation_flux_kg_hr": {"Na": rate_kg_hr},
                "evaporation_series_resistance": {
                    "Na": {
                        "P_eq_Pa": equilibrium_Pa,
                        "P_bulk_Pa": p_na,
                        "r_interface": resistance,
                        "r_gas": 0.0,
                        "r_melt": 0.0,
                    },
                },
            },
        )

    def _assert_na_closed_form(solved_p, flux):
        diagnostic = sim._surface_backpressure_diagnostic
        conductance = diagnostic["conductance_mol_s_Pa"]["Na"]
        sink = diagnostic["sink_pressures_Pa"]["Na"]
        # The test resistance implies small sticking. Even with
        # P_eq > Psat, the bare crown receives less than it can emit.
        # Bm = K P_eq / (1-(1-a) F²), L=(1-F²) Bm [mol/s].
        temperature_melt_K = 1500.0 + 273.15
        temperature_crown_K = 550.0
        assert float(diagnostic["crown_geometry"]["T_crown_K"]) == pytest.approx(
            temperature_crown_K
        )
        assert float(diagnostic["crown_geometry"]["T_melt_K"]) == pytest.approx(
            temperature_melt_K
        )
        a = surface_K_mol_s_Pa * math.sqrt(
            2 * math.pi * molar_mass_kg_mol * GAS_CONSTANT_J_MOL_K * temperature_melt_K
        ) / sim.melt.melt_surface_area_m2
        bm = surface_K_mol_s_Pa * equilibrium_Pa / (1 - (1-a)*0.9**2)
        assert 0.9 * bm < sink * conductance
        q_mol_s = (1 - 0.9**2) * bm
        expected_p = 0.9 * bm / conductance
        assert solved_p == pytest.approx(expected_p, rel=1.0e-9, abs=1.0e-9)
        expected_rate = q_mol_s * molar_mass_kg_mol * 3600.0
        assert flux.species_kg_hr["Na"] == pytest.approx(
            expected_rate, rel=1.0e-9, abs=1.0e-12
        )
        assert "crown_flux_clipped" in diagnostic["flags"]

    sim._dispatch_only = _dispatch
    equilibrium = types.SimpleNamespace(
        vapor_pressures_Pa={"Na": equilibrium_Pa},
        vapor_pressures_source={},
        activity_coefficients={},
        diagnostics={},
        liquid_fraction=1.0,
    )
    try:
        source_flux = evaporation_module.EvaporationMixin._calculate_surface_closed_evaporation(
            sim, equilibrium
        )
    except evaporation_module.EvaporationFluxRefusal as exc:
        state = dict(exc.diagnostic.get("surface_backpressure", {}) or {})
        pytest.fail(
            f"{exc.reason}: detail={exc.diagnostic.get('detail')!r}, "
            f"residual={state.get('residual_Pa')!r}, "
            f"partials={state.get('partial_pressures_Pa')!r}, "
            f"conductance={state.get('conductance_mol_s_Pa')!r}, "
            f"flux={exc.diagnostic.get('evaporation_flux_kg_hr')!r}"
        )
    solved_p_na = sim._surface_backpressure_partials_Pa["Na"]
    # The vapour batch is resolved once, at the cover. The solved partial
    # is the crown-face equivalent of the facing-plate rate, not a second
    # provider call at that partial.
    assert len(provider_inputs) == 1
    assert provider_inputs[0] == pytest.approx(0.0)
    assert source_flux.species_kg_hr["Na"] > 0.0
    _assert_na_closed_form(solved_p_na, source_flux)
    assert solved_p_na < equilibrium_Pa
    assert sim._surface_backpressure_diagnostic["regime"] == "crown_capture"
    assert "crown_geometry_defaulted" in (
        sim._surface_backpressure_diagnostic["flags"]
    )
    assert "defaulted_duct_geometry" not in (
        sim._surface_backpressure_diagnostic["flags"]
    )
    assert sim._surface_backpressure_diagnostic["residual_Pa"] <= 1.0e-7
    assert sim._surface_backpressure_diagnostic["iterations"] > 0

    # Emulate the next hour with the prior upstream publication set to the old
    # all-throughput projection. The same-step root must still send a positive
    # Na source; the old 19.77 Pa projection would suppress this 4 Pa source.
    sim._melt_headspace_composition_mbar = {"Na": 19.77 / 100.0}
    provider_inputs.clear()
    next_flux = evaporation_module.EvaporationMixin._calculate_surface_closed_evaporation(
        sim, equilibrium
    )
    solved_p_na = sim._surface_backpressure_partials_Pa["Na"]
    assert next_flux.species_kg_hr["Na"] > 0.0
    # The prior 19.77 Pa headspace is not a publication the batch re-reads.
    assert len(provider_inputs) == 1
    assert provider_inputs[0] == pytest.approx(0.0)
    _assert_na_closed_form(solved_p_na, next_flux)
    assert solved_p_na < equilibrium_Pa

    old_projected_na_Pa = sim.overhead_model.species_partial_pressures(
        source_flux,
        19.77 / 100.0,
        sim.species_formula_registry,
    )["Na"] * 100.0
    assert old_projected_na_Pa == pytest.approx(19.77)
    assert old_projected_na_Pa > equilibrium_Pa
    assert surface_K_mol_s_Pa * max(
        0.0, equilibrium_Pa - old_projected_na_Pa
    ) == 0.0

    # Condenser accounting remains on the post-capture residual from this
    # same provider call, while its transport inlet carries the full source.
    residual_flux = EvaporationFlux(
        total_kg_hr=next_flux.total_kg_hr * 1.0e-3,
        species_kg_hr={"Na": next_flux.species_kg_hr["Na"] * 1.0e-3},
    )
    # Exercise the post-capture residual projection below. C4's configured
    # finite-headspace path reports its separate holdup inventory, while this
    # direct call intentionally supplies no holdup.
    sim.overhead_model._finite_headspace_enabled = False
    gas = sim.overhead_model.update(
        residual_flux,
        sim.melt,
        sim.train,
        headspace_volume_m3=sim._headspace_volume_m3(),
        transport_inlet_kg_hr=next_flux.total_kg_hr,
        transport_inlet_flux=next_flux,
    )
    residual_transport = sim.overhead_model.estimate_transport_state(
        residual_flux, sim.melt
    )
    assert gas.composition["Na"] == pytest.approx(
        sim.overhead_model.species_partial_pressures(
            residual_flux,
            residual_transport["vapor_pressure_mbar"],
            sim.species_formula_registry,
        )["Na"]
    )


def _c4_crown_simulator(feedstock="lunar_mare_low_ti"):
    from simulator.config import DEFAULT_DATA_DIR, load_config_bundle

    config = load_config_bundle(DEFAULT_DATA_DIR)
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        config.setpoints,
        config.feedstocks,
        config.vapor_pressures,
    )
    sim.load_batch(
        feedstock, mass_kg=100.0,
        additives_kg={"C": 3.0} if feedstock == "mars_basalt" else None,
    )
    sim._get_turbine_spec()
    sim.melt.campaign = CampaignPhase.C4
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.p_total_mbar = 0.2
    return sim


def _c4_crown_state(sim, species_kg_hr, *, committed_overhead_mol=None):
    cover = sim.overhead_model.surface_cover_partials_Pa(sim.melt)
    flux = EvaporationFlux(
        species_kg_hr=dict(species_kg_hr),
        total_kg_hr=sum(species_kg_hr.values()),
    )
    return sim.overhead_model.surface_backpressure_partials(
        flux,
        sim.melt,
        sim.train,
        cover_partials_Pa=cover,
        vapor_pressure_data=sim.vapor_pressures,
        species_formula_registry=sim.species_formula_registry,
        species_ids=tuple(species_kg_hr),
        carrier_gas=sim._resolve_condensation_carrier_gas(),
        committed_overhead_mol=committed_overhead_mol,
    )


def test_c4_oxide_crown_sink_follows_cover_po2():
    """AlO2 and CrO2 need the crown-face pO2.

    A positive cover is that setpoint. An absent O2 key at a zero
    setpoint is unknown: the face is None, both oxides are flagged
    sink_wall_pO2_unavailable, and the sinks are 0. A known n == 0
    takes the sign limit at sys.float_info.min.
    """

    from simulator.overhead import (
        SINK_WALL_PO2_UNAVAILABLE_DETAIL,
        _crown_species_sink_pa,
    )

    oxide_flux = {"AlO2": 1.0e-6, "CrO2": 1.0e-6}
    sim = _c4_crown_simulator()
    sim.melt.pO2_mbar = 0.2
    covered = _c4_crown_state(sim, oxide_flux)
    assert covered["regime"] == "crown_capture"
    assert covered["crown_face_pO2_Pa"] == pytest.approx(20.0)
    assert covered["status"] == "ok"
    # Law values at 550 K and 20 Pa. A known 0 Pa takes the float
    # minimum. These pins are the law's own return at 20 Pa.
    assert covered["sink_pressures_Pa"]["AlO2"] == pytest.approx(
        1.739226128206135e-62, rel=1.0e-12
    )
    assert covered["sink_pressures_Pa"]["CrO2"] == pytest.approx(
        1.2589300299770462e-31, rel=1.0e-12
    )
    assert math.isfinite(covered["sink_pressures_Pa"]["AlO2"])
    assert math.isfinite(covered["sink_pressures_Pa"]["CrO2"])
    assert covered["sink_pressures_Pa"]["AlO2"] > 0.0
    assert covered["sink_pressures_Pa"]["CrO2"] > 0.0
    assert "crown_geometry_defaulted" in covered["flags"]
    assert "crown_wall_pO2_zero_limit" not in covered["flags"]
    assert covered["crown_wall_pO2_zero_limit"] == []
    assert covered["crown_saturation_unavailable"] == []
    assert "AlO2" not in covered["sink_extrapolations_by_species"]
    assert "CrO2" not in covered["sink_extrapolations_by_species"]

    # MnO_gas declares wall_reactions and has no evaluable thermo.
    # Lunar mare carries MnO, so this species can be in the crown set.
    # The refusal is the full-capture bound, and the partial is published.
    mixed = _c4_crown_state(sim, {"AlO2": 1.0e-6, "MnO_gas": 1.0e-6})
    assert mixed["status"] == "ok"
    assert mixed["sink_pressures_Pa"]["AlO2"] == pytest.approx(
        1.739226128206135e-62, rel=1.0e-12
    )
    assert mixed["sink_pressures_Pa"]["MnO_gas"] == sys.float_info.min
    assert mixed["partial_pressures_Pa"]["MnO_gas"] > 0.0
    assert math.isfinite(mixed["partial_pressures_Pa"]["MnO_gas"])
    assert "crown_saturation_unavailable" in mixed["flags"]
    assert mixed["crown_saturation_unavailable"][0]["species"] == "MnO_gas"
    assert mixed["crown_saturation_unavailable"][0]["outcome"] == (
        "bounded_full_capture"
    )
    assert "crown saturation unavailable" in mixed[
        "crown_saturation_unavailable"
    ][0]["detail"]

    sim.melt.pO2_mbar = 0.0
    unknown = _c4_crown_state(sim, oxide_flux)
    assert unknown["crown_face_pO2_Pa"] is None
    assert unknown["duct_wall_pO2_Pa"] is None
    assert unknown["crown_wall_pO2_zero_limit"] == []
    assert "crown_wall_pO2_zero_limit" not in unknown["flags"]
    assert "sink_wall_pO2_unavailable" in unknown["flags"]
    unavailable = {
        row["species"]: row
        for row in unknown["sink_wall_pO2_unavailable"]
    }
    assert unavailable["AlO2"] == {
        "species": "AlO2",
        "chosen_stage_key": "pumped_exhaust",
        "detail": SINK_WALL_PO2_UNAVAILABLE_DETAIL,
    }
    assert unavailable["CrO2"] == {
        "species": "CrO2",
        "chosen_stage_key": "pumped_exhaust",
        "detail": SINK_WALL_PO2_UNAVAILABLE_DETAIL,
    }
    assert unknown["sink_pressures_Pa"]["AlO2"] == 0.0
    assert unknown["sink_pressures_Pa"]["CrO2"] == 0.0
    assert unknown["partial_pressures_Pa"]["AlO2"] > 0.0
    assert unknown["partial_pressures_Pa"]["CrO2"] > 0.0
    assert math.isfinite(unknown["partial_pressures_Pa"]["AlO2"])
    assert math.isfinite(unknown["partial_pressures_Pa"]["CrO2"])

    zero = _c4_crown_state(
        sim, oxide_flux, committed_overhead_mol={"O2": 0.0},
    )
    assert zero["crown_face_pO2_Pa"] == 0.0
    assert zero["duct_wall_pO2_Pa"] == 0.0
    assert "crown_wall_pO2_zero_limit" in zero["flags"]
    by_species = {
        row["species"]: row for row in zero["crown_wall_pO2_zero_limit"]
    }
    assert by_species["AlO2"] == {
        "species": "AlO2",
        "reaction_id": "reductive",
        "oxygen_stoichiometry": -0.25,
        "outcome": "full_capture",
    }
    assert by_species["CrO2"]["reaction_id"] == "reductive"
    assert by_species["CrO2"]["oxygen_stoichiometry"] == -0.25
    assert by_species["CrO2"]["outcome"] == "full_capture"
    # Release: Psat -> 0+. The bound is the float minimum, not 0.0.
    assert zero["sink_pressures_Pa"]["AlO2"] == sys.float_info.min
    assert zero["sink_pressures_Pa"]["CrO2"] == sys.float_info.min
    assert zero["partial_pressures_Pa"]["AlO2"] > 0.0
    assert math.isfinite(zero["partial_pressures_Pa"]["AlO2"])
    assert zero["sink_wall_pO2_unavailable"] == []

    # No catalog species is consume-only. The sign is read from the
    # declared coefficient, so a synthetic block must take no_capture.
    limits: list[dict] = []
    consume = _crown_species_sink_pa(
        "SyntheticConsumeOxide",
        550.0,
        vapor_pressure_data={
            "oxide_vapors": {
                "SyntheticConsumeOxide": {
                    "wall_reactions": {
                        "reactions": [
                            {
                                "id": "consume_only",
                                "oxygen_stoichiometry": 0.5,
                            }
                        ]
                    }
                }
            }
        },
        extrapolations={},
        extrapolation_warnings=[],
        wall_pO2_Pa=0.0,
        zero_limits=limits,
    )
    assert consume is None
    assert limits == [
        {
            "species": "SyntheticConsumeOxide",
            "reaction_id": "consume_only",
            "oxygen_stoichiometry": 0.5,
            "outcome": "no_capture",
        }
    ]


def test_c4_crown_alkali_and_magnesium_sinks_match_handbook():
    """K and Mg crown sinks are the published Antoine rows at 550 K.

    K is REF-042, NIST Chemistry WebBook SRD 69, Fiock and Rodebush
    1926: log10(P/bar) = 4.45718 - 4691.58/(T+24.195), stored as Pa
    by A+5 so A = 9.45718. Mg is REF-033, CRC / Stull:
    log10(P_Pa) = 9.4964271591 - 5613.103906/(T-110.759803).
    Both temperatures are below the certified bands. The sinks are
    those extrapolations, not the float-minimum bound.
    """

    temperature_K = 550.0
    potassium_Pa = 10.0 ** (
        9.45718 - 4691.58 / (temperature_K + 24.195)
    )
    magnesium_Pa = 10.0 ** (
        9.4964271591 - 5613.103906 / (temperature_K - 110.759803)
    )
    sim = _c4_crown_simulator()
    sim.melt.pO2_mbar = 0.2
    state = _c4_crown_state(sim, {"K": 1.0e-6, "Mg": 1.0e-6})
    assert float(state["crown_geometry"]["T_crown_K"]) == pytest.approx(
        temperature_K
    )
    assert state["sink_pressures_Pa"]["K"] == pytest.approx(
        potassium_Pa, rel=1.0e-12
    )
    assert state["sink_pressures_Pa"]["Mg"] == pytest.approx(
        magnesium_Pa, rel=1.0e-12
    )
    assert state["sink_pressures_Pa"]["K"] != sys.float_info.min
    assert state["sink_pressures_Pa"]["Mg"] != sys.float_info.min
    assert "sink_pressure_extrapolation" in state["flags"]
    assert "crown_saturation_unavailable" not in state["flags"]


def test_crown_infinite_saturation_is_no_capture(monkeypatch):
    """A wall law that returns +inf is no capture, not full capture.

    The exact-zero short-circuit does not see a tiny positive face
    pO2. The law's +inf (consume route, or an exponential overflow)
    must still return None and crown_wall_pO2_zero_limit / no_capture.
    """

    from simulator.overhead import _crown_species_sink_pa

    calls: list[str] = []

    def _infinite(species, *_args, **_kwargs):
        calls.append(str(species))
        return math.inf

    monkeypatch.setattr("simulator.condensation._antoine_psat_pa", _infinite)
    limits: list[dict] = []
    pressure = _crown_species_sink_pa(
        "SyntheticConsumeOxide",
        550.0,
        vapor_pressure_data={
            "oxide_vapors": {
                "SyntheticConsumeOxide": {
                    "wall_reactions": {
                        "reactions": [
                            {
                                "id": "consume_only",
                                "oxygen_stoichiometry": 0.5,
                            }
                        ]
                    }
                }
            }
        },
        extrapolations={},
        extrapolation_warnings=[],
        wall_pO2_Pa=1.0e-12,
        zero_limits=limits,
    )
    assert calls == ["SyntheticConsumeOxide"]
    assert pressure is None
    assert limits == [
        {
            "species": "SyntheticConsumeOxide",
            "reaction_id": "consume_only",
            "oxygen_stoichiometry": 0.5,
            "outcome": "no_capture",
        }
    ]


def test_crown_face_oxygen_refuses_nonfinite_cover():
    """The live face is the stored base plus q_O2 / C_vent.

    A non-finite cover raises from the store. A non-finite O2 flow
    raises from the face. The molar-flow builder clamps a negative
    kg/hr before the face sees it, so the bad flow is passed in mol/s.
    """

    from simulator.overhead import OverheadConfigurationError

    sim = _c4_crown_simulator()
    sim.melt.pO2_mbar = 0.2
    covered = _c4_crown_state(sim, {"AlO2": 1.0e-9})
    assert covered["duct_wall_pO2_Pa"] == pytest.approx(20.0)
    assert covered["crown_face_pO2_Pa"] == pytest.approx(20.0)
    sim.melt.pO2_mbar = float("nan")
    with pytest.raises(OverheadConfigurationError):
        _c4_crown_state(sim, {"AlO2": 1.0e-9})
    sim.melt.pO2_mbar = -1.0
    with pytest.raises(OverheadConfigurationError):
        _c4_crown_state(sim, {"AlO2": 1.0e-9})
    sim.melt.pO2_mbar = 0.2

    def _bad_oxygen_flow(o2_mol_s):
        sim.overhead_model._crown_capture_partials(
            sim.melt,
            molar_flow_mol_s={"AlO2": 1.0e-9, "O2": o2_mol_s},
            species_ids=("AlO2", "O2"),
            species_formula_registry=sim.species_formula_registry,
            vapor_pressure_data=sim.vapor_pressures,
            declared_escape_conductance_mol_s_Pa=None,
            carrier_molar_flow_mol_s=None,
            wall_oxygen_pa=20.0,
        )

    with pytest.raises(OverheadConfigurationError):
        _bad_oxygen_flow(float("nan"))
    with pytest.raises(OverheadConfigurationError):
        _bad_oxygen_flow(-1.0)


def _hold_hour_wall_controls(sim):
    """Price the hour at the pressures and account the test set.

    The lab schedule overwrites both pressures. The reservoir exchange
    can credit real O2. The teststand driver can replace the command.
    None of those is the mixture this hour stores.
    """

    sim.campaign_mgr.apply_lab_schedule_controls = lambda *args, **kwargs: None
    sim._apply_oxygen_reservoir_exchange = (
        lambda **kwargs: sim.melt.oxygen_reservoir
    )
    sim._apply_teststand_chamber_pressure = lambda: None
    sim._update_temperature = lambda: None
    sim._get_equilibrium = lambda: object()
    sim.campaign_mgr.check_endpoint = lambda *args, **kwargs: False
    _bypass_analytic_depletion(sim)


def _load_overhead_oxygen_kg(sim, kg):
    sim.atom_ledger.load_external(
        "process.overhead_gas",
        {"O2": kg},
        source="test committed overhead oxygen",
        material_origin="feedstock",
    )


def _step_wall_hour(sim, species_kg_hr):
    """One real step. The evaporation provider is fixed; the walk is not."""

    flux = EvaporationFlux(
        species_kg_hr=dict(species_kg_hr),
        total_kg_hr=sum(species_kg_hr.values()),
    )

    def _flux(_equilibrium):
        # The step clears the diagnostic before this provider runs.
        # The duct law reads P_eq from the terms this write leaves.
        sim._surface_backpressure_diagnostic = {
            "closed_form_terms": {
                species: {"P_eq_Pa": 1.0}
                for species in species_kg_hr
                if species != "O2"
            },
        }
        return flux

    sim._calculate_evaporation = _flux
    sim.train.collection_route["stage3_route"] = "through"
    sim.step()
    return (
        sim._surface_backpressure_diagnostic,
        sim.condensation_model.operating_history[-1],
    )


def _assert_stored_readers(diagnostic, history, expected):
    """Duct walk, route()'s wall partial, and stage-3 stream_po2_pa."""

    assert diagnostic["duct_wall_pO2_Pa"] == expected
    assert history["wall_pO2_Pa"] == expected
    assert history["stream_po2_pa"] == expected
    if expected is None:
        assert history["sink_wall_pO2_unavailable"] is True
        return
    assert history["inlet_species_partial_pressures_pa"]["O2"] == expected


def test_hourly_controlled_o2_readers_are_the_cover_not_the_gap():
    """C3-like CONTROLLED_O2, 1.0 mbar cover, empty account.

    Every reader is 100 Pa. A chamber command above the O2 cover
    leaves a carrier gap. That gap is not the wall partial, and the
    cover key stays off the condenser species inlet.
    """

    def _hour(chamber_mbar=1.0):
        sim = _c4_crown_simulator()
        _hold_hour_wall_controls(sim)
        sim.melt.campaign = CampaignPhase.C2B
        sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
        sim.melt.p_total_mbar = chamber_mbar
        sim.melt.pO2_mbar = 1.0
        sim.melt.temperature_C = 1500.0
        diagnostic, history = _step_wall_hour(
            sim,
            # TiO2(g) is the parent oxide with no O2 leg, so an empty
            # overhead account can book the hour. CrO2 would debit O2
            # the account does not hold.
            {"TiO2_gas": 1.0e-3},
        )
        _assert_stored_readers(diagnostic, history, 100.0)
        assert "O2" not in sim.condensation_model.species_partial_pressures_mbar
        return sim

    _hour()
    gapped = _hour(chamber_mbar=5.0)
    assert gapped.condensation_model.overhead_pressure_mbar >= 5.0


def test_hourly_committed_oxygen_is_the_headspace_stock():
    """The same cover. The hour loads 1 kg O2 under a 10 mbar command.

    Every reader is nRT/V of the mol stored before this hour's vapour
    credit. The 10 mbar command is 1000 Pa and is not the partial.
    That stock is above the 100 Pa cover, so the control floor does
    not move it.
    """

    sim = _c4_crown_simulator()
    _hold_hour_wall_controls(sim)
    sim.melt.campaign = CampaignPhase.C2B
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.p_total_mbar = 10.0
    sim.melt.pO2_mbar = 1.0
    sim.melt.temperature_C = 1500.0
    _load_overhead_oxygen_kg(sim, 1.0)
    oxygen_mol = sim.atom_ledger.physical_mol_by_account(
        "process.overhead_gas"
    )["O2"]
    diagnostic, history = _step_wall_hour(sim, {"CrO2": 1.0e-3})
    stock_pa = _committed_hour_stock_pa(sim, oxygen_mol)
    assert stock_pa > 100.0
    assert stock_pa != pytest.approx(1000.0)
    _assert_stored_readers(diagnostic, history, stock_pa)


def test_hourly_zero_cover_is_the_stock_or_exact_zero():
    """A known 0 mbar cover. Committed O2 is nRT/V.

    An empty hour locks the ledger snapshot before evaporation. That
    snapshot has no O2 key, so a zero setpoint is unknown and the
    stored partial is None. Exact 0 is a snapshot key of 0 mol, not
    this locked hour.
    """

    def _hour(load_kg):
        sim = _c4_crown_simulator()
        _hold_hour_wall_controls(sim)
        sim.melt.campaign = CampaignPhase.C2B
        sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
        sim.melt.p_total_mbar = 0.2
        sim.melt.pO2_mbar = 0.0
        sim.melt.temperature_C = 1500.0
        if load_kg > 0.0:
            _load_overhead_oxygen_kg(sim, load_kg)
            oxygen_mol = sim.atom_ledger.physical_mol_by_account(
                "process.overhead_gas"
            )["O2"]
        else:
            oxygen_mol = 0.0
        diagnostic, history = _step_wall_hour(sim, {"TiO2_gas": 1.0e-3})
        if load_kg > 0.0:
            expected = _committed_hour_stock_pa(sim, oxygen_mol)
            assert expected != pytest.approx(20.0)
        else:
            assert "O2" not in sim.atom_ledger.physical_mol_by_account(
                "process.overhead_gas"
            )
            assert sim.melt._hour_wall_oxygen_cache[0][1] is None
            expected = None
        return diagnostic, history, expected

    committed, committed_history, committed_pa = _hour(1.0)
    _assert_stored_readers(committed, committed_history, committed_pa)
    empty, empty_history, empty_pa = _hour(0.0)
    _assert_stored_readers(empty, empty_history, empty_pa)
    assert empty_pa is None


@pytest.mark.parametrize("feedstock, vacuum", [("lunar_mare_low_ti", True), ("mars_basalt", False)])
def test_crown_oxygen_vents_only_into_vacuum(feedstock, vacuum):
    sim = _c4_crown_simulator(feedstock)
    sim.melt.temperature_C = 1500.0
    sim.melt.pO2_mbar = 0.2
    sim._configure_overhead_headspace(headspace_config={
        "enabled": True, "volume_m3": 1.0,
    })
    # Isolate the crown outlet from Fe uptake. SiO2 -> SiO + 1/2 O2
    # supplies a known oxygen parcel through the real melt transition.
    flux = EvaporationFlux(species_kg_hr={"SiO": 1.0}, total_kg_hr=1.0)
    sim._surface_backpressure_vector_for_flux(flux)
    assert sim._surface_backpressure_diagnostic["regime"] == "crown_capture"
    sim._credit_evaporation_transition(
        "SiO", 1.0, 1.0, sim.vapor_pressures["oxide_vapors"]["SiO"],
        apply_evaporative_redox_source_terms=False,
    )
    source = sim._overhead_holdup_mol()["O2"]
    capacity, _ = sim._cold_train_capacity_policy()
    result = sim._dispatch_overhead_bleed(
        effective_transport_capacity=sim._surface_transport(capacity)
    )
    sim._project_overhead_bleed_partition(result)
    assert (sim.melt.ambient_pressure_mbar == 0.0) is vacuum
    stored = sim.atom_ledger.mol_by_account("terminal.oxygen_melt_offgas_stored").get("O2", 0.0)
    vented = sim.atom_ledger.mol_by_account(
        "terminal.oxygen_melt_offgas_vented_to_vacuum"
    ).get("O2", 0.0)
    assert stored + vented > 0.0
    assert stored + vented + sim._overhead_holdup_mol()["O2"] == pytest.approx(source)
    assert (stored if vacuum else vented) == 0.0
    assert sim.overhead.turbine_flow_mol_hr == pytest.approx(stored)
    assert sim.overhead.O2_vented_mol_hr == pytest.approx(vented)
    assert not sim.overhead.turbine_limited


def test_hourly_overhead_pressure_includes_retained_sweep():
    from simulator.runner import build_per_hour_summary

    sim = _prepare_c3_duct_hour(_c4_crown_simulator())
    _hold_hour_wall_controls(sim)
    sim.melt.atmosphere = Atmosphere.PN2_SWEEP
    sim.melt.background_gas_species = "N2"
    sim.melt.pO2_mbar = 0.
    sim.melt.temperature_C = 2200.
    sim._configure_overhead_headspace(headspace_config={
        "enabled": True, "volume_m3": 1., "temperature_offset_K": 0.,
    })
    sim._calculate_evaporation = lambda equilibrium: EvaporationFlux()
    snapshot = sim.step()
    # External N2 contributes nRT/V to pressure only. At 2473.15 K
    # .003270285 mol in 1 m³ gives 67.25 Pa, exceeding the 20 Pa command.
    pressure = sim._surface_sweep_mol["N2"] * GAS_CONSTANT * 2473.15
    assert pressure == pytest.approx(67.246563)
    assert "N2" not in sim._overhead_holdup_mol()
    assert snapshot.overhead.composition["N2"] * 100 == pytest.approx(pressure)
    assert build_per_hour_summary(sim, snapshot)["P_total_bar"] * PA_PER_BAR == pytest.approx(
        pressure
    )


def test_crown_langmuir_film_uses_only_cover():
    sim = _c4_crown_simulator()
    sim.melt.p_total_mbar = sim.melt.pO2_mbar = .05
    boundary = {"O2": 5., "Na": 2.189412, "CrO2": .940602}
    partials, pressure = sim._langmuir_film(boundary)
    assert partials == boundary
    assert pressure == 5.


def test_crown_na_impingement_can_exceed_cover():
    sim = _c4_crown_simulator()
    sim.melt.p_total_mbar = sim.melt.pO2_mbar = .05
    sim.melt.temperature_C = 1500.
    flux = EvaporationFlux(species_kg_hr={"Na": 2.}, total_kg_hr=2.)
    sim._configure_condensation_operating_conditions(flux)
    wall = sim.condensation_model
    assert wall.overhead_pressure_mbar == pytest.approx(.05)
    na = wall.species_partial_pressures_mbar["Na"] * 100
    # q=C(p-p_sat) vanishes at saturation. At 550 K, 2 kg/h of Na
    # requires 7.885 Pa impingement even under a 5 Pa cover.
    mass = MOLAR_MASS["Na"] / 1000
    c = sim.melt.melt_surface_area_m2 / math.sqrt(2 * math.pi * mass * GAS_CONSTANT * 550)
    sink = sim._surface_backpressure_diagnostic["sink_pressures_Pa"]["Na"]
    assert (na - sink) * c * mass * 3600 == pytest.approx(2.)
    assert na > 5.
    result = wall.route(flux, sim.melt)
    assert wall.wall_species_partial_pressures_pa["Na"] == pytest.approx(na)
    assert 0. <= result.remaining_by_species["Na"] <= 2.
    for invalid in ({"Na": -1.}, {"Na": math.inf}, {"O2": .04, "Ar": .02}):
        with pytest.raises(ValueError):
            wall.configure_operating_conditions(
                campaign_name="C4", overhead_pressure_mbar=.05,
                species_partial_pressures_mbar=invalid,
            )


def test_hourly_crown_base_is_the_stored_partial():
    """C4 crown. The base is the stored partial, before q_O2 / C_vent."""

    sim = _c4_crown_simulator()
    _hold_hour_wall_controls(sim)
    sim.melt.campaign = CampaignPhase.C4
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.p_total_mbar = 0.2
    sim.melt.pO2_mbar = 0.2
    sim.melt.temperature_C = 1500.0
    # TiO2(g) is the crown hour. AlO2 would debit overhead O2 this
    # empty account does not hold, and Na would enter the stage-3
    # alkali reaction at a known partial. The face adds q_O2 / C_vent
    # only for an O2 flow. This flux has none, so the face is the base.
    diagnostic, history = _step_wall_hour(sim, {"TiO2_gas": 1.0e-6})
    assert diagnostic["regime"] == "crown_capture"
    _assert_stored_readers(diagnostic, history, 20.0)
    assert diagnostic["crown_face_pO2_Pa"] == diagnostic["duct_wall_pO2_Pa"]


def test_hourly_unavailable_cover_flags_every_reader():
    """No commanded cover. Oxide readers are unavailable, not 0 Pa.

    HARD_VACUUM does not float pO2. Na has no oxygen wall route.
    """

    from simulator.overhead import SINK_WALL_PO2_UNAVAILABLE_DETAIL

    sim = _c4_crown_simulator()
    _hold_hour_wall_controls(sim)
    sim.melt.validate_melt_pressures = lambda: None
    sim.melt.campaign = CampaignPhase.C2B
    sim.melt.atmosphere = Atmosphere.HARD_VACUUM
    sim.melt.p_total_mbar = 0.2
    sim.melt.pO2_mbar = None
    sim.melt.temperature_C = 1500.0
    def _no_oxygen_debit(*_args, **kwargs):
        # CrO2's stoich consumes overhead O2. The account is empty
        # because a committed mol would make the wall partial known.
        # The walk and route() still run; this skips only that debit.
        if kwargs.get("return_transition"):
            return 0.0, None
        return 0.0

    sim._credit_evaporation_transition = _no_oxygen_debit
    diagnostic, history = _step_wall_hour(
        sim, {"CrO2": 1.0e-3, "Na": 1.0e-4},
    )
    _assert_stored_readers(diagnostic, history, None)
    unavailable = {
        row["species"] for row in diagnostic["sink_wall_pO2_unavailable"]
    }
    assert "CrO2" in unavailable
    assert "Na" not in unavailable
    assert "Fe" not in unavailable
    assert diagnostic["sink_wall_pO2_unavailable"][0]["detail"] == (
        SINK_WALL_PO2_UNAVAILABLE_DETAIL
    )
    assert "reason" not in diagnostic["sink_wall_pO2_unavailable"][0]
    assert "sink_wall_pO2_unavailable_reason" not in diagnostic
    assert "sink_wall_pO2_unavailable" in diagnostic["flags"]
    from simulator.runner import build_per_hour_summary

    hour = build_per_hour_summary(sim, sim._make_snapshot())
    assert hour["sink_wall_pO2_unavailable"]
    for row in hour["sink_wall_pO2_unavailable"]:
        assert "reason" not in row
    assert "wall_pO2_stock_unpriced" not in hour


def test_hourly_vacuum_trace_is_the_stock_not_the_command(monkeypatch):
    """Known zero cover, vacuum, 1e-9 mol committed O2.

    Every reader is nRT/V. That trace is far below the chamber
    total, and it is not an exact 0, so the exact-zero limit does
    not run.
    """

    sim = _c4_crown_simulator()
    _hold_hour_wall_controls(sim)
    # Premise: this test measures the deliberately tiny loaded headspace
    # stock, not its subsequent melt redox response. The hour's pre-batch
    # Kress call could consume that stock before the wall snapshot; skip only
    # that reaction here so the wall reader sees the loaded mol O2 unchanged.
    # Limit: the production hour path and wall snapshot still run normally.
    monkeypatch.setattr(
        sim, "_apply_fe_redox_respeciation", lambda **_kwargs: None
    )
    sim.melt.campaign = CampaignPhase.C2B
    sim.melt.atmosphere = Atmosphere.HARD_VACUUM
    sim.melt.p_total_mbar = 0.2
    sim.melt.pO2_mbar = 0.0
    sim.melt.temperature_C = 1500.0
    headspace = dict(sim._overhead_headspace_config)
    headspace["enabled"] = True
    # Premise: this case compares the flowing share with the finite-stock
    # partial nRT/V, which requires V>0. Units are m^3; 1 m^3 makes the test
    # vessel explicit without changing a production geometry.
    headspace["volume_m3"] = 1.0
    sim._configure_overhead_headspace(headspace_config=headspace)
    sim._get_turbine_spec()
    _load_overhead_oxygen_kg(sim, 1.0e-9 * MOLAR_MASS["O2"] / 1000.0)
    oxygen_mol = sim.atom_ledger.physical_mol_by_account(
        "process.overhead_gas"
    )["O2"]
    assert oxygen_mol == pytest.approx(1.0e-9, rel=1.0e-9, abs=0.0)
    stock_pa = _headspace_stock_pa(sim, oxygen_mol)
    chamber_pa = sim.melt.p_total_mbar * 100.0
    assert sim._headspace_control_floor_pO2_bar() == 0.0
    assert stock_pa > 0.0
    assert stock_pa < 1.0
    assert stock_pa < chamber_pa
    diagnostic, history = _step_wall_hour(sim, {"TiO2_gas": 1.0e-3})
    assert sim.melt._hour_wall_oxygen_cache[0][1] == oxygen_mol
    _assert_stored_readers(diagnostic, history, stock_pa)
    assert diagnostic["duct_wall_pO2_Pa"] != 0.0
    assert diagnostic.get("crown_wall_pO2_zero_limit", []) == []
    assert "crown_wall_pO2_zero_limit" not in diagnostic["flags"]


def test_hourly_holdup_above_the_setpoint_stays_uncapped():
    """CONTROLLED_O2 at 1.0 mbar, with a stock above that setpoint.

    nRT/V exceeds 100 Pa. Every reader is that stock, not the
    setpoint and not the chamber command.
    """

    sim = _c4_crown_simulator()
    _hold_hour_wall_controls(sim)
    sim.melt.campaign = CampaignPhase.C2B
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.p_total_mbar = 1.0
    sim.melt.pO2_mbar = 1.0
    sim.melt.temperature_C = 1500.0
    _load_overhead_oxygen_kg(sim, 1.0)
    oxygen_mol = sim.atom_ledger.physical_mol_by_account(
        "process.overhead_gas"
    )["O2"]
    diagnostic, history = _step_wall_hour(sim, {"TiO2_gas": 1.0e-3})
    stock_pa = _committed_hour_stock_pa(sim, oxygen_mol)
    assert sim._headspace_control_floor_pO2_bar() * PA_PER_BAR == 100.0
    assert stock_pa > 100.0
    assert stock_pa != pytest.approx(sim.melt.p_total_mbar * 100.0)
    _assert_stored_readers(diagnostic, history, stock_pa)


def test_hourly_small_stock_segment_law_is_the_stock_not_the_share(monkeypatch):
    """A flowing O2 share above nRT/V still prices the segment law at the stock.

    The inlet partial is almost the whole chamber, and the vapour rate
    is small, so the segment's Dalton share of the committed mol is
    larger than nRT/V. Restoring max(local share, stock) keeps that
    share on the condenser oxide law, and the equality below fails.
    """

    import simulator.condensation as condensation

    sim = _c4_crown_simulator()
    _hold_hour_wall_controls(sim)
    # Premise: this compares wall pressure with a deliberately tiny loaded
    # headspace stock. Pre-batch Kress respeciation can consume some of that
    # stock, which would test redox instead of the wall segment law; isolate
    # the loaded mol O2 for this reader check. Limit: step and wall routing run.
    monkeypatch.setattr(
        sim, "_apply_fe_redox_respeciation", lambda **_kwargs: None
    )
    sim.melt.campaign = CampaignPhase.C2B
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.p_total_mbar = 0.2
    sim.melt.pO2_mbar = 0.0
    sim.melt.temperature_C = 1500.0
    headspace = dict(sim._overhead_headspace_config)
    headspace["enabled"] = True
    # Premise: this assertion compares the finite stock pressure nRT/V with
    # the flowing Dalton share, so a positive V is required. Units are m^3;
    # 1 m^3 is this test vessel, not a plant geometry assumption.
    headspace["volume_m3"] = 1.0
    sim._configure_overhead_headspace(headspace_config=headspace)
    sim._get_turbine_spec()
    _load_overhead_oxygen_kg(sim, 1.0e-6 * MOLAR_MASS["O2"] / 1000.0)
    loaded_mol = sim.atom_ledger.physical_mol_by_account(
        "process.overhead_gas"
    )["O2"]
    real_configure = sim._configure_condensation_operating_conditions

    def _configure(flux):
        real_configure(flux)
        # 0.19 mbar of 0.2 mbar. The carrier remainder stays small,
        # so the committed mol's flowing share can exceed nRT/V.
        sim.condensation_model.species_partial_pressures_mbar = {
            "TiO2_gas": 0.19,
        }
        sim.condensation_model.overhead_pressure_mbar = 0.2

    sim._configure_condensation_operating_conditions = _configure
    local_shares = []
    law_partials = []
    real_segments = condensation._segment_species_partial_pressures_pa
    real_keep = condensation._keep_declared_wall_deposit
    real_efficiency = condensation.CondensationModel._condensation_efficiency

    def _segments(*args, **kwargs):
        result = real_segments(*args, **kwargs)
        for partials in result.values():
            if "O2" in partials:
                local_shares.append(partials["O2"])
        return result

    def _keep(*args, **kwargs):
        if "pO2_Pa" in kwargs:
            law_partials.append(kwargs["pO2_Pa"])
        return real_keep(*args, **kwargs)

    def _efficiency(self, *args, **kwargs):
        if "wall_pO2_Pa" in kwargs:
            law_partials.append(kwargs["wall_pO2_Pa"])
        return real_efficiency(self, *args, **kwargs)

    condensation._segment_species_partial_pressures_pa = _segments
    condensation._keep_declared_wall_deposit = _keep
    condensation.CondensationModel._condensation_efficiency = _efficiency
    try:
        diagnostic, history = _step_wall_hour(sim, {"TiO2_gas": 1.0e-7})
    finally:
        condensation._segment_species_partial_pressures_pa = real_segments
        condensation._keep_declared_wall_deposit = real_keep
        condensation.CondensationModel._condensation_efficiency = real_efficiency

    stock_pa = _committed_hour_stock_pa(sim, loaded_mol)
    assert local_shares
    local_share = max(local_shares)
    assert local_share > stock_pa
    assert local_share != pytest.approx(stock_pa)
    _assert_stored_readers(diagnostic, history, stock_pa)
    segment_maps = sim.condensation_model.wall_species_partial_pressures_pa_by_segment
    assert segment_maps
    for partials in segment_maps.values():
        assert partials["O2"] == stock_pa
    stage_rows = sim.condensation_model.last_stage_bulk_gas
    assert stage_rows
    for row in stage_rows:
        assert row["species_partial_pressures_pa"]["O2"] == stock_pa
    assert law_partials
    for partial in law_partials:
        assert partial == stock_pa


def _disable_finite_headspace(sim):
    """Turn the production headspace off without resetting the duct."""

    headspace = dict(sim._overhead_headspace_config)
    headspace["enabled"] = False
    sim._configure_overhead_headspace(
        headspace_config=headspace,
        condenser_geometry_config=sim._overhead_condenser_geometry_config,
    )


def test_hourly_unpriced_vacuum_stock_is_unavailable_not_zero():
    """Vacuum cover, finite headspace off, committed O2 above 0.

    p = nRT/V needs a volume. With none, the stock is an unknown
    positive pressure, not 0 Pa. Every reader is None. The sink is
    0 and the species is sink_wall_pO2_unavailable with reason
    no_headspace_volume. The exact-zero limit does not run.

    The segment and stage oxide laws read that stored None. They
    do not read the transport Dalton share of the committed O2,
    and they do not read 0 Pa. The oxide-law wall deposit is 0.
    The molar-flow inlet still carries the transport share.

    Restoring setdefault('O2', 0.0) leaves that share on the law
    maps. The law partial is not None, so the assertion below fails.
    """

    from simulator.overhead import SINK_WALL_PO2_UNAVAILABLE_DETAIL
    from simulator.runner import build_per_hour_summary

    sim = _c4_crown_simulator()
    _hold_hour_wall_controls(sim)
    _disable_finite_headspace(sim)
    sim.melt.campaign = CampaignPhase.C2B
    sim.melt.atmosphere = Atmosphere.HARD_VACUUM
    sim.melt.p_total_mbar = 0.2
    sim.melt.pO2_mbar = 0.0
    sim.melt.temperature_C = 1500.0
    _load_overhead_oxygen_kg(sim, 1.0)
    assert sim._overhead_headspace_enabled() is False
    assert sim._headspace_volume_m3() == 0.0
    assert sim._headspace_control_floor_pO2_bar() == 0.0
    diagnostic, history = _step_wall_hour(sim, {"CrO2": 1.0e-3})
    assert sim.melt._hour_wall_oxygen_cache[0][1] > 0.0
    assert sim.melt._hour_wall_oxygen_cache[0][3] is None
    _assert_stored_readers(diagnostic, history, None)
    assert history["inlet_species_partial_pressures_pa"]["O2"] > 0.0
    segment_maps = sim.condensation_model.wall_species_partial_pressures_pa_by_segment
    assert segment_maps
    for partials in segment_maps.values():
        assert partials.get("O2") is None
    stage_rows = sim.condensation_model.last_stage_bulk_gas
    assert stage_rows
    for row in stage_rows:
        assert row["species_partial_pressures_pa"].get("O2") is None
    authority = sim.condensation_model.last_condensation_authority_by_species["CrO2"]
    assert authority["wall_deposit_mass_kg_hr"] == 0.0
    assert authority["stage_condensed_mass_kg_hr"] == 0.0
    wall_cr2o3_kg = sum(
        sim.atom_ledger.kg_by_account(account).get("Cr2O3", 0.0)
        for account in PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS
    )
    assert wall_cr2o3_kg == 0.0
    assert diagnostic["duct_wall_pO2_Pa"] is None
    assert diagnostic["sink_pressures_Pa"]["CrO2"] == 0.0
    rows = diagnostic["sink_wall_pO2_unavailable"]
    assert rows
    assert "sink_wall_pO2_unavailable" in diagnostic["flags"]
    assert diagnostic["sink_wall_pO2_unavailable_reason"] == "no_headspace_volume"
    for row in rows:
        assert row["reason"] == "no_headspace_volume"
        assert row["detail"] == SINK_WALL_PO2_UNAVAILABLE_DETAIL
    assert history["sink_wall_pO2_unavailable_reason"] == "no_headspace_volume"
    assert diagnostic.get("crown_wall_pO2_zero_limit", []) == []
    assert "crown_wall_pO2_zero_limit" not in diagnostic["flags"]
    assert "wall_pO2_stock_unpriced" not in diagnostic["flags"]
    hour = build_per_hour_summary(sim, sim._make_snapshot())
    assert "sink_wall_pO2_unavailable" in hour["surface_backpressure_flags"]
    assert hour["sink_wall_pO2_unavailable"]
    for row in hour["sink_wall_pO2_unavailable"]:
        assert row["reason"] == "no_headspace_volume"
    assert "wall_pO2_stock_unpriced" not in hour


def test_hourly_unpriced_controlled_stock_is_the_floor():
    """CONTROLLED_O2 at 1.0 mbar, headspace disabled, committed O2 above 0.

    The stock cannot be priced. The operator holds 1.0 mbar by
    dosing, so every reader is that floor, 100 Pa. The hour flags
    wall_pO2_stock_unpriced with reason no_headspace_volume. The
    exact-zero limit does not run.
    """

    sim = _c4_crown_simulator()
    _hold_hour_wall_controls(sim)
    _disable_finite_headspace(sim)
    sim.melt.campaign = CampaignPhase.C2B
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.p_total_mbar = 1.0
    sim.melt.pO2_mbar = 1.0
    sim.melt.temperature_C = 1500.0
    _load_overhead_oxygen_kg(sim, 1.0)
    assert sim._overhead_headspace_enabled() is False
    diagnostic, history = _step_wall_hour(sim, {"TiO2_gas": 1.0e-3})
    assert sim.melt._hour_wall_oxygen_cache[0][1] > 0.0
    assert sim.melt._hour_wall_oxygen_cache[0][3] is None
    _assert_stored_readers(diagnostic, history, 100.0)
    assert "wall_pO2_stock_unpriced" in diagnostic["flags"]
    assert diagnostic["wall_pO2_stock_unpriced"] == {
        "reason": "no_headspace_volume",
    }
    assert history["wall_pO2_stock_unpriced"] == {
        "reason": "no_headspace_volume",
    }
    assert diagnostic.get("crown_wall_pO2_zero_limit", []) == []
    assert "crown_wall_pO2_zero_limit" not in diagnostic["flags"]
    assert "sink_wall_pO2_unavailable" not in diagnostic["flags"]
    from simulator.runner import build_per_hour_summary

    hour = build_per_hour_summary(sim, sim._make_snapshot())
    assert "wall_pO2_stock_unpriced" in hour["surface_backpressure_flags"]
    assert hour["wall_pO2_stock_unpriced"] == {
        "reason": "no_headspace_volume",
    }
    for row in hour["sink_wall_pO2_unavailable"]:
        assert "reason" not in row


def test_sweep_unpriced_stock_flags_unavailable_without_oxide_rows():
    """Sweep, finite headspace off, committed O2 above 0.

    The carrier-balance return grows no oxide rows. The diagnostic
    still carries sink_wall_pO2_unavailable and the reason
    no_headspace_volume. The stored partial is None.
    """

    sim = _c4_crown_simulator()
    _hold_hour_wall_controls(sim)
    _disable_finite_headspace(sim)
    sim.melt.campaign = CampaignPhase.C2B
    sim.melt.atmosphere = Atmosphere.PN2_SWEEP
    sim.melt.p_total_mbar = 10.0
    sim.melt.pO2_mbar = 0.0
    sim.melt.temperature_C = 1500.0
    _load_overhead_oxygen_kg(sim, 1.0)
    assert sim._overhead_headspace_enabled() is False
    diagnostic, history = _step_wall_hour(sim, {"Na": 1.0e-3})
    assert diagnostic["regime"] == "carrier_balance"
    assert diagnostic["duct_wall_pO2_Pa"] is None
    assert diagnostic.get("sink_wall_pO2_unavailable", []) == []
    assert "sink_wall_pO2_unavailable" in diagnostic["flags"]
    assert diagnostic["sink_wall_pO2_unavailable_reason"] == "no_headspace_volume"
    assert history["sink_wall_pO2_unavailable_reason"] == "no_headspace_volume"
    assert "wall_pO2_stock_unpriced" not in diagnostic["flags"]


def test_crown_facing_plate_flux_clips_and_duct_keeps_series():
    """Crown q is the radiosity root. A duct hour keeps the series root."""

    from simulator.core import DEGRADED_PATH_ENGAGEMENT_KEYS

    assert "crown_flux_clipped" not in DEGRADED_PATH_ENGAGEMENT_KEYS
    sim = _c4_crown_simulator()
    sim.melt.temperature_C = 1500.0
    area_m2 = float(sim.melt.melt_surface_area_m2)
    molar_mass_kg_mol = MOLAR_MASS["Na"] / 1000.0
    surface_K_mol_s_Pa = 5.0e-6
    conductance = 1.0e-3
    equilibrium_Pa = 4.0
    sink_Pa = 0.5
    temperature_melt_K = 1500.0 + 273.15
    temperature_crown_K = 550.0
    record = {
        "species": "Na",
        "sink_Pa": sink_Pa,
        "p_eq_ref_Pa": equilibrium_Pa,
        "p_o2_exponent": 0.0,
        "p_o2_ref_Pa": 0.0,
        "r_interface": area_m2 / (surface_K_mol_s_Pa * molar_mass_kg_mol),
        "r_melt": 0.0,
        "r_gas": 0.0,
        "molar_mass_kg_mol": molar_mass_kg_mol,
        "nu_o2": 0.0,
    }
    geometry = {
        "A_crown_m2": area_m2,
        "alpha_crown": 1.0,
        "T_crown_K": temperature_crown_K,
        "T_melt_K": temperature_melt_K,
    }
    state = {
        "regime": "crown_capture",
        "status": "ok",
        "conductance_mol_s_Pa": {"Na": conductance},
        "flags": ["crown_geometry_defaulted"],
        "crown_geometry": geometry,
    }

    def _solve(regime_state):
        return sim.overhead_model._duct_source_at_pressure(
            [record],
            total_pressure_Pa=20.0,
            oxygen_partial_Pa=0.0,
            oxygen_species="O2",
            oxygen_sink_Pa=0.0,
            area_m2=area_m2,
            reference_film_pressure_Pa=1.0,
            state=regime_state,
        )

    # Bm = a AJm + (1-a) F AJc. F Bm < AJc for this small a,
    # so the bare surface returns all arrivals, including at +inf.
    a = surface_K_mol_s_Pa * math.sqrt(
        2 * math.pi * molar_mass_kg_mol * GAS_CONSTANT_J_MOL_K * temperature_melt_K
    ) / area_m2
    bm = surface_K_mol_s_Pa * equilibrium_Pa / (1 - (1-a)*0.9**2)
    for limits in ([], [{"species": "Na", "outcome": "no_capture"}]):
        solved = _solve(dict(state, crown_wall_pO2_zero_limit=limits))
        q = (1 - 0.9**2) * bm
        assert solved["flows_mol_s"]["Na"] == pytest.approx(q, rel=1.0e-12)
        assert solved["partial_pressures_Pa"]["Na"] == pytest.approx(
            0.9 * bm / conductance, rel=1.0e-12
        )
        assert "crown_flux_clipped" in solved["state"]["flags"]
        row = solved["state"]["crown_uncaptured_vented"][0]
        assert row["mol"] == pytest.approx(q * 3600, rel=1.0e-12)

    duct_state = {
        "regime": "free_molecular",
        "status": "ok",
        "conductance_mol_s_Pa": {"Na": conductance},
        "flags": [],
    }
    duct = _solve(duct_state)
    series_p = (
        surface_K_mol_s_Pa * equilibrium_Pa + conductance * sink_Pa
    ) / (surface_K_mol_s_Pa + conductance)
    assert duct["partial_pressures_Pa"]["Na"] == pytest.approx(
        series_p, rel=1.0e-12
    )
    assert duct["flows_mol_s"]["Na"] == pytest.approx(
        conductance * (series_p - sink_Pa), rel=1.0e-12
    )
    assert "crown_flux_clipped" not in duct["state"]["flags"]


def test_crown_clip_survives_depletion_of_another_species(monkeypatch):
    """A clipped crown species stays flagged when another species depletes.

    The radiosity clip is decided before inventory depletion. The
    mismatch republish rebuilds the crown partials from the committed
    flux and would otherwise drop ``crown_flux_clipped``. The flag is
    the radiosity floor, not a degraded-path key.
    """

    from simulator.core import DEGRADED_PATH_ENGAGEMENT_KEYS

    assert "crown_flux_clipped" not in DEGRADED_PATH_ENGAGEMENT_KEYS
    sim = _c4_crown_simulator()
    sim.melt.temperature_C = 1500.0
    sim.melt.pO2_mbar = 0.2
    _install_passthrough_vapour_batch(sim)
    area_m2 = float(sim.melt.melt_surface_area_m2)
    surface_k = 5.0e-6
    temperature_melt_k = 1500.0 + 273.15
    temperature_crown_k = 550.0
    # Na is supply limited at the crown. Halving K triggers republication.
    equilibrium_pa = {"Na": 0.1, "K": 100.0}
    browning_na_pa = 1.0e6 * math.exp(
        11.9463
        - 12633.73 / temperature_crown_k
        - 0.4672 * math.log(temperature_crown_k)
    )
    potassium_pa = 10.0 ** (
        9.45718 - 4691.58 / (temperature_crown_k + 24.195)
    )
    thermal = math.sqrt(temperature_melt_k / temperature_crown_k)
    assert equilibrium_pa["Na"] - browning_na_pa * thermal < 0.0
    assert equilibrium_pa["K"] - potassium_pa * thermal > 0.0

    def _resistance(species):
        molar_mass = MOLAR_MASS[species] / 1000.0
        return area_m2 / (surface_k * molar_mass), molar_mass

    def _dispatch(_intent, *, control_inputs, redox_state=None):
        del redox_state
        partials = dict(control_inputs["overhead_partials_Pa"])
        rates = {}
        series = {}
        for species, equilibrium in equilibrium_pa.items():
            resistance, molar_mass = _resistance(species)
            pressure = float(partials.get(species, 0.0))
            rates[species] = (
                surface_k
                * max(0.0, equilibrium - pressure)
                * molar_mass
                * 3600.0
            )
            series[species] = {
                "P_eq_Pa": equilibrium,
                "P_bulk_Pa": pressure,
                "r_interface": resistance,
                "r_gas": 0.0,
                "r_melt": 0.0,
            }
        return types.SimpleNamespace(
            status="ok",
            diagnostic={
                "evaporation_flux_kg_hr": rates,
                "evaporation_series_resistance": series,
            },
        )

    def _halve_potassium(raw_rates, **kwargs):
        supply_out = kwargs.get("supply_out")
        depleted = {}
        for species, rate in raw_rates.items():
            value = max(0.0, float(rate))
            if str(species) == "K":
                value *= 0.5
            depleted[str(species)] = value
            if isinstance(supply_out, dict):
                supply_out[str(species)] = value
        return depleted

    monkeypatch.setattr(
        sim, "_analytic_evaporation_depletion_rates", _halve_potassium
    )
    sim._dispatch_only = _dispatch
    equilibrium = types.SimpleNamespace(
        vapor_pressures_Pa=dict(equilibrium_pa),
        vapor_pressures_source={},
        activity_coefficients={},
        diagnostics={},
        liquid_fraction=1.0,
    )
    try:
        flux = evaporation_module.EvaporationMixin._calculate_surface_closed_evaporation(
            sim, equilibrium
        )
    except evaporation_module.EvaporationFluxRefusal as exc:
        state = dict(exc.diagnostic.get("surface_backpressure", {}) or {})
        pytest.fail(
            f"{exc.reason}: detail={exc.diagnostic.get('detail')!r}, "
            f"partials={state.get('partial_pressures_Pa')!r}, "
            f"flags={state.get('flags')!r}"
        )
    diagnostic = sim._surface_backpressure_diagnostic
    raw_k = diagnostic["closed_form_terms"]["K"]["q_mol_s"] * MOLAR_MASS["K"] * 3.6
    assert diagnostic["committed_flux_balance"] is True
    assert diagnostic["regime"] == "crown_capture"
    a = surface_k * math.sqrt(
        2 * math.pi * MOLAR_MASS["Na"] / 1000 * GAS_CONSTANT_J_MOL_K * temperature_melt_k
    ) / area_m2
    q_na = surface_k * equilibrium_pa["Na"] * (1 - 0.9**2) / (1 - (1-a)*0.9**2)
    na_kg_hr = q_na * (MOLAR_MASS["Na"] / 1000.0) * 3600.0
    assert flux.species_kg_hr["K"] == pytest.approx(0.5 * raw_k, rel=1.0e-9)
    assert flux.species_kg_hr["Na"] == pytest.approx(na_kg_hr, rel=1.0e-9)
    assert "crown_flux_clipped" in diagnostic["flags"]
    assert "crown_uncaptured_vented" in diagnostic["flags"]
    na_vent = [r for r in diagnostic["crown_uncaptured_vented"] if r["species"] == "Na"]
    assert na_vent[0]["species"] == "Na"
    assert na_vent[0]["account"] == "terminal.offgas"
    assert na_vent[0]["mol"] == pytest.approx(q_na * 3600.0, rel=1.0e-9)
    incident = 0.9 * q_na / (1 - 0.9**2)
    assert diagnostic["partial_pressures_Pa"]["Na"] == pytest.approx(
        incident / diagnostic["conductance_mol_s_Pa"]["Na"], rel=1.0e-6, abs=1.0e-18
    )


def test_crown_vent_row_mol_is_committed_kg_over_molar_mass():
    """The flag mol is the booked debit, including a zero commit."""

    from simulator.evaporation import _crown_vent_rows_at_booked_rate

    rows = [{
        "species": "Na",
        "mol": 2.0,
        "account": "terminal.offgas",
    }]
    booked = _crown_vent_rows_at_booked_rate(
        rows,
        committed_kg_hr={"Na": 0.023},
        molar_mass_kg_mol_by_species={"Na": 0.023},
    )
    assert booked == [{
        "species": "Na",
        "mol": 1.0,
        "capture_mol": 0.0,
        "account": "terminal.offgas",
    }]
    zero = _crown_vent_rows_at_booked_rate(
        rows,
        committed_kg_hr={},
        molar_mass_kg_mol_by_species={"Na": 0.023},
    )
    assert zero[0]["mol"] == 0.0
    assert zero[0]["species"] == "Na"


def test_crown_vent_flag_reports_the_depleted_na_commit(monkeypatch):
    """Halving Na's commit halves the vent flag. The solve mol does not.

    The gap is the inventory substep, committed/raw = -expm1(-k)/k,
    not a second sample and not a rounding step. The flag mol is
    committed kilograms over molar mass for this bare hot crown.
    """

    sim = _c4_crown_simulator()
    sim.melt.temperature_C = 1500.0
    sim.melt.pO2_mbar = 0.2
    _install_passthrough_vapour_batch(sim)
    area_m2 = float(sim.melt.melt_surface_area_m2)
    surface_k = 5.0e-6
    temperature_melt_k = 1500.0 + 273.15
    temperature_crown_k = 550.0
    equilibrium_pa = {"Na": 0.1, "K": 100.0}
    browning_na_pa = 1.0e6 * math.exp(
        11.9463
        - 12633.73 / temperature_crown_k
        - 0.4672 * math.log(temperature_crown_k)
    )
    potassium_pa = 10.0 ** (
        9.45718 - 4691.58 / (temperature_crown_k + 24.195)
    )
    thermal = math.sqrt(temperature_melt_k / temperature_crown_k)
    assert equilibrium_pa["Na"] - browning_na_pa * thermal < 0.0
    assert equilibrium_pa["K"] - potassium_pa * thermal > 0.0

    def _resistance(species):
        molar_mass = MOLAR_MASS[species] / 1000.0
        return area_m2 / (surface_k * molar_mass), molar_mass

    def _dispatch(_intent, *, control_inputs, redox_state=None):
        del redox_state
        partials = dict(control_inputs["overhead_partials_Pa"])
        rates = {}
        series = {}
        for species, equilibrium in equilibrium_pa.items():
            resistance, molar_mass = _resistance(species)
            pressure = float(partials.get(species, 0.0))
            rates[species] = (
                surface_k
                * max(0.0, equilibrium - pressure)
                * molar_mass
                * 3600.0
            )
            series[species] = {
                "P_eq_Pa": equilibrium,
                "P_bulk_Pa": pressure,
                "r_interface": resistance,
                "r_gas": 0.0,
                "r_melt": 0.0,
            }
        return types.SimpleNamespace(
            status="ok",
            diagnostic={
                "evaporation_flux_kg_hr": rates,
                "evaporation_series_resistance": series,
            },
        )

    def _halve_sodium(raw_rates, **kwargs):
        supply_out = kwargs.get("supply_out")
        depleted = {}
        for species, rate in raw_rates.items():
            value = max(0.0, float(rate))
            if str(species) == "Na":
                value *= 0.5
            depleted[str(species)] = value
            if isinstance(supply_out, dict):
                supply_out[str(species)] = value
        return depleted

    monkeypatch.setattr(
        sim, "_analytic_evaporation_depletion_rates", _halve_sodium
    )
    sim._dispatch_only = _dispatch
    equilibrium = types.SimpleNamespace(
        vapor_pressures_Pa=dict(equilibrium_pa),
        vapor_pressures_source={},
        activity_coefficients={},
        diagnostics={},
        liquid_fraction=1.0,
    )
    flux = evaporation_module.EvaporationMixin._calculate_surface_closed_evaporation(
        sim, equilibrium
    )
    diagnostic = sim._surface_backpressure_diagnostic
    a = surface_k * math.sqrt(
        2 * math.pi * MOLAR_MASS["Na"] / 1000 * GAS_CONSTANT_J_MOL_K * temperature_melt_k
    ) / area_m2
    q_na = surface_k * equilibrium_pa["Na"] * (1 - 0.9**2) / (1 - (1-a)*0.9**2)
    na_kg_hr = q_na * (MOLAR_MASS["Na"] / 1000.0) * 3600.0
    molar_na = MOLAR_MASS["Na"] / 1000.0
    assert flux.species_kg_hr["Na"] == pytest.approx(0.5 * na_kg_hr, rel=1.0e-9)
    assert "crown_uncaptured_vented" in diagnostic["flags"]
    assert "crown_flux_clipped" in diagnostic["flags"]
    na_vent = [r for r in diagnostic["crown_uncaptured_vented"] if r["species"] == "Na"]
    assert na_vent[0]["species"] == "Na"
    assert na_vent[0]["account"] == "terminal.offgas"
    assert na_vent[0]["mol"] == pytest.approx(
        flux.species_kg_hr["Na"] / molar_na, rel=1.0e-9,
    )
    assert na_vent[0]["mol"] == pytest.approx(0.5 * q_na * 3600.0, rel=1.0e-9)
    assert abs(na_vent[0]["mol"] - q_na * 3600.0) > 1.0e-6 * q_na * 3600.0


def _crown_hour(sim, pressure, saturation, *, a=1.0, f=0.9, stock=0.0):
    # Normalize AJ to P mol/h at equal temperature and area.
    mass = MOLAR_MASS["K"] / 1000
    area = math.sqrt(2 * math.pi * mass * GAS_CONSTANT_J_MOL_K * 1800) / 3600
    _, incident, term, _ = sim.overhead_model._crown_facing_plate_flux_mol_s(
        {"species": "K", "p_eq_ref_Pa": pressure, "sink_Pa": saturation,
         "molar_mass_kg_mol": mass, "r_interface": area * 3600 / (a * mass),
         "p_o2_exponent": 0.0, "p_o2_ref_Pa": 0.0},
        oxygen_partial_Pa=0.0, escape_conductance_mol_s_Pa=1/3600,
        area_m2=area, crown_geometry={
            "T_melt_K": 1800, "T_crown_K": 1800, "A_crown_m2": area,
            "alpha_crown": 1.0, "view_factor": f, "deposit_mol": {"K": stock},
        },
    )
    capture = term["capture_mol_s"] * 3600
    vent = term["vent_mol_s"] * 3600
    # At unit crown sticking and C=1/3600 mol/(s Pa), the
    # incident pressure in Pa equals F Bm in mol/h.
    bm = incident / f
    bc = min(saturation, incident + stock)
    assert bm == pytest.approx(a * pressure + (1 - a) * f * bc)
    loss = bm - f * bc
    assert vent >= 0
    assert capture + vent == pytest.approx(loss)
    assert term["q_mol_s"] * 3600 == pytest.approx(max(loss, 0))
    return capture, vent, loss


def test_crown_limits_and_crossover():
    sim = _c4_crown_simulator()
    assert _crown_hour(sim, 1, 1, a=0.13, f=1, stock=1) == pytest.approx((0, 0, 0))
    assert _crown_hour(sim, 2, 1, a=0.13, f=1) == pytest.approx((0.13, 0, 0.13))
    assert _crown_hour(sim, 1, 0) == pytest.approx((0.9, 0.1, 1))
    assert _crown_hour(sim, 1, 2) == pytest.approx((0, 0.19, 0.19))
    assert _crown_hour(sim, 1, 2, f=1) == pytest.approx((0, 0, 0))
    for a in (0.13, 1):
        for stock in (0, 0.1):
            # C = F a Jm - (1-(1-a)F²) Jc = -D/hour.
            cross = (1 - (1-a)*0.9**2 - stock) / (0.9*a)
            losses = [_crown_hour(sim, cross + dx, 1, a=a, stock=stock)[2]
                      for dx in (-1e-8, 0, 1e-8)]
            assert losses[0] < losses[1] < losses[2]
            assert losses[2] - losses[0] <= 2.01e-8


def test_c4_crown_is_condensed_product_without_wall_fouling():
    from simulator.account_ids import CROWN_ACCOUNT
    from simulator.accounting.queries import AccountingQueries
    from simulator.accounting.yield_disposition import build_yield_disposition
    from simulator.condensation import _simulator_purity_report
    from simulator.runner import _wall_deposit_report_kg, _wall_fouling_report
    from simulator.three_product_report import classify_products, build_product_story
    from simulator.trace import wall_deposit_by_segment_species_kg

    sim = _c4_crown_simulator()
    ledger = sim.atom_ledger

    def coating():
        wall = _wall_deposit_report_kg(ledger.mol_by_account(), ledger.registry, {})
        segments = wall_deposit_by_segment_species_kg(ledger)
        return wall, segments, _wall_fouling_report(wall, wall_deposit_by_segment_species=segments)

    before = coating()
    products = sim.product_ledger()
    for species in ("Mg", "Na", "K"):
        ledger.load_external_mol("process.overhead_gas", {species: 1.0},
                                 source="C4 emission", material_origin="feedstock")
        sim._book_crown_exchange(
            {"species": species, "mol": 0.1, "capture_mol": 0.9},
            MOLAR_MASS[species] / 1000,
        )
    deposit = ledger.project_account_kg(CROWN_ACCOUNT)
    queries = AccountingQueries(sim)
    for sp in ("Mg", "Na", "K"):
        assert deposit[sp] == pytest.approx(0.9 * MOLAR_MASS[sp] / 1000)
        assert sim.product_ledger()[sp] == pytest.approx(products.get(sp, 0) + deposit[sp])
        assert queries.condensation_totals_with_terminal_oxygen()[sp] == pytest.approx(deposit[sp])
        assert queries.condensation_train_kg_cumulative()[sp] == pytest.approx(deposit[sp])
    purity = _simulator_purity_report(sim)["mg_crown"]
    assert purity["purity_fraction"] == pytest.approx(deposit["Mg"] / sum(deposit.values()))
    assert set(purity["impurity_species_kg"]) == {"Na", "K"}
    classified = classify_products(sim)
    assert classified["ingots_metals"]["species_kg"] == {"Mg": deposit["Mg"]}
    story = build_product_story(sim, terminal_rump_by_species={}, classification=classified)
    assert set(story["off_spec_condensate"]["species_kg"]) == {"Na", "K"}
    rows = build_yield_disposition(sim)["fraction_table"]["rows"]
    for row in rows:
        if row["element"] in deposit:
            assert row["destination_mol_atoms"]["product_condensed"] == pytest.approx(0.9)
    assert coating() == before
    assert ledger.assert_balanced()


def test_crown_deposit_returns_and_vents_over_three_hours():
    from simulator.account_ids import CROWN_ACCOUNT

    sim = _c4_crown_simulator()
    sim.melt.temperature_C = 1500.0
    sim._freeze_gate_config["enabled"] = False
    ledger = sim.atom_ledger
    mass = MOLAR_MASS["K"] / 1000
    accounts = ("process.reagent_inventory", CROWN_ACCOUNT, "terminal.offgas", "process.overhead_gas")

    def atoms(account):
        return ledger.physical_mol_by_account(account).get("K", 0.0)

    initial = sum(map(atoms, accounts))
    for pressure, saturation in [(2, 0), (0, 1), (0, 10)]:
        before = atoms(CROWN_ACCOUNT)
        capture, vent, loss = _crown_hour(sim, pressure, saturation, stock=before)
        debit = max(loss, 0)
        if debit:
            ledger.load_external_mol("process.overhead_gas", {"K": debit},
                                     source="test emission", material_origin="feedstock")
            initial += debit
        sim._book_crown_exchange({"species": "K", "mol": vent, "capture_mol": capture},
                                 debit * mass)
        assert atoms(CROWN_ACCOUNT) == pytest.approx(before + capture)
        assert sum(map(atoms, accounts)) == pytest.approx(initial)
    assert ledger.assert_balanced()
    assert atoms(CROWN_ACCOUNT) == pytest.approx(0)
    assert atoms("process.cleaned_melt") == 0
    assert atoms("process.reagent_inventory") == pytest.approx(1.62)
    assert sim._redox_source_notices_this_hr[-1]["kind"] == "crown_return_unreacted"
    assert atoms("terminal.offgas") == pytest.approx(0.38)
    assert atoms("process.condensation_train") == 0
    assert atoms("terminal.oxygen_melt_offgas_vented_to_vacuum") == 0
    assert atoms("terminal.oxygen_melt_offgas_stored") == 0


@pytest.mark.parametrize("ferric", [False, True])
def test_crown_na_return_reduces_iron_from_the_committed_extent(ferric):
    from simulator.account_ids import CROWN_ACCOUNT

    sim = _c4_crown_simulator()
    sim.melt.temperature_C = 1150.0
    sim._freeze_gate_config["enabled"] = False
    ledger = sim.atom_ledger
    melt = "process.cleaned_melt"
    if ferric:
        ledger.load_external_mol(melt, {"Fe2O3": 2.0}, material_origin="feedstock")
    before = ledger.mol_by_account(melt)
    fe = ledger.mol_by_account("process.metal_phase").get("Fe", 0)
    # A 10 mol stock emits into a depleted source. F=0.9 returns
    # 9 mol and the one-hour Na law offers 1/3 of that for reduction.
    ledger.load_external_mol(CROWN_ACCOUNT, {"Na": 10.0}, material_origin="feedstock")
    sim._book_crown_exchange({"species": "Na", "mol": 1, "capture_mol": -10}, 0.0)
    after = ledger.mol_by_account(melt)
    assert after.get("Na", 0) == 0
    assert after["Na2O"] - before["Na2O"] == pytest.approx(1.5)
    assert ledger.mol_by_account("process.reagent_inventory")["Na"] == pytest.approx(6)
    # Ferric reduction produces 2 FeO and consumes half an O2
    # equivalent per Na2O. FeO reduction produces Fe with no excess.
    assert after["FeO"] - before["FeO"] == pytest.approx(3 if ferric else -1.5)
    assert ledger.mol_by_account("process.metal_phase").get("Fe", 0) - fe == pytest.approx(
        0 if ferric else 1.5
    )
    assert sim._redox_source_terms_this_hr.get("redox_source:crown_return_Na", 0) == pytest.approx(
        -0.75 if ferric else 0
    )
    assert ledger.assert_balanced()


def test_crown_mg_return_reduces_alumina():
    from simulator.account_ids import CROWN_ACCOUNT

    sim = _c4_crown_simulator()
    sim.melt.temperature_C = 1150.0
    sim._freeze_gate_config["enabled"] = False
    ledger = sim.atom_ledger
    before = ledger.mol_by_account("process.cleaned_melt")
    ledger.load_external_mol(CROWN_ACCOUNT, {"Mg": 10.0}, material_origin="feedstock")
    sim._book_crown_exchange({"species": "Mg", "mol": 1, "capture_mol": -10}, 0.0)
    after = ledger.mol_by_account("process.cleaned_melt")
    # 3 Mg + Al2O3 -> 3 MgO + 2 Al, limited to the returned 9 mol.
    extent = before["Al2O3"] - after["Al2O3"]
    assert 0 < extent <= 3
    assert after.get("Mg", 0) == 0
    assert after["MgO"] - before["MgO"] == pytest.approx(3 * extent)
    assert ledger.mol_by_account("process.metal_phase")["Al"] == pytest.approx(2 * extent)
    assert ledger.mol_by_account("process.reagent_inventory")["Mg"] == pytest.approx(9 - 3 * extent)
    assert ledger.assert_balanced()


def test_crown_return_without_reaction_is_explicitly_held():
    from simulator.account_ids import CROWN_ACCOUNT

    sim = _c4_crown_simulator()
    sim.atom_ledger.load_external_mol(CROWN_ACCOUNT, {"Zn": 1.0}, material_origin="feedstock")
    sim._book_crown_exchange({"species": "Zn", "mol": 0.1, "capture_mol": -1}, 0.0)
    notice = sim._redox_source_breakdown_diagnostic()["notices"][-1]
    assert notice["kind"] == "crown_return_unreacted"
    assert notice["reason"] == "no_reduction_path"
    assert notice["destination"] == "process.reagent_inventory"
    assert sim.atom_ledger.mol_by_account(notice["destination"])["Zn"] == pytest.approx(0.9)
    assert sim.atom_ledger.assert_balanced()


def test_sio_balance_solves_o2_coproduct_with_film_and_stored_vector(
    monkeypatch,
):
    from simulator.condensation import _knudsen_number
    from simulator.config import DEFAULT_DATA_DIR, load_config_bundle
    config = load_config_bundle(DEFAULT_DATA_DIR)
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        config.setpoints,
        config.feedstocks,
        config.vapor_pressures,
    )
    sim.load_batch("lunar_mare_low_ti", mass_kg=100.0)
    sim._get_turbine_spec()
    sim.overhead_model.pipe_diameter_m = 0.12
    sim.overhead_model.pipe_length_m = 1.0
    sim.melt.temperature_C = 1600.0
    sim.melt.atmosphere = Atmosphere.HARD_VACUUM
    _install_passthrough_vapour_batch(sim)
    _bypass_analytic_depletion(sim)
    _disable_test_surface_gas_film(sim)
    batch_resolutions = []
    real_batch_resolver = sim._resolve_evaporation_vapour_batch

    def _count_batch_resolution(*args, **kwargs):
        batch_resolutions.append(None)
        return real_batch_resolver(*args, **kwargs)

    monkeypatch.setattr(
        sim,
        "_resolve_evaporation_vapour_batch",
        _count_batch_resolution,
    )
    real_bounded_solve = (
        sim.overhead_model.solve_bounded_surface_partial_pressure
    )
    bounded_solve_calls = []
    ledger_reads_inside_residual = []
    in_residual = False
    real_kg_by_account = sim.atom_ledger.kg_by_account

    def _count_ledger_read(account=None):
        if in_residual:
            ledger_reads_inside_residual.append(account)
        return real_kg_by_account(account)

    monkeypatch.setattr(sim.atom_ledger, "kg_by_account", _count_ledger_read)

    def _spy_bounded_solve(**kwargs):
        bounded_solve_calls.append(kwargs)
        residual = kwargs["residual_at_partial"]

        def _ledger_free_residual(partial):
            nonlocal in_residual
            in_residual = True
            try:
                return residual(partial)
            finally:
                in_residual = False

        return real_bounded_solve(
            **{**kwargs, "residual_at_partial": _ledger_free_residual}
        )

    monkeypatch.setattr(
        sim.overhead_model,
        "solve_bounded_surface_partial_pressure",
        _spy_bounded_solve,
    )

    equilibrium_Pa = 30.0
    surface_K_mol_s_Pa = 1.0e-5
    molar_mass_kg_mol = MOLAR_MASS["SiO"] / 1000.0
    provider_partials = []

    def _dispatch(_intent, *, control_inputs, redox_state=None):
        del redox_state
        partials = dict(control_inputs["overhead_partials_Pa"])
        provider_partials.append(partials)
        rate_kg_hr = (
            surface_K_mol_s_Pa
            * max(0.0, equilibrium_Pa - partials.get("SiO", 0.0))
            * molar_mass_kg_mol
            * 3600.0
        )
        resistance = (
            sim.melt.melt_surface_area_m2
            / (surface_K_mol_s_Pa * molar_mass_kg_mol)
        )
        return types.SimpleNamespace(
            status="ok",
            diagnostic={
                "evaporation_flux_kg_hr": {"SiO": rate_kg_hr},
                "evaporation_series_resistance": {
                    "SiO": {
                        "P_eq_Pa": equilibrium_Pa,
                        "P_bulk_Pa": partials.get("SiO", 0.0),
                        "r_interface": resistance,
                        "r_gas": 0.0,
                        "r_melt": 0.0,
                    },
                },
            },
        )

    sim._dispatch_only = _dispatch
    equilibrium = types.SimpleNamespace(
        vapor_pressures_Pa={"SiO": equilibrium_Pa},
        vapor_pressures_source={},
        activity_coefficients={},
        diagnostics={},
        liquid_fraction=1.0,
    )
    flux = evaporation_module.EvaporationMixin._calculate_surface_closed_evaporation(
        sim, equilibrium
    )

    balance_flux = sim._surface_backpressure_source_flux(flux)
    diagnostic = sim._surface_backpressure_diagnostic
    cover = sim.overhead_model.surface_cover_partials_Pa(sim.melt)
    q_o2_mol_s = (
        balance_flux.species_kg_hr["O2"]
        / (MOLAR_MASS["O2"] / 1000.0)
        / 3600.0
    )
    sink_o2_Pa = diagnostic["sink_pressures_Pa"]["O2"]
    temperature_K = sim.melt.temperature_C + 273.15
    surface_total_Pa = sum(sim._surface_backpressure_partials_Pa.values())
    pipe_diameter_m = sim.overhead_model.pipe_diameter_m
    expected_kn = _knudsen_number(
        surface_total_Pa,
        temperature_K,
        pipe_diameter_m,
        carrier_gas=sim._resolve_condensation_carrier_gas(),
    )
    # SiO2 -> SiO + 1/2 O2. Both see the same mixture speed.
    mixture = (2 * MOLAR_MASS["SiO"] + MOLAR_MASS["O2"]) / 3000
    expected_o2_conductance = _expected_duct_conductance(
        sim.overhead_model, temperature_K, mixture, surface_total_Pa,
        sum(diagnostic["sink_pressures_Pa"].values()), expected_kn,
    )
    expected_o2_Pa = (
        sink_o2_Pa + q_o2_mol_s / expected_o2_conductance
    )
    stored_o2_Pa = sim._surface_backpressure_partials_Pa["O2"]

    assert flux.species_kg_hr["SiO"] > 0.0
    assert q_o2_mol_s > 0.0
    assert sink_o2_Pa == pytest.approx(0.0)
    assert expected_o2_Pa > sink_o2_Pa
    assert diagnostic["conductance_mol_s_Pa"]["O2"] == pytest.approx(
        expected_o2_conductance
    )
    assert stored_o2_Pa - cover.get("O2", 0.0) == pytest.approx(
        expected_o2_Pa
    )
    assert len(provider_partials) == 1
    assert "O2" not in provider_partials[0]
    assert diagnostic["residual_Pa"] <= diagnostic["tolerance_Pa"]
    expected_sio_kg_hr = (
        surface_K_mol_s_Pa
        * max(
            0.0,
            equilibrium_Pa
            - sim._surface_backpressure_partials_Pa["SiO"],
        )
        * molar_mass_kg_mol
        * 3600.0
    )
    assert flux.species_kg_hr["SiO"] == pytest.approx(expected_sio_kg_hr)
    assert len(bounded_solve_calls) >= 2
    assert len(batch_resolutions) == 1
    assert not ledger_reads_inside_residual
    assert diagnostic["knudsen_number"] == pytest.approx(expected_kn)


def test_uncommitted_evaporation_transition_is_removed_from_tick_flux(
    monkeypatch,
):
    sim = _gas_train_sim()
    sim._configure_overhead_headspace(
        headspace_config={
            **sim._overhead_headspace_config,
            "volume_m3": 1.0,
        }
    )
    flux = EvaporationFlux(total_kg_hr=1.0, species_kg_hr={"Fe": 1.0})
    monkeypatch.setattr(
        sim.condensation_model,
        "route",
        lambda _flux, _melt: CondensationRouteResult(
            remaining_by_species={"Fe": 1.0},
            condensed_by_stage_species={},
        ),
    )
    monkeypatch.setattr(
        sim,
        "_route_evaporated_species_to_condensation",
        lambda *_args, **_kwargs: {},
    )
    sim.melt.campaign = CampaignPhase.C2A
    sim.melt.temperature_C = 1500.0
    sim._apply_native_fe_saturation_split = lambda **_kwargs: None
    sim._update_temperature = lambda: None
    sim._get_equilibrium = lambda: object()
    sim._calculate_evaporation = lambda _equilibrium: flux
    _bypass_analytic_depletion(sim)

    cleaned_before = sim.atom_ledger.kg_by_account("process.cleaned_melt")
    sim.step()

    assert sim.record.snapshots[-1].evap_flux.species_kg_hr == {}
    assert sim._melt_headspace_composition_mbar == {}
    assert sim.atom_ledger.kg_by_account("process.cleaned_melt") == pytest.approx(
        cleaned_before
    )


def test_commanded_po2_numerical_floor_when_all_inputs_zero():
    """All three inputs at zero: composition['O2']=0, melt.pO2_mbar=0,
    atmosphere = O₂-controlled. The setpoint floor is 0 (no-op); only
    the ``_PO2_VACUUM_FLOOR_BAR=1e-9`` numerical guard remains. This
    is the divide-by-zero guard for the 1/√pO₂ SiO suppression and
    the K/pO₂ Ellingham term — NOT a recipe synthetic floor."""
    sim = _sio_o2_train_sim()
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.pO2_mbar = 0.0
    sim.overhead.composition = {"O2": 0.0}
    assert sim._commanded_pO2_bar() == pytest.approx(1e-9)


@pytest.mark.parametrize("atmosphere", _O2_FLOORED)
def test_overhead_writer_raises_p_total_to_setpoint_in_o2_modes(atmosphere):
    """Phase A chunk-review P1 invariant (commit 03c1c45): under
    finite-headspace ON + O₂-controlled atmosphere + non-trivial
    setpoint, ``gas.pressure_mbar`` must be at least ``melt.pO2_mbar``
    so the reported total pressure never falls below the O₂ partial
    pressure (impossible gas state otherwise). Drives the existing
    ``OverheadGasModel`` via the canonical positional signature
    ``update(evap_flux, melt, train, ...)``."""
    from simulator.state import (
        CondensationTrain,
        EvaporationFlux,
        MeltState,
    )
    from simulator.overhead import OverheadGasModel

    melt = MeltState()
    melt.atmosphere = atmosphere
    melt.pO2_mbar = 1.5
    melt.temperature_C = 1500.0
    train = CondensationTrain.create_default()
    flux = EvaporationFlux()

    model = OverheadGasModel({"enabled": True, "volume_m3": 1.0})
    gas = model.update(flux, melt, train)

    # Under the documented invariant, both O2 partial and total must
    # be at the setpoint (or higher). P_total < pO2 is impossible.
    assert gas.composition.get("O2", 0.0) >= 1.5, (
        f"O2 floor not applied for {atmosphere}: "
        f"got {gas.composition.get('O2', 0.0)}"
    )
    assert gas.pressure_mbar >= 1.5, (
        f"P_total fell below pO2 floor for {atmosphere}: "
        f"P_total={gas.pressure_mbar} < pO2=1.5"
    )
    assert gas.pressure_mbar >= gas.composition["O2"]


@pytest.mark.parametrize("atmosphere", _O2_NOT_FLOORED)
@pytest.mark.parametrize("headspace_enabled", [False, True])
def test_overhead_writer_leaves_o2_alone_outside_o2_modes(
    atmosphere, headspace_enabled
):
    """Decision matrix complement — under non-O₂-controlled
    atmospheres, the Phase A commanded-pO2 floor block in
    ``simulator/overhead.py`` (lines 507-514) does NOT fire on
    ``gas.composition['O2']``. Operator must explicitly switch
    atmosphere to CONTROLLED_O2 to make the setpoint stick (mirror at
    session.py / runner.py wall-sweep / campaigns.py). A bare
    ``pO2_mbar=1.5`` set under PN2_SWEEP / HARD_VACUUM /
    CO2_BACKPRESSURE leaves the O₂ partial near vacuum."""
    from simulator.state import (
        CondensationTrain,
        EvaporationFlux,
        MeltState,
    )
    from simulator.overhead import OverheadGasModel

    melt = MeltState()
    melt.atmosphere = atmosphere
    melt.pO2_mbar = 1.5  # stale/intentionally ignored under non-O2 modes
    melt.temperature_C = 1500.0
    train = CondensationTrain.create_default()
    flux = EvaporationFlux()

    model = OverheadGasModel(
        {"enabled": headspace_enabled, "volume_m3": 1.0}
    )
    gas = model.update(flux, melt, train)

    # The Phase A P1 commanded-pO2 floor block (overhead.py:507-514)
    # MUST NOT have fired for these atmospheres. The O2 partial stays
    # well below the stale 1.5 mbar setpoint (CO2_BACKPRESSURE may
    # write its own ambient CO2 floor into pressure_mbar, but the O2
    # entry specifically does not get the synthetic setpoint).
    assert gas.composition.get("O2", 0.0) < 1.5, (
        f"O2 floor leaked into non-O2-controlled atmosphere {atmosphere}: "
        f"got {gas.composition.get('O2', 0.0)} expected < 1.5"
    )


@pytest.mark.parametrize("headspace_enabled", [False, True])
def test_argon_flow_writes_inert_carrier_boundary(headspace_enabled):
    from simulator.state import CondensationTrain, EvaporationFlux, MeltState
    from simulator.overhead import OverheadGasModel

    melt = MeltState(
        atmosphere=Atmosphere.ARGON_FLOW,
        pO2_mbar=1.5,
        p_total_mbar=10.0,
        temperature_C=1500.0,
    )
    gas = OverheadGasModel(
        {"enabled": headspace_enabled, "volume_m3": 1.0}
    ).update(
        EvaporationFlux(),
        melt,
        CondensationTrain.create_default(),
    )

    assert gas.pressure_mbar >= 10.0
    assert gas.composition["Ar"] == pytest.approx(8.5)
    assert gas.composition.get("O2", 0.0) < 1.5


def test_argon_flow_uses_inert_sweep_transport_po2():
    sim = _sio_o2_train_sim()
    sim.melt.atmosphere = Atmosphere.ARGON_FLOW
    sim.melt.pO2_mbar = 1.5

    assert sim._headspace_transport_pO2_bar_from_ledger(
        0.0,
        head_o2_mol=0.0,
    ) == pytest.approx(0.0015)


@pytest.mark.parametrize("melt_bar", [1e-10, 1e-20, 1e-24])
@pytest.mark.parametrize("metal", ["Na", "K"])
def test_nested_alkali_exchange(monkeypatch, melt_bar, metal):
    from simulator.vapour_rail.catalog import (
        _polynomial_from_thermo_record, _resolve_thermo_record,
    )

    def gibbs(species):
        record = _resolve_thermo_record({"extract_ref": {
            "source_id": "nasa-cea-thermo",
            "observation_id": f"cea_{species}_gibbs",
        }}, field=species)
        return _polynomial_from_thermo_record(
            name=species, family="nasa_cea_9", record=record,
        ).evaluate(1423.15).g_over_RT

    dimer = metal + "2"
    kp = math.exp(2 * gibbs(metal) - gibbs(dimer))
    sim, _ = _alkali_duct_solve(monkeypatch, melt_bar, metal)
    terms = sim._surface_backpressure_diagnostic["closed_form_terms"]
    monomer_bar = terms[metal]["P_eq_Pa"] / PA_PER_BAR
    assert terms[dimer]["P_eq_Pa"] / PA_PER_BAR / monomer_bar**2 == pytest.approx(
        kp, rel=1e-6
    )


def test_h29_sodium_reaches_colder_trap(monkeypatch):
    sim, flux = _alkali_duct_solve(monkeypatch, 1.34e-29, "Na")
    term = sim._surface_backpressure_diagnostic["closed_form_terms"]["Na"]
    assert term["p_sink_Pa"] < term["P_eq_Pa"] < 0.26924
    assert flux.species_kg_hr["Na"] > 0.0


def test_nested_alkali_uses_prior_langmuir_root(monkeypatch):
    sim, _ = _alkali_duct_solve(monkeypatch, 1e-20, "Na", closed_bar=1e-6)
    for record in sim._surface_equilibrium_species_records:
        assert record["p_o2_ref_Pa"] == pytest.approx(1e-6 * PA_PER_BAR)


def _alkali_duct_solve(monkeypatch, melt_bar, metal, closed_bar=None):
    sim = _prepare_c3_duct_hour(_c4_crown_simulator())
    sim.melt.temperature_C = 1150.0
    sim.melt.pO2_mbar = sim.melt.p_total_mbar = 1.0
    pressures = {}
    provenance = {}
    for species, activity in ((metal, math.sqrt(6.26e-9)), (metal + "2", 6.26e-9)):
        evaluator = sim.vapour_rail_catalog.evaluator_for(species)
        pressures[species] = evaluator.evaluate(
            1423.15, source_activity=activity, pO2_bar=melt_bar,
        ).pressure_pa
        provenance[species] = {
            "pO2_exponent": evaluator.pO2_exponent,
            "pO2_bar": melt_bar if species == metal else 1e-3,
        }

    publication = pressures.copy()
    if closed_bar:
        for species in pressures:
            pressures[species] *= (closed_bar / melt_bar) ** provenance[species]["pO2_exponent"]
        sim._last_langmuir_surface_oxygen = {"surface_pO2_bar": closed_bar}

    def seed(self, equilibrium, **kwargs):
        self._langmuir_flux_closure_context = {
            "resolved_batch_flux_state": (),
            "publication_Pa": publication,
            "root_closed": bool(closed_bar),
            "source_reaction_fO2_bar": melt_bar,
            "transport_pO2_bar": 1e-3,
            "provenance_by_species": provenance,
            "film_pressure_Pa": 100.0,
        }
        self._last_evaporation_flux_diagnostic = {
            "evaporation_series_resistance": {
                species: dict(P_eq_Pa=p, r_interface=1e5, r_melt=0.0, r_gas=0.0)
                for species, p in pressures.items()
            },
        }
        return EvaporationFlux(species_kg_hr=dict(pressures))

    monkeypatch.setattr(evaporation_module.EvaporationMixin, "_calculate_evaporation", seed)
    monkeypatch.setattr(
        sim, "_apply_analytic_evaporation_depletion",
        lambda evap_flux, dt_hr=1.0: evap_flux,
    )
    flux = sim._calculate_surface_closed_evaporation(
        types.SimpleNamespace(vapor_pressures_Pa=pressures)
    )
    return sim, flux


@pytest.mark.parametrize("enforced,rating,cause", [
    (True, None, "rating_limits_unset"),
    (False, None, "pipe"),
    (True, 0.1, "controlled_o2_equipment"),
])
def test_surface_transport_cold_train_rating(monkeypatch, enforced, rating, cause):
    from dataclasses import replace
    from simulator import thermal_train

    sim = _prepare_c3_duct_hour(_c4_crown_simulator())
    params = thermal_train.thermal_train_parameters_from_mapping()
    cold = replace(
        params.cold_train, runtime_enforcement=enforced,
        rating={"compressor_mass_flow_limit_kg_hr": rating},
    )
    monkeypatch.setattr(
        thermal_train, "thermal_train_parameters_from_mapping",
        lambda payload=None: replace(params, cold_train=cold),
    )
    capacity, _ = sim._cold_train_capacity_policy()
    sim._configure_overhead_headspace(headspace_config={
        "enabled": True, "volume_m3": 0.01, "temperature_offset_K": 0.0,
        "conductance_kg_s": 0.001,
    })
    sim.melt.temperature_C = 1800 - 273.15
    sim.melt.p_total_mbar = 20.0
    sim._surface_backpressure_partials_Pa = {"O2": 2000.0}
    sim._surface_backpressure_diagnostic = {"balance_flux_kg_hr": {"O2": 0.32}}
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas", {"O2": 10.0}, source="test", material_origin="feedstock",
    )
    transport = sim._surface_transport(capacity)
    assert transport.pipe_capacity_kg_hr > transport.demand_flux_kg_hr > 0.1
    assert transport.equipment_capacity_kg_hr == rating
    assert transport.binding_cause == cause
    # Independently integrate filling to the rating. With β=V/RT
    # [mol/Pa], dt=β dP/(feed-Q(P)). After 3.636 ms at 0.1 kg/h
    # the excess accumulates linearly. Unrated, the 26.19 Pa steady
    # stock is reached to machine precision in the 3600 s interval.
    from scipy.integrate import quad
    from scipy.optimize import brentq
    from simulator.condensation import _knudsen_number

    model = sim.overhead_model
    mass = MOLAR_MASS["O2"] / 1000
    beta = .01 / (GAS_CONSTANT * 1800)
    feed = 10 / 3600

    def outlet(p):
        if not p:
            return 0.
        kn = _knudsen_number(p, 1800, model.pipe_diameter_m)
        return p * _expected_duct_conductance(model, 1800, mass, p, 0., kn)

    limit = (rating or 0.) / mass / 3600 if enforced else feed
    pressure = brentq(lambda p: outlet(p) - limit, 0., 2000.)
    fill = quad(lambda p: beta / (feed - outlet(p)), 0., pressure)[0] if enforced else 0.
    retained = beta * pressure + (feed - limit) * (3600 - fill)
    expected = (10 - retained) * mass
    assert sim._surface_backpressure_diagnostic["retained_partials_Pa"]["O2"] == pytest.approx(
        retained / beta
    )
    if enforced:
        assert transport.swallowed_flux_kg_hr <= (rating or 0.0)
    assert transport.swallowed_flux_kg_hr == pytest.approx(expected)
    assert transport.outflow_mol["O2"] * MOLAR_MASS["O2"] / 1000 == pytest.approx(expected)
    flags = sim._make_snapshot().surface_backpressure_flags
    assert ("rating_limits_unset" in flags) == (enforced and rating is None)


@pytest.mark.parametrize("o2_mol,closed", [(160.0, False), (160.0, True), (0.1, False)])
def test_h29_surface_outflow_keeps_only_solved_stock(o2_mol, closed):
    sim = _prepare_c3_duct_hour(_c4_crown_simulator())
    sim.melt.temperature_C = 1150.0
    sim.melt.p_total_mbar = 1.039186
    sim.melt.pO2_mbar = 0.7663
    sim._configure_overhead_headspace(headspace_config={
        "enabled": True, "volume_m3": 0.08538, "temperature_offset_K": -512.617,
        "conductance_kg_s": 0.0 if closed else None,
    })
    sim.overhead_model.pipe_diameter_m = 0.12
    sim.overhead_model.pipe_length_m = 1.0
    source = {"O2": o2_mol, "Na2": 2 * o2_mol}
    flux = EvaporationFlux(
        species_kg_hr=sim._overhead_holdup_species_kg({"Na2": source["Na2"]})
    )
    flux.update_totals()
    capacity, _ = sim._cold_train_capacity_policy()
    for hour in range(1, 4):
        sim._surface_backpressure_vector_for_flux(flux)
        sim.atom_ledger.load_external_mol(
            "process.overhead_gas", source, source="h29", material_origin="feedstock",
        )
        transport = sim._surface_transport(capacity)
        sim._dispatch_overhead_bleed(effective_transport_capacity=transport)
        stock = sim._overhead_holdup_mol()
        partials = sim._surface_backpressure_diagnostic["retained_partials_Pa"]
        for species, terminal in (
            ("O2", "terminal.oxygen_melt_offgas_stored"), ("Na2", "terminal.offgas"),
        ):
            product = sim.atom_ledger.mol_by_account(terminal).get(species, 0.0)
            assert stock[species] + product == pytest.approx(hour * source[species])
            if closed:
                assert product == 0.0
            else:
                assert stock[species] == pytest.approx(
                    partials[species] * 0.08538 / (GAS_CONSTANT * (1423.15 - 512.617))
                )
        if not closed:
            if o2_mol == 160.0:
                notice = sim._surface_backpressure_diagnostic["overpressure"]
                # For a choked outlet Q/P=A sqrt(γ/(RTM)) f(γ) in
                # mol/(s Pa). M=(4Na+O2)/3. 480 mol/h requires 390.667 Pa,
                # proportional to load until pipe friction takes over.
                mass = (4 * MOLAR_MASS["Na"] + MOLAR_MASS["O2"]) / 3000
                sonic = math.pi * .06**2 * math.sqrt(1.3 / (GAS_CONSTANT * 1423.15 * mass))
                required = (480 / 3600) / (sonic * (2/2.3)**(2.3/.6))
                assert notice["commanded_Pa"] < required
                assert notice["solved_Pa"] == pytest.approx(required)
            else:
                assert "overpressure" not in sim._surface_backpressure_diagnostic
                retained = sum(sim._overhead_holdup_species_kg(stock).values())
                assert transport.swallowed_flux_kg_hr + retained == pytest.approx(
                    transport.demand_flux_kg_hr
                )
