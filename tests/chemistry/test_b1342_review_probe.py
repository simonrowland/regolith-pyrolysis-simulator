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
    # Real production saturation resolver and capture writer. Use a low
    # live ledger balance to exercise the mismatch under review.
    booking, kept, _, mass = _book(
        registry, "Na2", pO2_Pa=50.0, p_local_pa=1e6,
        captured_mol=2 * 4.4475e-9, oxygen_mol=1.0,
    )
    assert booking["baffle_oxygen_debit_mol"] == pytest.approx(
        4.4475e-9, rel=1e-9, abs=0.0,
    ), booking
    return booking, kept / mass


def test_full_supply_committed_debits_and_credits_match_green_bytes(
    formula_registry, green_provider,
):
    booking, vapor = sodium_dimer_booking(formula_registry)
    requests = [
        request_for(
            formula_registry, "Na2", vapor, 1.0,
            wall_reaction_booking=booking,
        ),
    ]
    requests.extend([
        request_for(formula_registry, "Na", 1, 1),
        request_for(
            formula_registry, "Fe", 1, 1,
            wall_deposit_fraction=0.5,
            wall_deposit_account_fractions={"process.wall_deposit": 1.0},
        ),
        request_for(
            formula_registry, "SiO", 1, 1,
            sp_data={"condensation_products_mol_per_mol_vapor": {"Si": 0.5, "SiO2": 0.5}},
        ),
    ])
    for request in requests:
        green = green_provider.dispatch(request)
        current = PROVIDER().dispatch(request)
        assert green.transition is not None
        assert current.transition is not None
        assert current.transition.debits == green.transition.debits
        assert current.transition.credits == green.transition.credits
        assert repr(current.transition) == repr(green.transition)


def test_full_supply_subfloor_o2_booking_keeps_green_noop(
    formula_registry, green_provider,
):
    vapor_mol = 1e-11
    oxygen_debit_mol = vapor_mol / 2.0
    booking = {
        "reaction_legs": [{
            "surface": "baffle",
            "stage_key": "stage_3",
            "vapour_mol": vapor_mol,
            "products_mol": {"Na2O": vapor_mol},
            "oxygen_debit_mol": oxygen_debit_mol,
            "oxygen_credit_mol": 0.0,
        }],
        "baffle_products_mol": {"Na2O": vapor_mol},
        "baffle_products_mol_by_stage": {
            "stage_3": {"Na2O": vapor_mol},
        },
        "baffle_oxygen_debit_mol": oxygen_debit_mol,
        "baffle_oxygen_credit_mol": 0.0,
        "wall_products_mol_by_account": {},
        "wall_oxygen_debit_mol": 0.0,
        "wall_oxygen_credit_mol": 0.0,
    }
    request = request_for(
        formula_registry, "Na2", vapor_mol, 1.0,
        wall_reaction_booking=booking,
    )

    green = green_provider.dispatch(request)
    current = PROVIDER().dispatch(request)

    assert green.status == current.status == "ok"
    assert green.transition is current.transition is None
    for key in (
        "credited_condensed_kg",
        "reason_skipped",
        "retained_holdup_account",
        "retained_holdup_kg",
        "retained_holdup_lifecycle",
        "typed_retry_holdup_kg",
    ):
        assert current.diagnostic[key] == green.diagnostic[key]
    actual_booking = current.diagnostic["wall_reaction_booking"]
    assert actual_booking["reaction_legs"] == []
    assert actual_booking["baffle_oxygen_debit_mol"] == 0.0


def _rounded_o2_request(formula_registry):
    reactive, baffle, wall = (
        0.2036423153975827,
        0.10648499259188045,
        0.10172651001547318,
    )
    available = 0.30065328714360356
    total_demand = math.fsum((reactive, baffle, wall))
    vapor = 4.0 * total_demand
    booking = {
        "reaction_legs": [
            {
                "surface": "baffle",
                "stage_key": "stage_3",
                "vapour_mol": 4.0 * baffle,
                "products_mol": {"Na2O": 2.0 * baffle},
                "oxygen_debit_mol": baffle,
                "oxygen_credit_mol": 0.0,
            },
            {
                "surface": "wall",
                "stage_key": "stage_3",
                "account": WALL,
                "vapour_mol": 4.0 * wall,
                "products_mol": {"Na2O": 2.0 * wall},
                "oxygen_debit_mol": wall,
                "oxygen_credit_mol": 0.0,
            },
        ],
        "baffle_oxygen_debit_mol": baffle,
        "wall_oxygen_debit_mol": wall,
        "baffle_products_mol": {"Na2O": 2.0 * baffle},
        "wall_products_mol_by_account": {WALL: {"Na2O": 2.0 * wall}},
    }
    request = request_for(
        formula_registry,
        "Na",
        vapor,
        available,
        stage3_reactive_alkali={
            "uptake_mol": 4.0 * reactive,
            "oxide_species": "Na2O",
            "oxide_product_mol": 2.0 * reactive,
            "oxygen_debit_mol": reactive,
        },
        wall_deposit_fraction=wall / total_demand,
        wall_deposit_account_fractions={WALL: 1.0},
        wall_reaction_booking=booking,
    )
    return request, available, total_demand


def test_rounded_o2_vector_is_the_vector_checked_against_supply(formula_registry):
    request, available, total_demand = _rounded_o2_request(formula_registry)
    result = PROVIDER().dispatch(request)
    assert result.status == "ok", result.diagnostic
    assert result.transition is not None
    submitted = result.transition.debits[OVERHEAD]["O2"]
    assert submitted <= available
    flag = result.diagnostic["flags"][0]
    assert flag["code"] == "overhead_o2_supply_limited"
    assert flag["demanded_mol"] == total_demand
    assert flag["available_mol"] == available
    assert {row["surface"] for row in flag["consumers"]} == {"baffle", "wall"}


def _two_wall_result(
    formula_registry, *, full_supply=False, provider_class=PROVIDER,
):
    other_wall = "process.wall_deposit_segment_probe"
    small = 1e-11 if full_supply else 2e-11
    large, association = 1e-6, 1e-8
    demand = (small + large) / 2.0
    legs = [
        {
            "surface": "wall",
            "account": account,
            "vapour_mol": extent,
            "products_mol": products,
            "oxygen_debit_mol": consumed,
            "oxygen_credit_mol": 0.0,
        }
        for account, extent, products, consumed in (
            (WALL, small, {"Na2O": small}, small / 2.0),
            (WALL, association, {"Na": 2.0 * association}, 0.0),
            (other_wall, large, {"Na2O": large}, large / 2.0),
        )
    ]
    vapor = small + association + large
    provider = provider_class(wall_deposit_accounts=[other_wall])
    result = provider.dispatch(request_for(
        formula_registry,
        "Na2",
        vapor,
        demand if full_supply else demand / 2.0,
        wall_deposit_fraction=1.0,
        wall_deposit_account_fractions={
            WALL: (small + association) / vapor,
            other_wall: large / vapor,
        },
        wall_reaction_booking={
            "reaction_legs": legs,
            "wall_oxygen_debit_mol": demand,
            "wall_oxygen_credit_mol": 0.0,
            "wall_products_mol_by_account": {
                WALL: {"Na2O": small, "Na": 2.0 * association},
                other_wall: {"Na2O": large},
            },
        },
    ))

    return result, large, other_wall


def test_two_wall_scaling_rolls_back_only_the_unmaterializable_reaction(
    formula_registry,
):
    result, large, other_wall = _two_wall_result(formula_registry)
    assert result.status == "ok", result.diagnostic
    proposal = result.transition
    assert proposal is not None
    assert proposal.debits[OVERHEAD]["O2"] == large / 4.0
    assert proposal.credits[other_wall]["Na2O"] == large / 2.0
    assert proposal.credits[WALL]["Na2"] > 0.0
    assert all(value == 0.0 for value in proposal.atom_balance_proof.values())


def test_two_wall_full_supply_partial_rollback_keeps_survivor_o2_and_closes_atoms(
    formula_registry,
):
    result, large, other_wall = _two_wall_result(
        formula_registry, full_supply=True,
    )
    assert result.status == "ok", result.diagnostic
    proposal = result.transition
    assert proposal is not None
    # The input balance equals the original two-wall booking, so f = 1.
    # The rolled-back account contributes no O2, but the surviving account
    # keeps its own full debit and matching oxide.
    assert proposal.debits[OVERHEAD]["O2"] == large / 2.0
    assert proposal.credits[other_wall]["Na2O"] == large
    assert proposal.credits[WALL].get("Na2O", 0.0) == 0.0
    rolled_back = [
        leg for leg in result.diagnostic["wall_reaction_booking"]["reaction_legs"]
        if leg.get("account") == WALL and float(leg.get("oxygen_debit_mol") or 0.0) == 0.0
        and leg.get("materialization_status") == "rolled_back_to_unchanged_vapor"
    ]
    assert rolled_back
    assert all(leg["vapour_mol"] == 0.0 for leg in rolled_back)
    assert all(leg["products_mol"] == {} for leg in rolled_back)
    assert all(leg["oxygen_debit_mol"] == 0.0 for leg in rolled_back)
    assert all(leg["oxygen_credit_mol"] == 0.0 for leg in rolled_back)

    atom_terms = {}
    for side, sign in ((proposal.debits, -1.0), (proposal.credits, 1.0)):
        for species_mol in side.values():
            for species, mol in species_mol.items():
                for element, amount in resolve_species_formula(
                    species, formula_registry,
                ).atom_moles(float(mol)).items():
                    atom_terms.setdefault(element, []).append(sign * amount)
    atom_net = {element: math.fsum(terms) for element, terms in atom_terms.items()}
    assert atom_net
    assert atom_net["O"] == 0.0
    assert all(amount == 0.0 for amount in proposal.atom_balance_proof.values())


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
    assert all(value == 0.0 for value in result.transition.atom_balance_proof.values())
    flag = result.diagnostic["flags"][0]
    assert flag["code"] == "overhead_o2_supply_limited"
    assert flag["demanded_mol"] == 0.5
    assert flag["available_mol"] == 0.0
    assert flag["f"] == 0.0
