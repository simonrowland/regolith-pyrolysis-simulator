import pytest

from simulator.accounting.exceptions import OverdraftError
from simulator.accounting.formulas import resolve_species_formula
from simulator.condensation import CondensationRouteResult
from simulator.chemistry.kernel.errors import ProposalRejected
from tests.chemistry.conftest import _build_sim
from tests.chemistry.test_b1342_review_probe import (
    OVERHEAD,
    PROVIDER,
    formula_registry,
    green_provider,
    request_for,
    sodium_dimer_booking,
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
    return sim, demands, vapor_mol, route


def _commit_competing_carriers(sim, demands, vapor_mol, route, *, per_carrier=False):
    for species, (oxide, _oxygen_debit) in demands.items():
        if per_carrier:
            # Mutation: restore first-come-first-served reservations. Each
            # carrier sees only the balance left by prior commits.
            object.__setattr__(route, "overhead_o2_reservation", None)
            available = sim.atom_ledger.mol_by_account(OVERHEAD).get("O2", 0.0)
            route.reserve_overhead_oxygen(
                available, species_order=(species,),
            )
        mass = resolve_species_formula(
            species, sim.species_formula_registry,
        ).molar_mass_kg_per_mol()
        sim._dispatch_condensation_route(
            species, vapor_mol[species] * mass, {}, route,
        )

    return {
        transition.name: transition
        for transition in sim.atom_ledger.transitions
        if transition.name in {"condense_Na", "condense_K"}
    }


def test_competing_carriers_use_one_precomputed_extent(
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim, demands, vapor_mol, route = _competing_carrier_case(
        vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    transitions = _commit_competing_carriers(sim, demands, vapor_mol, route)

    assert next(
        lot for lot in transitions["condense_Na"].debits
        if lot.account == OVERHEAD
    ).species_moles_for()["O2"] == 0.05
    assert next(
        lot for lot in transitions["condense_K"].debits
        if lot.account == OVERHEAD
    ).species_moles_for()["O2"] == 0.15
    assert next(
        lot for lot in transitions["condense_Na"].credits
        if lot.account == "process.condensation_train"
    ).species_moles_for()["Na2O"] == 0.1
    assert next(
        lot for lot in transitions["condense_K"].credits
        if lot.account == "process.condensation_train"
    ).species_moles_for()["K2O"] == 0.3
    assert sim.atom_ledger.mol_by_account(OVERHEAD).get("O2", 0.0) >= 0.0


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
