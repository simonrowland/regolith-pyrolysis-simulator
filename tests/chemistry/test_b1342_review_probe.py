"""Focused b-1342 regressions, retaining the review's production probe inputs."""

import math
import subprocess

import pytest

from engines.builtin import condensation_route as route_module
from simulator.accounting.formulas import resolve_species_formula
from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
from simulator.chemistry.kernel.dto import ProviderAccountView
from simulator.condensation import WALL_DEPOSIT_ACCOUNT
from tests.chemistry.test_wall_reaction_ledger import _book, formula_registry

OVERHEAD = "process.overhead_gas"
WALL = WALL_DEPOSIT_ACCOUNT
PROVIDER = route_module.BuiltinCondensationRouteProvider
GREEN_COMMIT = "0ef47e3c09508b4b7a04e2fa09ac8098f77fafca"


@pytest.fixture
def green_provider():
    source = subprocess.check_output(
        ["git", "show", f"{GREEN_COMMIT}:engines/builtin/condensation_route.py"],
        text=True,
    )
    namespace = dict(vars(route_module))
    exec(compile(source, f"{GREEN_COMMIT}:condensation_route.py", "exec"), namespace)
    return namespace["BuiltinCondensationRouteProvider"]()


def request_for(registry, species, mol, oxygen, **controls):
    mass = resolve_species_formula(species, registry).molar_mass_kg_per_mol()
    return IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={OVERHEAD: {species: mol, "O2": oxygen}},
            species_formula_registry=registry,
        ),
        temperature_C=1226.85,
        pressure_bar=1e-6,
        control_inputs={"species": species, "condensed_kg": mol * mass, **controls},
    )


def sodium_dimer_booking(registry):
    booking, kept, _, mass = _book(
        registry, "Na2", pO2_Pa=50.0, p_local_pa=1e6,
        captured_mol=2 * 4.4475e-9, oxygen_mol=1.0,
    )
    assert booking["baffle_oxygen_debit_mol"] == pytest.approx(
        4.4475e-9, rel=1e-9, abs=0.0,
    ), booking
    return booking, kept / mass


def test_full_supply_proposals_match_green_bytes(formula_registry, green_provider):
    booking, vapor = sodium_dimer_booking(formula_registry)
    requests = [
        request_for(formula_registry, "Na2", vapor, available,
                    wall_reaction_booking=booking)
        for available in [booking["baffle_oxygen_debit_mol"], 1.0]
    ]
    requests.extend([
        request_for(formula_registry, "Na", 1, 1),
        request_for(formula_registry, "Fe", 1, 1, wall_deposit_fraction=0.5),
        request_for(
            formula_registry, "SiO", 1, 1,
            sp_data={"condensation_products_mol_per_mol_vapor": {
                "Si": 0.5, "SiO2": 0.5,
            }},
        ),
    ])
    for request in requests:
        green = green_provider.dispatch(request)
        current = PROVIDER().dispatch(request)
        assert green.transition is not None
        assert current.transition is not None
        assert repr(current.transition) == repr(green.transition)


def test_live_reservation_submits_the_checked_o2_vector(formula_registry):
    reactive, baffle, wall = (
        0.2036423153975827, 0.10648499259188045, 0.10172651001547318,
    )
    available = 0.30065328714360356
    total_vapor = 4.0 * math.fsum((reactive, baffle, wall))
    legs = [
        {
            "surface": surface,
            "stage_key": "stage_3",
            "account": account,
            "vapour_mol": 4.0 * demand,
            "products_mol": {"Na2O": 2.0 * demand},
            "oxygen_debit_mol": demand,
        }
        for surface, account, demand in (
            ("baffle", None, baffle), ("wall", WALL, wall),
        )
    ]
    booking = {
        "reaction_legs": legs,
        "baffle_oxygen_debit_mol": baffle,
        "wall_oxygen_debit_mol": wall,
        "baffle_products_mol": {"Na2O": 2.0 * baffle},
        "wall_products_mol_by_account": {WALL: {"Na2O": 2.0 * wall}},
    }
    request = request_for(
        formula_registry, "Na", total_vapor, available,
        stage3_reactive_alkali={
            "uptake_mol": 4.0 * reactive,
            "oxide_species": "Na2O",
            "oxide_product_mol": 2.0 * reactive,
            "oxygen_debit_mol": reactive,
        },
        wall_deposit_fraction=wall / math.fsum((reactive, baffle, wall)),
        wall_deposit_account_fractions={WALL: 1.0},
        wall_reaction_booking=booking,
    )
    result = PROVIDER().dispatch(request)
    assert result.status == "ok", result.diagnostic
    submitted = result.transition.debits[OVERHEAD]["O2"]
    assert submitted <= available
    assert all(value == 0.0 for value in result.transition.atom_balance_proof.values())


def test_scaled_wall_rollback_keeps_surviving_wall_o2_with_oxide(formula_registry):
    other_wall = "process.wall_deposit_segment_probe"
    small, large, free = 2e-11, 1e-6, 1e-8
    demand = (small + large) / 2.0
    legs = [
        {
            "surface": "wall",
            "account": account,
            "vapour_mol": extent,
            "products_mol": products,
            "oxygen_debit_mol": consumed,
        }
        for account, extent, products, consumed in (
            (WALL, small, {"Na2O": small}, small / 2.0),
            (WALL, free, {"Na2": free}, 0.0),
            (other_wall, large, {"Na2O": large}, large / 2.0),
        )
    ]
    vapor = small + free + large
    result = PROVIDER(wall_deposit_accounts=[other_wall]).dispatch(request_for(
        formula_registry, "Na2", vapor, demand / 2.0,
        wall_deposit_fraction=1.0,
        wall_deposit_account_fractions={
            WALL: (small + free) / vapor, other_wall: large / vapor,
        },
        wall_reaction_booking={
            "reaction_legs": legs,
            "wall_oxygen_debit_mol": demand,
            "wall_products_mol_by_account": {
                WALL: {"Na2O": small, "Na2": free},
                other_wall: {"Na2O": large},
            },
        },
    ))
    assert result.status == "ok", result.diagnostic
    proposal = result.transition
    assert proposal.credits[other_wall]["Na2O"] == large / 2.0
    assert proposal.debits[OVERHEAD]["O2"] == large / 4.0
    assert all(value == 0.0 for value in proposal.atom_balance_proof.values())


def test_zero_o2_keeps_oxygen_independent_capture_and_flags(formula_registry):
    legs = [
        {
            "surface": "baffle", "stage_key": "stage_3", "account": None,
            "vapour_mol": 1.0, "products_mol": {"Na2O": 1.0},
            "oxygen_debit_mol": 0.5,
        },
        {
            "surface": "baffle", "stage_key": "stage_3", "account": None,
            "vapour_mol": 0.5, "products_mol": {"Na2": 0.5},
            "oxygen_debit_mol": 0.0,
        },
    ]
    result = PROVIDER().dispatch(request_for(
        formula_registry, "Na2", 1.5, 0.0,
        wall_reaction_booking={
            "reaction_legs": legs,
            "baffle_oxygen_debit_mol": 0.5,
            "baffle_products_mol": {"Na2O": 1.0, "Na2": 0.5},
        },
    ))
    assert result.status == "ok", result.diagnostic
    assert result.transition is not None
    assert result.transition.debits[OVERHEAD] == {"Na2": 0.5}
    assert result.transition.credits["process.condensation_train"] == {"Na2": 0.5}
    flag = result.diagnostic["flags"][0]
    assert flag["code"] == "overhead_o2_supply_limited"
    assert flag["demanded_mol"] == 0.5
    assert flag["available_mol"] == 0.0
    assert flag["f"] == 0.0
