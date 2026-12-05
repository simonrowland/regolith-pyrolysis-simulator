import math

import pytest

from simulator.accounting.exceptions import OverdraftError
from simulator.accounting.formulas import resolve_species_formula
from simulator.condensation import (
    WALL_DEPOSIT_ACCOUNT,
    CondensationRouteResult,
)
from simulator.chemistry.kernel.errors import ProposalRejected
from simulator.state import CampaignPhase, EvaporationFlux
from tests.chemistry.conftest import _build_sim
from tests.chemistry.test_b1342_review_probe import (
    OVERHEAD,
    PROVIDER,
    formula_registry,
    green_provider,
    request_for,
    sodium_dimer_booking,
)
from tests.chemistry.test_wall_reaction_ledger import (
    _book,
    _transition_o2_mol as _o2_transition_moles,
)


def test_measured_dimer_booking_commits_and_revert_overdraws(
    monkeypatch, green_provider, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    available = 3.4146e-9

    def run():
        sim = _build_sim("lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data)
        registry = sim.species_formula_registry
        booking, vapor = sodium_dimer_booking(registry)
        na2_mass = resolve_species_formula("Na2", registry).molar_mass_kg_per_mol()
        sim.atom_ledger.load_external_mol(
            OVERHEAD, {"Na2": vapor, "O2": available},
            source="b-1342 independent probe", material_origin="reagent",
        )
        route = CondensationRouteResult(wall_reaction_booking_by_species={"Na2": booking})
        sim._dispatch_condensation_route("Na2", vapor * na2_mass, {}, route)
        return sim, vapor, booking

    sim, vapor, booking = run()
    transition = sim.atom_ledger.transitions[-1]
    assert transition.name == "condense_Na2"
    overhead_lot = next(
        lot for lot in transition.debits if lot.account == OVERHEAD
    )
    supply_flag = overhead_lot.meta["flags"][0]
    booked_plan = overhead_lot.meta["wall_reaction_booking"]
    assert supply_flag["code"] == "overhead_o2_supply_limited"
    assert supply_flag["demanded_mol"] == booking["baffle_oxygen_debit_mol"]
    assert overhead_lot.species_moles_for()["O2"] == (
        booked_plan["baffle_oxygen_debit_mol"]
    )
    remaining = sim.atom_ledger.mol_by_account(OVERHEAD)
    assert remaining["Na2"] == pytest.approx(vapor - 2 * available, rel=1e-9, abs=0)
    assert 0 <= remaining.get("O2", 0) <= 1e-23

    with monkeypatch.context() as patch:
        patch.setattr(PROVIDER, "dispatch", lambda self, request: green_provider.dispatch(request))
        with pytest.raises(ProposalRejected, match=r"O2|overdrawn for O:") as rejected:
            run()
        assert isinstance(rejected.value.__cause__, OverdraftError)


def test_ample_supply_production_order_booking_commits(formula_registry, green_provider):
    demands = [0.1, 0.2, 0.3]
    aggregate = 0.0
    for demand in demands:
        aggregate += demand
    legs = [
        {"surface": "baffle", "stage_key": "stage_3", "vapour_mol": 2 * demand,
         "products_mol": {"Na2O": 2 * demand}, "oxygen_debit_mol": demand}
        for demand in demands
    ]
    request = request_for(
        formula_registry, "Na2", 2 * aggregate, 1.0,
        wall_reaction_booking={
            "reaction_legs": legs, "baffle_oxygen_debit_mol": aggregate,
            "baffle_products_mol": {"Na2O": 2 * aggregate},
        },
    )
    assert green_provider.dispatch(request).transition.debits[OVERHEAD]["O2"] == aggregate
    current = PROVIDER().dispatch(request)
    assert current.status == "ok", current.diagnostic
    assert current.transition.debits[OVERHEAD]["O2"] == aggregate


def test_unrelated_overhead_species_overdraw_still_refuses(
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    sim.atom_ledger.load_external_mol(
        OVERHEAD,
        {"Na": 1.0, "O2": 1.0},
        source="unrelated ledger overdraw regression",
        material_origin="reagent",
    )
    available_na = sim.atom_ledger.mol_by_account(OVERHEAD).get("Na", 0.0)
    na_molar_mass = resolve_species_formula(
        "Na", sim.species_formula_registry,
    ).molar_mass_kg_per_mol()

    with pytest.raises(ProposalRejected, match="Na") as rejected:
        sim._dispatch_condensation_route(
            "Na", (available_na + 1.0) * na_molar_mass, {},
            CondensationRouteResult(),
        )
    assert isinstance(rejected.value.__cause__, OverdraftError)


def _competing_carrier_case(
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    demands = {"Na": ("Na2O", 0.1), "K": ("K2O", 0.3)}
    bookings = {}
    vapor_mol = {}
    for species, (oxide, oxygen_debit) in demands.items():
        vapor = 4.0 * oxygen_debit
        vapor_mol[species] = vapor
        bookings[species] = {
            "reaction_legs": [{
                "reaction_id": f"{species.lower()}_baffle",
                "surface": "baffle",
                "stage_key": "stage_3",
                "account": None,
                "vapour_mol": vapor,
                "products_mol": {oxide: 2.0 * oxygen_debit},
                "oxygen_debit_mol": oxygen_debit,
                "oxygen_credit_mol": 0.0,
            }],
            "baffle_products_mol": {oxide: 2.0 * oxygen_debit},
            "baffle_products_mol_by_stage": {
                "stage_3": {oxide: 2.0 * oxygen_debit},
            },
            "baffle_oxygen_debit_mol": oxygen_debit,
            "baffle_oxygen_credit_mol": 0.0,
            "wall_products_mol_by_account": {},
            "wall_oxygen_debit_mol": 0.0,
            "wall_oxygen_credit_mol": 0.0,
        }
    sim.atom_ledger.load_external_mol(
        OVERHEAD,
        {"Na": vapor_mol["Na"], "K": vapor_mol["K"], "O2": 0.2},
        source="shared tick reservation regression",
        material_origin="reagent",
    )
    route = CondensationRouteResult(
        wall_route_species_order=("Na", "K"),
        wall_reaction_booking_by_species=bookings,
    )
    route.reserve_overhead_oxygen(0.2, species_order=("Na", "K"))
    return sim, demands, vapor_mol, route


def _commit_competing_carriers(sim, demands, vapor_mol, route, *, per_carrier=False):
    precommit_balances_by_account = None
    for species, (oxide, _oxygen_debit) in demands.items():
        if per_carrier:
            # Mutation: restore first-come-first-served reservations. Each
            # carrier sees only the balance left by prior commits.
            object.__setattr__(route, "overhead_o2_reservation", None)
            available = sim.atom_ledger.mol_by_account(OVERHEAD).get("O2", 0.0)
            route.reserve_overhead_oxygen(
                available, species_order=(species,),
            )
        if species == "K":
            precommit_balances_by_account = sim.atom_ledger.mol_by_account()
        mass = resolve_species_formula(
            species, sim.species_formula_registry,
        ).molar_mass_kg_per_mol()
        sim._dispatch_condensation_route(
            species, vapor_mol[species] * mass, {}, route,
        )

    transitions = {
        transition.name: transition
        for transition in sim.atom_ledger.transitions
        if transition.name in {"condense_Na", "condense_K"}
    }
    return transitions, precommit_balances_by_account


def test_competing_carriers_use_one_precomputed_extent(
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim, demands, vapor_mol, route = _competing_carrier_case(
        vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    transitions, precommit_balances = _commit_competing_carriers(
        sim, demands, vapor_mol, route,
    )
    assert precommit_balances is not None

    assert next(
        lot for lot in transitions["condense_Na"].debits
        if lot.account == OVERHEAD
    ).species_moles_for()["O2"] == 0.05
    k_transition = transitions["condense_K"]
    k_o2_debit = next(
        lot for lot in transitions["condense_K"].debits
        if lot.account == OVERHEAD
    ).species_moles_for()["O2"]
    assert k_o2_debit == precommit_balances[OVERHEAD]["O2"]
    assert sim.atom_ledger.mol_by_account(OVERHEAD).get("O2", 0.0) == 0.0
    assert next(
        lot for lot in transitions["condense_Na"].credits
        if lot.account == "process.condensation_train"
    ).species_moles_for()["Na2O"] == 0.1
    assert next(
        lot for lot in k_transition.credits
        if lot.account == "process.condensation_train"
    ).species_moles_for()["K2O"] == 2.0 * k_o2_debit
    touched_accounts = {
        lot.account for lot in (*k_transition.debits, *k_transition.credits)
    }
    remaining = sim.atom_ledger.mol_by_account()
    negative_balances = {
        account: {
            species: amount
            for species, amount in remaining.get(account, {}).items()
            if amount < 0.0
        }
        for account in touched_accounts
    }
    negative_balances = {
        account: amounts
        for account, amounts in negative_balances.items()
        if amounts
    }
    assert not negative_balances, (
        "limiting-reagent extent must keep all touched accounts non-negative: "
        f"{negative_balances}"
    )


@pytest.mark.usefixtures("production_configured_condensation_route")
def test_o2_limited_sio_condensation_commits_a_mass_balanced_transition(
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data,
        setpoints_data,
    )
    sim.melt.temperature_C = 1600.0
    model = sim.condensation_model
    model.train.collection_route["stage3_route"] = "through"
    model.retained_vapor_mol["O2"] = 0.01
    # _build_sim has already configured this model for its initial state;
    # this direct route adds SiO and needs transport partial pressures for it.
    model._knudsen_policy_configured = False
    flux = EvaporationFlux(species_kg_hr={"SiO": 1.0})
    flux.update_totals()
    route = model.route(flux, sim.melt)
    kept_kg = (
        route.condensed_for_species("SiO")
        + float(route.wall_deposit_by_species.get("SiO", 0.0) or 0.0)
    )
    booking = route.wall_reaction_booking_by_species["SiO"]
    demanded_o2_mol = math.fsum(
        float(leg.get("oxygen_debit_mol") or 0.0)
        for leg in booking["reaction_legs"]
    )
    assert kept_kg > 0.0
    assert demanded_o2_mol > 0.0
    assert any(
        float(leg.get("oxygen_debit_mol") or 0.0) == 0.0
        for leg in booking["reaction_legs"]
    )

    available_o2_mol = 0.5 * demanded_o2_mol
    sim.atom_ledger.load_external_mol(
        OVERHEAD,
        {
            "SiO": kept_kg / resolve_species_formula(
                "SiO", sim.species_formula_registry,
            ).molar_mass_kg_per_mol(),
            "O2": available_o2_mol,
        },
        source="O2-limited SiO condensation regression",
        material_origin="reagent",
    )
    sim.atom_ledger.mark_amalgamated_pool(OVERHEAD, ("O",))
    reservation = route.reserve_overhead_oxygen(
        available_o2_mol,
        species_order=("SiO",),
    )
    assert reservation["status"] == "ok"
    assert reservation["f"] < 1.0

    transition_start = len(sim.atom_ledger.transitions)
    sim._dispatch_condensation_route("SiO", kept_kg, {}, route)

    committed = sim.atom_ledger.transitions[transition_start:]
    transition = next(row for row in committed if row.name == "condense_SiO")
    transition.validate_conservation(sim.species_formula_registry)
    assert sim._transition_species_mol(
        transition,
        side="debits",
        account=OVERHEAD,
        species="O2",
    ) <= available_o2_mol


@pytest.mark.usefixtures("production_configured_condensation_route")
def test_condensation_only_o2_limit_keeps_sio_source_and_sibling_extent(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data,
        setpoints_data,
    )
    sim.melt.campaign = CampaignPhase.C2A
    sim.melt.campaign_hour = 3
    sim.melt.hour = 124
    sim.melt.temperature_C = 1600.0
    model = sim.condensation_model
    model.train.collection_route["stage3_route"] = "through"
    model.retained_vapor_mol["O2"] = 0.01
    rates = {"SiO": 1.0, "CrO2": 1.0}
    # Recompute the direct test route's carrier partial pressures from this
    # mixture instead of retaining _build_sim's earlier configuration.
    model._knudsen_policy_configured = False
    flux = EvaporationFlux(species_kg_hr=rates)
    flux.update_totals()
    route = model.route(flux, sim.melt)
    sio_booking = route.wall_reaction_booking_by_species["SiO"]
    raw_sio_legs = [dict(leg) for leg in sio_booking["reaction_legs"]]
    assert any(float(leg.get("oxygen_debit_mol") or 0.0) > 0.0
               for leg in raw_sio_legs)
    assert any(float(leg.get("oxygen_debit_mol") or 0.0) == 0.0
               for leg in raw_sio_legs)

    stoich_by_species = {
        species: sim._evaporation_stoich(
            species,
            sim.vapor_pressures["oxide_vapors"].get(species)
            or sim.vapor_pressures["metals"].get(species)
            or {},
        )
        for species in rates
    }
    evaporation_debits = {}
    evaporation_credits = {}
    sim._project_evaporation_overhead_source_mol_hr(
        rates,
        stoich_by_species,
        o2_debit_mol_hr_by_species=evaporation_debits,
        o2_credit_mol_hr_by_species=evaporation_credits,
    )
    opening_o2_mol = float(
        sim.atom_ledger.mol_by_account(OVERHEAD).get("O2", 0.0) or 0.0
    )
    probe = route.reserve_overhead_oxygen(
        opening_o2_mol,
        species_order=route.wall_route_species_order,
        evaporation_o2_debit_mol_by_species=evaporation_debits,
        evaporation_o2_credit_mol_by_species=evaporation_credits,
    )
    assert probe["status"] == "ok"
    assert probe["demanded_mol"] > opening_o2_mol
    target_o2_mol = max(opening_o2_mol, 0.5 * probe["demanded_mol"])
    if target_o2_mol > opening_o2_mol:
        sim.atom_ledger.load_external_mol(
            OVERHEAD,
            {"O2": target_o2_mol - opening_o2_mol},
            source="mixed SiO/CrO2 oxygen reservation regression",
            material_origin="reagent",
        )
    sim.atom_ledger.mark_amalgamated_pool(OVERHEAD, ("O",))
    object.__setattr__(route, "overhead_o2_reservation", None)
    monkeypatch.setattr(model, "route", lambda _flux, _melt: route)

    transition_start = len(sim.atom_ledger.transitions)
    sim._route_to_condensation(EvaporationFlux(species_kg_hr=rates))

    transitions = sim.atom_ledger.transitions[transition_start:]
    by_name = {transition.name: transition for transition in transitions}
    reservation = route.overhead_o2_reservation
    assert reservation["status"] == "ok"
    assert reservation["f"] < 1.0
    source_mol = sim._transition_species_mol(
        by_name["evaporate_SiO"],
        side="credits",
        account=OVERHEAD,
        species="SiO",
    )
    assert source_mol == pytest.approx(
        rates["SiO"] / resolve_species_formula(
            "SiO", sim.species_formula_registry,
        ).molar_mass_kg_per_mol(),
        rel=1e-12,
    )
    sio_transition = by_name["condense_SiO"]
    sio_transition.validate_conservation(sim.species_formula_registry)
    scaled_legs = route.wall_reaction_booking_by_species[
        "SiO"
    ]["reaction_legs"]
    for raw_leg, scaled_leg in zip(raw_sio_legs, scaled_legs):
        extent = reservation["f"] if (
            float(raw_leg.get("oxygen_debit_mol") or 0.0) > 0.0
        ) else 1.0
        for product, mol in raw_leg["products_mol"].items():
            assert scaled_leg["products_mol"][product] == pytest.approx(
                float(mol) * extent, rel=1e-10, abs=1e-24,
            )
    assert all(
        amount >= 0.0
        for amount in sim.atom_ledger.mol_by_account(OVERHEAD).values()
    )


def test_fe_redox_respeciation_never_spends_overhead_o2_slack(
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    sim.melt.temperature_C = 1600.0
    sim.melt.oxygen_reservoir.exchange_o2_mol = 0.0
    sim.atom_ledger.load_external_mol(
        OVERHEAD,
        {"O2": 6.0e-13},
        source="Fe redox live-balance regression",
        material_origin="reagent",
    )
    sim.atom_ledger.mark_amalgamated_pool(OVERHEAD, ("O",))
    available = float(sim.atom_ledger.mol_by_account(OVERHEAD)["O2"])

    diagnostic = sim._apply_fe_redox_respeciation(
        fO2_log_override=0.0,
        update_reservoir_state=False,
    )

    transition = sim.atom_ledger.transitions[-1]
    assert transition.name == "fe_redox_respeciation"
    committed = math.fsum(
        lot.species_moles_for().get("O2", 0.0)
        for lot in transition.debits
        if lot.account == OVERHEAD
    )
    assert diagnostic["required_o2_mol"] > available
    assert 0.0 < committed <= available
    assert sim.atom_ledger.mol_by_account(OVERHEAD).get("O2", 0.0) >= 0.0
    assert diagnostic["respeciation_status"] == "partial"
    flag = next(
        row for row in diagnostic["flags"]
        if row["code"] == "overhead_o2_supply_limited"
    )
    assert flag["available_mol"] == available
    assert flag["f"] == pytest.approx(
        committed / diagnostic["required_o2_mol"], rel=1e-14,
    )


_O2_LIMITED_WALL_LADDER = (
    "TiO", "AlO", "Al2O", "Al2", "Al2O2", "Ca2", "CrO",
    "SiO", "K2", "Mg2", "Na2", "Si2", "Si3",
)
_O2_LIMITED_EVAPORATION = ("AlO2", "CrO2", "CrO3")


def _run_o2_limited_evaporation_path(
    species, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    sim.melt.campaign = CampaignPhase.C2A
    sim.melt.campaign_hour = 3
    sim.melt.hour = 124
    sim.melt.temperature_C = 1600.0
    stoich = sim._evaporation_stoich(
        species, sim.vapor_pressures["oxide_vapors"][species],
    )
    oxygen_per_kg = abs(float(stoich["O2_per_product_kg"]))
    assert oxygen_per_kg > 0.0
    oxygen_molar_mass = resolve_species_formula(
        "O2", sim.species_formula_registry,
    ).molar_mass_kg_per_mol()
    opening = float(
        sim.atom_ledger.mol_by_account(OVERHEAD).get("O2", 0.0) or 0.0
    )
    rate_kg_hr = max(
        1.0e-6,
        4.0 * opening * oxygen_molar_mass / oxygen_per_kg,
    )
    projected: dict[str, float] = {}
    sim._project_evaporation_overhead_source_mol_hr(
        {species: rate_kg_hr},
        {species: stoich},
        o2_debit_mol_hr_by_species=projected,
    )
    evaporation_demand = float(projected[species])
    molar_mass = resolve_species_formula(
        species, sim.species_formula_registry,
    ).molar_mass_kg_per_mol()
    capture_mol = 0.5 * rate_kg_hr / molar_mass
    booking, kept_kg, _oxygen_left, _molar_mass = _book(
        sim.species_formula_registry,
        species,
        pO2_Pa=50.0,
        p_local_pa=1.0e6,
        captured_mol=capture_mol,
        oxygen_mol=10.0 * capture_mol,
        surface="wall",
    )
    assert booking is not None
    wall_demand = math.fsum(
        float(leg.get("oxygen_debit_mol") or 0.0)
        for leg in booking["reaction_legs"]
    )
    total_demand = evaporation_demand + wall_demand
    available_target = 0.5 * (opening + total_demand)
    assert total_demand > opening
    sim.atom_ledger.load_external_mol(
        OVERHEAD,
        {"O2": available_target - opening},
        source="O2-limited evaporation writer regression",
        material_origin="reagent",
    )
    sim.atom_ledger.mark_amalgamated_pool(OVERHEAD, ("O",))
    available = float(sim.atom_ledger.mol_by_account(OVERHEAD)["O2"])
    route = CondensationRouteResult(
        wall_route_species_order=(species,),
        remaining_by_species={species: max(0.0, rate_kg_hr - kept_kg)},
        wall_deposit_fraction_by_species={species: 1.0},
        wall_deposit_account_fractions_by_species={
            species: {WALL_DEPOSIT_ACCOUNT: 1.0},
        },
        wall_reaction_booking_by_species={species: booking},
    )
    sim.condensation_model.route = lambda _flux, _melt: route
    raw_booking = {
        **booking,
        "reaction_legs": [dict(leg) for leg in booking["reaction_legs"]],
    }
    transition_start = len(sim.atom_ledger.transitions)

    sim._route_to_condensation(EvaporationFlux(
        species_kg_hr={species: rate_kg_hr},
    ))

    transitions = sim.atom_ledger.transitions[transition_start:]
    by_name = {transition.name: transition for transition in transitions}
    reservation = route.overhead_o2_reservation
    assert reservation["status"] == "ok"
    assert reservation["demanded_mol"] > reservation["available_mol"]
    assert reservation["f"] < 1.0
    assert f"evaporate_{species}" in by_name
    assert f"condense_{species}" in by_name
    committed_debit = math.fsum(
        _o2_transition_moles(transition, "debits")
        for transition in transitions
    )
    assert committed_debit <= available
    assert sim.atom_ledger.mol_by_account(OVERHEAD).get("O2", 0.0) >= 0.0

    scaled_booking = route.wall_reaction_booking_by_species[species]
    factor = reservation["f"]
    for raw_leg, scaled_leg in zip(
        raw_booking["reaction_legs"], scaled_booking["reaction_legs"],
    ):
        for field in (
            "vapour_mol", "oxygen_debit_mol", "oxygen_credit_mol",
        ):
            assert scaled_leg[field] == pytest.approx(
                raw_leg[field] * factor, rel=1e-10, abs=1e-24,
            )
        for product, amount in raw_leg["products_mol"].items():
            assert scaled_leg["products_mol"][product] == pytest.approx(
                amount * factor, rel=1e-10, abs=1e-24,
            )
    return sim, route, raw_booking, by_name


@pytest.mark.parametrize(
    "species", (*_O2_LIMITED_WALL_LADDER, *_O2_LIMITED_EVAPORATION),
)
def test_o2_limited_production_writers_cover_wall_and_evaporation_paths(
    species, vapor_pressure_data, feedstocks_data, setpoints_data,
    formula_registry,
):
    if species in _O2_LIMITED_EVAPORATION:
        sim, route, _raw_booking, transitions = (
            _run_o2_limited_evaporation_path(
                species, vapor_pressure_data, feedstocks_data, setpoints_data,
            )
        )
        available = route.overhead_o2_reservation["available_mol"]
        all_transitions = tuple(transitions.values())
    else:
        sim = _build_sim(
            "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data,
            setpoints_data,
        )
        opening = float(
            sim.atom_ledger.mol_by_account(OVERHEAD).get("O2", 0.0) or 0.0
        )
        seed_booking, _kept, _left, _mass = _book(
            formula_registry,
            species,
            pO2_Pa=50.0,
            p_local_pa=1.0e6,
            captured_mol=1.0,
            oxygen_mol=10.0,
            surface="wall",
        )
        assert seed_booking is not None
        seed_demand = math.fsum(
            float(leg.get("oxygen_debit_mol") or 0.0)
            for leg in seed_booking["reaction_legs"]
        )
        assert seed_demand > 0.0
        captured_mol = max(1.0, 2.0 * opening / seed_demand)
        booking, kept_kg, _left, molar_mass = _book(
            formula_registry,
            species,
            pO2_Pa=50.0,
            p_local_pa=1.0e6,
            captured_mol=captured_mol,
            oxygen_mol=10.0 * captured_mol,
            surface="wall",
        )
        assert booking is not None
        demand = math.fsum(
            float(leg.get("oxygen_debit_mol") or 0.0)
            for leg in booking["reaction_legs"]
        )
        available = 0.5 * (opening + demand)
        vapor_mol = math.fsum(
            float(leg.get("vapour_mol") or 0.0)
            for leg in booking["reaction_legs"]
        )
        sim.atom_ledger.load_external_mol(
            OVERHEAD,
            {species: max(captured_mol, vapor_mol), "O2": available - opening},
            source="O2-limited wall writer regression",
            material_origin="reagent",
        )
        sim.atom_ledger.mark_amalgamated_pool(OVERHEAD, ("O",))
        route = CondensationRouteResult(
            wall_route_species_order=(species,),
            wall_deposit_fraction_by_species={species: 1.0},
            wall_deposit_account_fractions_by_species={
                species: {WALL_DEPOSIT_ACCOUNT: 1.0},
            },
            wall_reaction_booking_by_species={species: booking},
        )
        transition_start = len(sim.atom_ledger.transitions)
        sim._dispatch_condensation_route(species, kept_kg, {}, route)
        all_transitions = tuple(sim.atom_ledger.transitions[transition_start:])
        assert route.overhead_o2_reservation["f"] < 1.0
        assert route.overhead_o2_reservation["demanded_mol"] > available
        scaled = route.wall_reaction_booking_by_species[species]
        for raw_leg, scaled_leg in zip(
            booking["reaction_legs"], scaled["reaction_legs"],
        ):
            extent = route.overhead_o2_reservation["f"] if (
                float(raw_leg.get("oxygen_debit_mol") or 0.0) > 0.0
            ) else 1.0
            assert scaled_leg["vapour_mol"] == pytest.approx(
                float(raw_leg["vapour_mol"]) * extent,
                rel=1e-10,
                abs=1e-24,
            )
            assert scaled_leg["oxygen_debit_mol"] == pytest.approx(
                float(raw_leg.get("oxygen_debit_mol") or 0.0) * extent,
                rel=1e-10,
                abs=1e-24,
            )
            assert scaled_leg["oxygen_credit_mol"] == pytest.approx(
                float(raw_leg.get("oxygen_credit_mol") or 0.0) * extent,
                rel=1e-10,
                abs=1e-24,
            )
            for product, raw_mol in raw_leg["products_mol"].items():
                assert scaled_leg["products_mol"][product] == pytest.approx(
                    float(raw_mol) * extent,
                    rel=1e-10,
                    abs=1e-24,
                )
    committed_debit = math.fsum(
        _o2_transition_moles(transition, "debits")
        for transition in all_transitions
    )
    assert committed_debit <= available
    assert all(
        amount >= 0.0
        for amount in sim.atom_ledger.mol_by_account(OVERHEAD).values()
    )


@pytest.mark.parametrize("species", ("CrO2", "CrO3"))
def test_o2_limited_cr_wall_credit_uses_common_extent(
    species, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    _sim, route, raw_booking, transitions = _run_o2_limited_evaporation_path(
        species, vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    raw_credit = math.fsum((
        float(raw_booking.get("baffle_oxygen_credit_mol") or 0.0),
        float(raw_booking.get("wall_oxygen_credit_mol") or 0.0),
    ))
    assert raw_credit > 0.0
    committed_credit = _o2_transition_moles(
        transitions[f"condense_{species}"], "credits",
    )
    assert committed_credit == pytest.approx(
        raw_credit * route.overhead_o2_reservation["f"],
        rel=1e-10,
        abs=1e-24,
    )


def test_zero_supply_noop_keeps_the_typed_flag_on_route_result(
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    sim.atom_ledger.load_external_mol(
        OVERHEAD,
        {"Na": 2.0, "O2": 0.0},
        source="zero-supply reservation regression",
        material_origin="reagent",
    )
    na_molar_mass = resolve_species_formula(
        "Na", sim.species_formula_registry,
    ).molar_mass_kg_per_mol()
    route = CondensationRouteResult(
        stage3_reactive_alkali_by_species={
            "Na": {
                "uptake_mol": 2.0,
                "oxygen_debit_mol": 0.5,
                "oxide_product_mol": 1.0,
                "oxide_species": "Na2O",
            },
        },
    )

    credited = sim._dispatch_condensation_route(
        "Na", 2.0 * na_molar_mass, {}, route,
    )

    assert credited == 0.0
    flag = route.overhead_o2_supply_flags_by_species["Na"][0]
    assert flag["code"] == "overhead_o2_supply_limited"
    assert flag["demanded_mol"] == 0.5
    assert flag["available_mol"] == 0.0
    assert flag["f"] == 0.0
    assert sim.atom_ledger.mol_by_account(OVERHEAD)["Na"] == 2.0
    assert sim.atom_ledger.mol_by_account(OVERHEAD).get("O2", 0.0) == 0.0


def test_zero_supply_flag_and_scaled_plan_are_on_committed_lot(
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    sim.atom_ledger.load_external_mol(
        OVERHEAD,
        {"Na": 3.0, "O2": 0.0},
        source="zero-supply committed flag regression",
        material_origin="reagent",
    )
    na_molar_mass = resolve_species_formula(
        "Na", sim.species_formula_registry,
    ).molar_mass_kg_per_mol()
    route = CondensationRouteResult(
        stage3_reactive_alkali_by_species={
            "Na": {
                "uptake_mol": 2.0,
                "oxygen_debit_mol": 0.5,
                "oxide_product_mol": 1.0,
                "oxide_species": "Na2O",
            },
        },
    )

    sim._dispatch_condensation_route(
        "Na", 3.0 * na_molar_mass, {}, route,
    )

    transition = sim.atom_ledger.transitions[-1]
    assert transition.name == "condense_Na"
    overhead_lot = next(
        lot for lot in transition.debits if lot.account == OVERHEAD
    )
    flag = overhead_lot.meta["flags"][0]
    scaled_plan = overhead_lot.meta["stage3_reactive_alkali"]
    assert flag["code"] == "overhead_o2_supply_limited"
    assert flag["demanded_mol"] == 0.5
    assert flag["available_mol"] == 0.0
    assert flag["f"] == 0.0
    assert scaled_plan["uptake_mol"] == 0.0
    assert scaled_plan["oxygen_debit_mol"] == 0.0
    assert scaled_plan["oxide_product_mol"] == 0.0
    assert overhead_lot.species_moles_for()["Na"] == 1.0
    assert "O2" not in overhead_lot.species_moles_for()
