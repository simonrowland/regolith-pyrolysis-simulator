import pytest

from simulator.accounting.exceptions import OverdraftError
from simulator.accounting.formulas import resolve_species_formula
from simulator.condensation import CondensationRouteResult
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
        return sim, vapor

    sim, vapor = run()
    transition = sim.atom_ledger.transitions[-1]
    assert transition.name == "condense_Na2"
    remaining = sim.atom_ledger.mol_by_account(OVERHEAD)
    assert remaining["Na2"] == pytest.approx(vapor - 2 * available, rel=1e-9, abs=0)
    assert 0 <= remaining.get("O2", 0) <= 1e-23

    with monkeypatch.context() as patch:
        patch.setattr(PROVIDER, "dispatch", lambda self, request: green_provider.dispatch(request))
        with pytest.raises(OverdraftError, match=r"O2|overdrawn for O:"):
            run()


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
