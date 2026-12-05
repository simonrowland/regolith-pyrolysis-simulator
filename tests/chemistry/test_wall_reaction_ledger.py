"""The wall-reaction ledger books the winning stoichiometry.

Expected products are the production resolver's, checked against the
design table for the named reactions. The writer is the existing
condensation-route provider. Atom closure is an independent formula sum.
"""

from __future__ import annotations

import math
from collections import defaultdict
from pathlib import Path

import pytest

from engines.builtin.condensation_route import BuiltinCondensationRouteProvider
from simulator.accounting.formulas import (
    load_species_formulas,
    resolve_species_formula,
)
from simulator.accounting.ledger import AtomLedger
from simulator.account_ids import ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT
from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
from simulator.chemistry.kernel.dto import ProviderAccountView
from simulator.condensation import (
    WALL_DEPOSIT_ACCOUNT,
    CondensationModel,
    CondensationRouteResult,
    WallSaturationPressureRefusal,
    _assign_declared_wall_capture,
    _keep_declared_wall_deposit,
    _species_vapor_data,
    _segment_species_partial_pressures_pa,
    _molar_flow_partials_pa,
    _inlet_carrier_molar_flow_mol_s,
    _partial_pressure_closure_diagnostic,
)
from simulator.condensation_routing import (
    K_TRAP_STAGE_KEY,
    K_TRAP_STAGE_NUMBER,
    K_TRAP_SUB_ORDER,
    STAGE_KEY_BY_NUMBER,
    stage_index_for_visit_identity,
)
from simulator.core import (
    CondensationTrain,
    EvaporationFlux,
    MeltState,
    PyrolysisSimulator,
)
from simulator.state import CampaignPhase, MOLAR_MASS
from simulator.vapour_rail.nasa_cea import WallSaturationLawRefusal
from simulator.vapour_rail.wall_saturation import (
    ranked_wall_saturations,
    resolve_wall_saturation,
)
from tests.chemistry.conftest import _build_sim
from tests.chemistry.test_wall_saturation_law import (
    _HOT_TRAIN,
    _MISSING_THERMO,
    _PO2_PA,
    _TABLE_T_K,
)

_REPO = Path(__file__).resolve().parents[2]
_CHROMIA = BuiltinCondensationRouteProvider.CHROMIUM_CONDENSED_ACCOUNT
_TRAIN = "process.condensation_train"
_OVERHEAD = "process.overhead_gas"

# Design section 3.4. Ratios are mol of product per mol of vapour.
_DESIGN_WINNERS = (
    ("SiO", _PO2_PA, {"SiO2": 1.0}, 0.5),
    ("SiO", 0.0, {"Si": 0.5, "SiO2": 0.5}, 0.0),
    ("CrO", _PO2_PA, {"Cr2O3": 0.5}, 0.25),
    ("CrO", 0.0, {"Cr": 1.0 / 3.0, "Cr2O3": 1.0 / 3.0}, 0.0),
    ("CrO2", _PO2_PA, {"Cr2O3": 0.5}, -0.25),
    ("MgO_gas", None, {"MgO": 1.0}, 0.0),
)

_STATIC_SP_DATA = {
    "SiO": {
        "condensation_products_mol_per_mol_vapor": {"Si": 0.5, "SiO2": 0.5},
    },
    "CrO2": {
        "condensation_products_mol_per_mol_vapor": {"Cr2O3": 0.5, "O2": 0.25},
        "condensation_product_accounts": {
            "Cr2O3": _CHROMIA,
            "O2": _OVERHEAD,
        },
    },
}


@pytest.fixture(scope="module")
def formula_registry() -> dict:
    return load_species_formulas(_REPO / "data" / "species_catalog.yaml")


def _product_map(result) -> dict[str, float]:
    return {species: float(mol) for species, mol in result.products_mol_per_mol_vapour}


def _winner(species: str, pO2_Pa: float | None):
    row = _species_vapor_data(species)
    return resolve_wall_saturation(
        row, species_id=species, T_K=_TABLE_T_K, pO2_Pa=pO2_Pa,
    )


def _atom_net(proposal, registry) -> dict[str, float]:
    net: dict[str, float] = defaultdict(float)
    for side, sign in ((proposal.debits, -1.0), (proposal.credits, +1.0)):
        for _account, species_mol in side.items():
            for name, mol in species_mol.items():
                formula = resolve_species_formula(name, registry)
                for element, atoms in formula.atom_moles(float(mol)).items():
                    net[element] += sign * float(atoms)
    return net


def _dispatch_booking(registry, species: str, booking: dict, condensed_kg: float, *,
                      wall_fraction: float = 0.0):
    provider = BuiltinCondensationRouteProvider()
    controls = {
        "species": species,
        "condensed_kg": condensed_kg,
        "sp_data": dict(_STATIC_SP_DATA.get(species) or {}),
        "wall_reaction_booking": booking,
        "dt_hr": 1.0,
    }
    if wall_fraction > 0.0:
        controls["wall_deposit_fraction"] = wall_fraction
        controls["wall_deposit_account_fractions"] = {WALL_DEPOSIT_ACCOUNT: 1.0}
    request = IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={
                _OVERHEAD: {species: 10.0, "O2": 10.0},
                _TRAIN: {},
                WALL_DEPOSIT_ACCOUNT: {},
                _CHROMIA: {},
            },
            species_formula_registry=registry,
        ),
        temperature_C=1226.85,
        pressure_bar=1e-6,
        control_inputs=controls,
    )
    result = provider.dispatch(request)
    assert result.status == "ok", result.diagnostic
    assert result.transition is not None
    return result.transition


def _book(registry, species: str, *, pO2_Pa: float | None, p_local_pa: float,
          captured_mol: float, oxygen_mol: float, surface: str = "baffle"):
    molar_mass = resolve_species_formula(species, registry).molar_mass_kg_per_mol()
    bookings: dict = {}
    kwargs = {
        "surface": surface,
        "T_K": _TABLE_T_K,
        "p_local_pa": p_local_pa,
        "pO2_Pa": pO2_Pa,
        "oxygen_mol": oxygen_mol,
        "vapor_pressure_data": None,
        "registry": registry,
        "bookings": bookings,
    }
    if surface == "wall":
        kwargs["account"] = WALL_DEPOSIT_ACCOUNT
    else:
        kwargs["stage_key"] = STAGE_KEY_BY_NUMBER[3]
    kept_kg, oxygen_left = _keep_declared_wall_deposit(
        species, captured_mol * molar_mass, **kwargs,
    )
    return bookings.get(species), kept_kg, oxygen_left, molar_mass


@pytest.mark.parametrize(
    ("species", "pO2_Pa", "products", "o2_per"),
    _DESIGN_WINNERS,
    ids=["SiO-ox", "SiO-disp", "CrO-ox", "CrO-disp", "CrO2-reductive", "MgO-congruent"],
)
def test_design_table_matches_the_production_resolver(
    formula_registry, species, pO2_Pa, products, o2_per,
) -> None:
    winner = _winner(species, pO2_Pa)
    assert math.isfinite(winner.pressure_Pa) and winner.pressure_Pa > 0.0
    assert _product_map(winner) == pytest.approx(products)
    assert winner.o2_mol_per_mol_vapour == pytest.approx(o2_per)
    oxygen = 10.0 if o2_per > 0.0 else 0.0
    booking, kept_kg, _oxygen_left, molar_mass = _book(
        formula_registry, species,
        pO2_Pa=pO2_Pa,
        p_local_pa=winner.pressure_Pa * 4.0,
        captured_mol=1.0,
        oxygen_mol=oxygen,
    )
    assert kept_kg == pytest.approx(molar_mass, rel=1e-12)
    proposal = _dispatch_booking(formula_registry, species, booking, kept_kg)
    assert proposal.debits[_OVERHEAD][species] == pytest.approx(1.0, rel=1e-12)
    for product, ratio in products.items():
        account = _CHROMIA if product == "Cr2O3" else _TRAIN
        assert proposal.credits[account][product] == pytest.approx(ratio)
        if product != "Cr2O3":
            assert product not in proposal.credits.get(_CHROMIA, {})
    if "Cr" in products and "Cr2O3" in products:
        assert proposal.credits[_TRAIN]["Cr"] == pytest.approx(products["Cr"])
        assert "Cr" not in proposal.credits.get(_CHROMIA, {})
    if o2_per > 0.0:
        assert proposal.debits[_OVERHEAD]["O2"] == pytest.approx(o2_per)
    elif o2_per < 0.0:
        assert proposal.credits[_OVERHEAD]["O2"] == pytest.approx(-o2_per)
        assert "O2" not in proposal.debits[_OVERHEAD]
    else:
        assert "O2" not in proposal.debits[_OVERHEAD]
        assert "O2" not in proposal.credits.get(_OVERHEAD, {})
    for element, net in _atom_net(proposal, formula_registry).items():
        assert abs(net) < 1e-9


@pytest.mark.parametrize("species", sorted(_HOT_TRAIN))
def test_winner_books_through_the_writer_with_atom_balance(
    formula_registry, species: str,
) -> None:
    if species in _MISSING_THERMO:
        with pytest.raises(WallSaturationPressureRefusal) as exc_info:
            _assign_declared_wall_capture(
                species, 1.0, T_K=_TABLE_T_K, p_local_pa=1.0,
                pO2_Pa=_PO2_PA, oxygen_mol=10.0, vapor_pressure_data=None,
            )
        assert exc_info.value.reason == "wall_condensation_thermo_missing"
        return

    winner = _winner(species, _PO2_PA)
    assert math.isfinite(winner.pressure_Pa) and winner.pressure_Pa > 0.0
    oxygen = 10.0 if winner.o2_mol_per_mol_vapour > 0.0 else 0.0
    booking, kept_kg, _oxygen_left, molar_mass = _book(
        formula_registry, species,
        pO2_Pa=_PO2_PA,
        p_local_pa=winner.pressure_Pa * 4.0,
        captured_mol=1.0,
        oxygen_mol=oxygen,
    )
    assert booking is not None
    assert kept_kg == pytest.approx(molar_mass, rel=1e-12)
    proposal = _dispatch_booking(formula_registry, species, booking, kept_kg)
    assert proposal.debits[_OVERHEAD][species] == pytest.approx(1.0, rel=1e-12)

    expected = _product_map(winner)
    credited = {
        name: mol
        for account, species_mol in proposal.credits.items()
        for name, mol in species_mol.items()
    }
    # One product species is credited once. A static map that also credits
    # O2 would double the CrO2 oxygen release.
    assert set(credited) == set(expected) | (
        {"O2"} if winner.o2_mol_per_mol_vapour < 0.0 else set()
    )
    for product, ratio in expected.items():
        assert credited[product] == pytest.approx(ratio, rel=1e-12, abs=1e-12)
        account = _CHROMIA if product == "Cr2O3" else _TRAIN
        assert proposal.credits[account][product] == pytest.approx(
            ratio, rel=1e-12, abs=1e-12,
        )
    if winner.o2_mol_per_mol_vapour > 0.0:
        assert proposal.debits[_OVERHEAD]["O2"] == pytest.approx(
            winner.o2_mol_per_mol_vapour, rel=1e-12,
        )
        assert "O2" not in proposal.credits.get(_OVERHEAD, {})
    elif winner.o2_mol_per_mol_vapour < 0.0:
        assert proposal.credits[_OVERHEAD]["O2"] == pytest.approx(
            -winner.o2_mol_per_mol_vapour, rel=1e-12,
        )
        assert "O2" not in proposal.debits[_OVERHEAD]
    else:
        assert "O2" not in proposal.debits[_OVERHEAD]
        assert "O2" not in proposal.credits.get(_OVERHEAD, {})
    for element, net in _atom_net(proposal, formula_registry).items():
        assert abs(net) < 1e-9, f"{species} {element} net {net}"
    for element, net in dict(proposal.atom_balance_proof).items():
        assert abs(net) < 1e-9


def test_static_sio_map_still_books_when_no_winner_is_passed(formula_registry) -> None:
    """No booking leaves the yaml disproportionation map in force."""

    molar_mass = resolve_species_formula("SiO", formula_registry).molar_mass_kg_per_mol()
    provider = BuiltinCondensationRouteProvider()
    result = provider.dispatch(IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={_OVERHEAD: {"SiO": 10.0}, _TRAIN: {}},
            species_formula_registry=formula_registry,
        ),
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": "SiO",
            "condensed_kg": molar_mass,
            "sp_data": _STATIC_SP_DATA["SiO"],
            "dt_hr": 1.0,
        },
    ))
    assert result.status == "ok"
    proposal = result.transition
    assert proposal is not None
    assert proposal.credits[_TRAIN]["Si"] == pytest.approx(0.5)
    assert proposal.credits[_TRAIN]["SiO2"] == pytest.approx(0.5)
    assert "O2" not in proposal.debits[_OVERHEAD]
    for element, net in _atom_net(proposal, formula_registry).items():
        assert abs(net) < 1e-12


def test_wall_chromia_stays_on_the_wall_account(formula_registry) -> None:
    winner = _winner("CrO", _PO2_PA)
    booking, kept_kg, _oxygen_left, _molar_mass = _book(
        formula_registry, "CrO",
        pO2_Pa=_PO2_PA,
        p_local_pa=winner.pressure_Pa * 4.0,
        captured_mol=1.0,
        oxygen_mol=1.0,
        surface="wall",
    )
    proposal = _dispatch_booking(
        formula_registry, "CrO", booking, kept_kg, wall_fraction=1.0,
    )
    assert proposal.credits[WALL_DEPOSIT_ACCOUNT]["Cr2O3"] == pytest.approx(0.5)
    assert _CHROMIA not in proposal.credits
    assert proposal.debits[_OVERHEAD]["O2"] == pytest.approx(0.25)
    for element, net in _atom_net(proposal, formula_registry).items():
        assert abs(net) < 1e-12


def test_wall_sio_oxidative_overrides_the_static_split(formula_registry) -> None:
    winner = _winner("SiO", _PO2_PA)
    booking, kept_kg, _oxygen_left, _molar_mass = _book(
        formula_registry, "SiO",
        pO2_Pa=_PO2_PA,
        p_local_pa=winner.pressure_Pa * 4.0,
        captured_mol=1.0,
        oxygen_mol=1.0,
        surface="wall",
    )
    proposal = _dispatch_booking(
        formula_registry, "SiO", booking, kept_kg, wall_fraction=1.0,
    )
    assert proposal.credits[WALL_DEPOSIT_ACCOUNT]["SiO2"] == pytest.approx(1.0)
    assert "Si" not in proposal.credits.get(WALL_DEPOSIT_ACCOUNT, {})
    assert _TRAIN not in proposal.credits
    assert proposal.debits[_OVERHEAD]["O2"] == pytest.approx(0.5)
    for element, net in _atom_net(proposal, formula_registry).items():
        assert abs(net) < 1e-12


@pytest.mark.parametrize("species", sorted(_HOT_TRAIN - _MISSING_THERMO))
def test_undersaturated_capture_books_nothing(formula_registry, species: str) -> None:
    winner = _winner(species, _PO2_PA)
    booking, kept_kg, oxygen_left, _molar_mass = _book(
        formula_registry, species,
        pO2_Pa=_PO2_PA,
        p_local_pa=winner.pressure_Pa,
        captured_mol=1.0,
        oxygen_mol=10.0,
    )
    assert booking is None
    assert kept_kg == 0.0
    assert oxygen_left == pytest.approx(10.0)


def test_oxidant_limit_books_the_next_reaction_only_when_it_is_supersaturated(
    formula_registry,
) -> None:
    """SiO at 1500 K. Oxidative Psat is far below disproportionation.

    A short oxygen budget takes the oxidative leg first. The residual
    disproportionates only while that reaction's own Psat is below the
    local pressure. Otherwise the residual stays vapour.
    """

    row = _species_vapor_data("SiO")
    ladder = ranked_wall_saturations(
        row, species_id="SiO", T_K=_TABLE_T_K, pO2_Pa=_PO2_PA,
    )
    oxidative, disproportionation = ladder
    assert oxidative.o2_mol_per_mol_vapour == pytest.approx(0.5)
    assert _product_map(disproportionation) == pytest.approx({"Si": 0.5, "SiO2": 0.5})
    assert disproportionation.pressure_Pa > oxidative.pressure_Pa
    oxygen = 0.1
    p_both = disproportionation.pressure_Pa * 4.0
    p_oxidative_only = math.sqrt(
        oxidative.pressure_Pa * disproportionation.pressure_Pa,
    )
    assert oxidative.pressure_Pa < p_oxidative_only < disproportionation.pressure_Pa

    both, both_kg, both_oxygen, molar_mass = _book(
        formula_registry, "SiO",
        pO2_Pa=_PO2_PA, p_local_pa=p_both, captured_mol=1.0, oxygen_mol=oxygen,
    )
    assert both is not None
    assert both_oxygen >= 0.0
    assert both_oxygen <= oxygen
    # 0.1 mol O2 books 0.2 mol of the oxidative leg. The other 0.8 mol
    # disproportionates: 0.4 mol Si. The one-ULP oxidant rounding moves
    # that only in the last digits.
    assert both["baffle_products_mol"]["Si"] == pytest.approx(0.4, rel=1e-6)
    assert both["baffle_products_mol"]["SiO2"] > both["baffle_products_mol"]["Si"]
    assert both["baffle_oxygen_debit_mol"] <= oxygen
    assert both["baffle_oxygen_debit_mol"] == pytest.approx(oxygen, rel=1e-6)
    assert both_kg == pytest.approx(molar_mass, rel=1e-9)
    proposal = _dispatch_booking(formula_registry, "SiO", both, both_kg)
    assert proposal.debits[_OVERHEAD]["SiO"] == pytest.approx(1.0, rel=1e-12)
    assert proposal.credits[_TRAIN]["Si"] == pytest.approx(
        both["baffle_products_mol"]["Si"], rel=1e-12,
    )
    assert proposal.debits[_OVERHEAD]["O2"] == pytest.approx(
        both["baffle_oxygen_debit_mol"], rel=1e-12,
    )
    for element, net in _atom_net(proposal, formula_registry).items():
        assert abs(net) < 1e-9

    limited, limited_kg, limited_oxygen, _molar = _book(
        formula_registry, "SiO",
        pO2_Pa=_PO2_PA, p_local_pa=p_oxidative_only,
        captured_mol=1.0, oxygen_mol=oxygen,
    )
    assert limited is not None
    assert "Si" not in limited["baffle_products_mol"]
    assert limited["baffle_products_mol"]["SiO2"] == pytest.approx(
        limited["baffle_oxygen_debit_mol"] / 0.5, rel=1e-6,
    )
    assert limited_kg == pytest.approx(
        limited["baffle_products_mol"]["SiO2"] * molar_mass, rel=1e-6,
    )
    assert limited_kg < both_kg
    assert limited_oxygen >= 0.0
    proposal = _dispatch_booking(formula_registry, "SiO", limited, limited_kg)
    assert "Si" not in proposal.credits.get(_TRAIN, {})
    for element, net in _atom_net(proposal, formula_registry).items():
        assert abs(net) < 1e-9


def test_missing_po2_books_flagged_cold_sio_disproportionation(formula_registry) -> None:
    bookings = {}
    molar_mass = resolve_species_formula("SiO", formula_registry).molar_mass_kg_per_mol()
    kept, oxygen = _keep_declared_wall_deposit(
        "SiO", molar_mass, surface="baffle", T_K=313.15,
        p_local_pa=1.0, pO2_Pa=None, oxygen_mol=0.0,
        vapor_pressure_data=None, registry=formula_registry, bookings=bookings,
        stage_key=K_TRAP_STAGE_KEY,
    )
    assert kept == pytest.approx(molar_mass)
    assert oxygen == 0.0
    booking = bookings["SiO"]
    assert booking["baffle_products_mol"] == {"Si": 0.5, "SiO2": 0.5}
    leg = booking["reaction_legs"][0]
    assert leg["reaction_id"] == "disproportionation"
    assert leg["notices"] == ("wall_pO2_unknown_pO2_free_route_used",)
    proposal = _dispatch_booking(formula_registry, "SiO", booking, kept)
    assert all(abs(net) < 1e-9 for net in _atom_net(proposal, formula_registry).values())


def test_species_without_a_wall_block_is_unchanged(formula_registry) -> None:
    bookings: dict = {}
    kept, oxygen = _keep_declared_wall_deposit(
        "Mg", 0.25, surface="baffle", T_K=_TABLE_T_K, p_local_pa=10.0,
        pO2_Pa=None, oxygen_mol=1.0, vapor_pressure_data=None,
        registry=formula_registry, bookings=bookings,
        stage_key=STAGE_KEY_BY_NUMBER[1],
    )
    assert kept == 0.25
    assert oxygen == 1.0
    assert bookings == {}


@pytest.mark.usefixtures("production_configured_condensation_route")
def test_through_route_books_the_sio_winner(formula_registry) -> None:
    """A stage-3-through SiO parcel carries its evaporation oxygen.

    The route records the winner's products for whatever mass it keeps.
    Silicon in those products equals the kept vapour, and the oxygen
    difference is the booking's debit or credit.
    """

    model = CondensationModel(CondensationTrain.create_default())
    model.train.collection_route["stage3_route"] = "through"
    melt = MeltState()
    melt.temperature_C = 1600.0
    route = model.route(
        EvaporationFlux(species_kg_hr={"SiO": 1.0}, total_kg_hr=1.0),
        melt,
    )
    kept_kg = route.condensed_for_species("SiO") + route.wall_deposit_by_species.get(
        "SiO", 0.0,
    )
    assert kept_kg > 0.0
    booking = route.wall_reaction_booking_by_species["SiO"]
    molar_mass = resolve_species_formula("SiO", formula_registry).molar_mass_kg_per_mol()
    vapour_mol = kept_kg / molar_mass
    products: dict[str, float] = defaultdict(float)
    for product, mol in booking["baffle_products_mol"].items():
        products[product] += float(mol)
    for _account, species_mol in booking["wall_products_mol_by_account"].items():
        for product, mol in species_mol.items():
            products[product] += float(mol)
    silicon = products.get("Si", 0.0) + products.get("SiO2", 0.0)
    assert silicon == pytest.approx(vapour_mol, rel=1e-9)
    oxygen_from_products = 2.0 * products.get("SiO2", 0.0)
    oxygen_from_vapour = vapour_mol
    oxygen_movement = (
        float(booking["baffle_oxygen_debit_mol"])
        + float(booking["wall_oxygen_debit_mol"])
        - float(booking["baffle_oxygen_credit_mol"])
        - float(booking["wall_oxygen_credit_mol"])
    )
    assert oxygen_from_products - oxygen_from_vapour == pytest.approx(
        2.0 * oxygen_movement, rel=1e-9, abs=1e-9,
    )
    assert route.silica_capture_kg() == pytest.approx(
        booking["baffle_products_mol"].get("SiO2", 0.0) * MOLAR_MASS["SiO2"] / 1000.0,
    )


def test_oxidative_silica_mass_is_the_booked_mole_not_the_static_half() -> None:
    vapour_kg = MOLAR_MASS["SiO"] / 1000.0
    static = CondensationRouteResult(condensed_by_stage_species={
        STAGE_KEY_BY_NUMBER[3]: {"SiO": vapour_kg},
    })
    oxidative = CondensationRouteResult(
        condensed_by_stage_species={
            STAGE_KEY_BY_NUMBER[3]: {"SiO": vapour_kg},
        },
        wall_reaction_booking_by_species={
            "SiO": {
                "baffle_products_mol": {"SiO2": 1.0},
                "baffle_products_mol_by_stage": {
                    STAGE_KEY_BY_NUMBER[3]: {"SiO2": 1.0},
                },
            },
        },
    )
    assert static.silica_capture_kg() == pytest.approx(
        0.5 * MOLAR_MASS["SiO2"] / 1000.0,
    )
    assert oxidative.silica_capture_kg() == pytest.approx(MOLAR_MASS["SiO2"] / 1000.0)
    assert oxidative.silica_capture_kg(3) == pytest.approx(oxidative.silica_capture_kg())
    assert oxidative.silica_capture_kg(2) == 0.0
    assert oxidative.silica_capture_kg() == pytest.approx(2.0 * static.silica_capture_kg())


def test_general_oxidant_limit_reaches_a_non_oxidative_sibling(formula_registry) -> None:
    """Every hot-train species whose lowest Psat consumes oxygen."""

    seen = 0
    for species in sorted(_HOT_TRAIN - _MISSING_THERMO):
        row = _species_vapor_data(species)
        try:
            ladder = ranked_wall_saturations(
                row, species_id=species, T_K=_TABLE_T_K, pO2_Pa=_PO2_PA,
            )
        except WallSaturationLawRefusal:
            continue
        winner = ladder[0]
        if winner.o2_mol_per_mol_vapour <= 0.0:
            continue
        later = next(
            (
                item for item in ladder[1:]
                if item.o2_mol_per_mol_vapour <= 0.0
                and math.isfinite(item.pressure_Pa)
                and item.pressure_Pa > winner.pressure_Pa
            ),
            None,
        )
        if later is None:
            continue
        seen += 1
        oxygen = winner.o2_mol_per_mol_vapour * 0.2
        p_both = max(item.pressure_Pa for item in ladder if math.isfinite(item.pressure_Pa)) * 4.0
        p_only = math.sqrt(winner.pressure_Pa * later.pressure_Pa)
        both, both_kg, oxygen_left, molar_mass = _book(
            formula_registry, species,
            pO2_Pa=_PO2_PA, p_local_pa=p_both, captured_mol=1.0, oxygen_mol=oxygen,
        )
        assert both is not None
        assert oxygen_left >= 0.0
        assert both["baffle_oxygen_debit_mol"] <= oxygen * (1.0 + 1e-9)
        # The residual is booked, so the kept mass is the whole capture.
        assert both_kg == pytest.approx(molar_mass, rel=1e-6)
        later_only = set(_product_map(later)) - set(_product_map(winner))
        assert later_only <= set(both["baffle_products_mol"])
        only, only_kg, only_oxygen, _molar_mass = _book(
            formula_registry, species,
            pO2_Pa=_PO2_PA, p_local_pa=p_only, captured_mol=1.0, oxygen_mol=oxygen,
        )
        assert only is not None
        assert only_oxygen >= 0.0
        assert only["baffle_oxygen_debit_mol"] <= oxygen * (1.0 + 1e-9)
        for product in later_only:
            assert product not in only["baffle_products_mol"]
        assert only_kg < 0.5 * molar_mass
        proposal = _dispatch_booking(formula_registry, species, only, only_kg)
        for element, net in _atom_net(proposal, formula_registry).items():
            assert abs(net) < 1e-9, f"{species} {element} net {net}"
    assert seen >= 2


def _bare_projector(formula_registry, ledger: AtomLedger):
    sim = object.__new__(PyrolysisSimulator)
    sim.atom_ledger = ledger
    sim.train = CondensationTrain.create_default()
    sim.species_formula_registry = formula_registry
    sim.vapor_pressures = {}
    sim._last_condensed_by_stage_species_delta = {}
    sim._last_impurity_delta = {}
    sim._stage_collection_kg_by_source = {}
    sim._LEDGER_KG_TOL = 1e-9
    return sim


def test_k_trap_swing_moves_booked_silica_not_static_silicon(formula_registry) -> None:
    """Oxidative SiO credits SiO2 only. The cartridge swing must not
    withdraw the static disproportionation's elemental Si.
    """
    ledger = AtomLedger()
    ledger.load_external_mol(
        _TRAIN,
        {"SiO2": 1.0},
        source="oxidative SiO booking",
        material_origin="feedstock",
    )
    silica_kg = ledger.kg_by_account(_TRAIN)["SiO2"]
    vapour_kg = MOLAR_MASS["SiO"] / 1000.0
    sim = _bare_projector(formula_registry, ledger)
    sim._last_condensation_baffle_product_kg_by_account = {
        _TRAIN: {"SiO2": silica_kg},
    }
    route = CondensationRouteResult(
        condensed_by_stage_species={K_TRAP_STAGE_KEY: {"SiO": vapour_kg}},
        capture_kg_by_stage_identity={
            (K_TRAP_STAGE_NUMBER, K_TRAP_SUB_ORDER): {"SiO": vapour_kg},
        },
        wall_reaction_booking_by_species={
            "SiO": {"baffle_products_mol": {"SiO2": 1.0}},
        },
    )
    projected = sim._project_routed_condensate(
        route, "SiO", vapour_kg,
        {"condensation_products_mol_per_mol_vapor": {"Si": 0.5, "SiO2": 0.5}},
    )
    assert projected == {"SiO2": pytest.approx(silica_kg)}
    assert ledger.kg_by_account(_TRAIN).get("Si", 0.0) == 0.0
    assert ledger.kg_by_account(_TRAIN).get("SiO2", 0.0) == pytest.approx(0.0)
    residue = ledger.kg_by_account(ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT)
    assert residue.get("SiO2", 0.0) == pytest.approx(silica_kg)
    trap_idx = stage_index_for_visit_identity(
        sim.train, K_TRAP_STAGE_NUMBER, K_TRAP_SUB_ORDER,
    )
    collected = sim.train.stages[trap_idx].collected_kg
    assert collected.get("SiO2", 0.0) == pytest.approx(silica_kg)
    assert collected.get("Si", 0.0) == 0.0


def test_booked_chromia_is_projected_without_a_train_swing(formula_registry) -> None:
    ledger = AtomLedger()
    ledger.load_external_mol(
        _CHROMIA,
        {"Cr2O3": 0.5},
        source="oxidative CrO booking",
        material_origin="feedstock",
    )
    chromia_kg = ledger.kg_by_account(_CHROMIA)["Cr2O3"]
    vapour_kg = resolve_species_formula(
        "CrO", formula_registry,
    ).molar_mass_kg_per_mol()
    sim = _bare_projector(formula_registry, ledger)
    sim._last_condensation_baffle_product_kg_by_account = {
        _CHROMIA: {"Cr2O3": chromia_kg},
    }
    route = CondensationRouteResult(
        condensed_by_stage_species={
            STAGE_KEY_BY_NUMBER[2]: {"CrO": vapour_kg},
        },
        capture_kg_by_stage_identity={(2, 0): {"CrO": vapour_kg}},
        wall_reaction_booking_by_species={
            "CrO": {"baffle_products_mol": {"Cr2O3": 0.5}},
        },
    )
    projected = sim._project_routed_condensate(
        route, "CrO", vapour_kg, {},
    )
    assert projected == {"Cr2O3": pytest.approx(chromia_kg)}
    assert ledger.kg_by_account(_TRAIN) == {}
    assert ledger.kg_by_account(_CHROMIA)["Cr2O3"] == pytest.approx(chromia_kg)
    stage_idx = stage_index_for_visit_identity(sim.train, 2, 0)
    assert sim.train.stages[stage_idx].collected_kg["Cr2O3"] == pytest.approx(
        chromia_kg,
    )
    assert sim._stage_collection_kg_by_source[
        (_CHROMIA, stage_idx, "Cr2O3")
    ] == pytest.approx(chromia_kg)


def test_empty_booking_does_not_fall_through_to_the_static_silicon_split(
    formula_registry,
) -> None:
    ledger = AtomLedger()
    sim = _bare_projector(formula_registry, ledger)
    sim._last_condensation_baffle_product_kg_by_account = {}
    vapour_kg = MOLAR_MASS["SiO"] / 1000.0
    route = CondensationRouteResult(
        condensed_by_stage_species={K_TRAP_STAGE_KEY: {"SiO": vapour_kg}},
        capture_kg_by_stage_identity={
            (K_TRAP_STAGE_NUMBER, K_TRAP_SUB_ORDER): {"SiO": vapour_kg},
        },
        wall_reaction_booking_by_species={"SiO": {}},
    )
    projected = sim._project_routed_condensate(
        route, "SiO", vapour_kg,
        {"condensation_products_mol_per_mol_vapor": {"Si": 0.5, "SiO2": 0.5}},
    )
    assert projected == {}
    assert ledger.kg_by_account() == {}
    assert sim.train.total_by_species() == {}


def test_stage_baffle_snapshot_keeps_train_and_chromia_solids(formula_registry) -> None:
    sim = object.__new__(PyrolysisSimulator)
    sim.species_formula_registry = formula_registry
    proposal = type("Proposal", (), {})()
    proposal.credits = {
        _TRAIN: {"SiO2": 1.0, "O2": 0.1},
        _CHROMIA: {"Cr2O3": 0.5},
        "process.wall_deposit": {"SiO2": 0.2},
        "process.overhead_gas": {"O2": 0.25},
        "process.condensation_retained_holdup": {"SiO": 0.01},
    }
    snapped = sim._stage_baffle_product_kg_from_credits(proposal)
    assert set(snapped) == {_TRAIN, _CHROMIA}
    assert set(snapped[_TRAIN]) == {"SiO2"}
    sio2 = resolve_species_formula("SiO2", formula_registry)
    chromia = resolve_species_formula("Cr2O3", formula_registry)
    assert snapped[_TRAIN]["SiO2"] == pytest.approx(sio2.molar_mass_kg_per_mol())
    assert snapped[_CHROMIA]["Cr2O3"] == pytest.approx(
        0.5 * chromia.molar_mass_kg_per_mol(),
    )


def test_supplied_oxygen_partial_survives_segment_depletion() -> None:
    partials = _segment_species_partial_pressures_pa(
        {"SiO": 20.0, "O2": 30.0}, 100.0,
        {"SiO": 1.0}, {"stage": {"SiO": 0.5}},
    )["stage"]
    # Unit inlet basis: .1 SiO + .3 O2 + .5 carrier = .9 total.
    assert partials == pytest.approx({"SiO": 100.0 / 9.0, "O2": 100.0 / 3.0})


@pytest.mark.usefixtures("production_configured_condensation_route")
def test_stage_wall_law_uses_supplied_stream_oxygen(formula_registry) -> None:
    model = CondensationModel(CondensationTrain.create_default())
    model.train.collection_route["stage3_route"] = "divert"
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0, pipe_diameter_m=0.12,
        gas_temperature_C=1600.0, carrier_gas="Kr",
        species_partial_pressures_mbar={"SiO": 1.0, "O2": 1.0},
    )
    # A finite, existing parcel budget; pO2 comes from the supplied composition.
    model.retained_vapor_mol["O2"] = 100.0
    route = model.route(
        EvaporationFlux(species_kg_hr={"SiO": 1.0}, total_kg_hr=1.0), MeltState(),
    )
    booking = route.wall_reaction_booking_by_species["SiO"]
    assert booking["reaction_legs"]
    assert any(leg["reaction_id"] == "oxidative" for leg in booking["reaction_legs"])
    assert all("wall_pO2_unknown_pO2_free_route_used" not in leg["notices"]
               for leg in booking["reaction_legs"])
    assert all("O2" in partials for partials in
               model.wall_species_partial_pressures_pa_by_segment.values())


@pytest.mark.usefixtures("production_configured_condensation_route")
@pytest.mark.parametrize("species", ["CrO", "CrO2", "CrO3"])
def test_flagged_chromium_carriers_capture_at_stage2_with_lineage(
    formula_registry, vapor_pressure_data, species,
) -> None:
    carrier = {
        "species_id": species,
        "pressure": {"kind": "value", "pa": 100.0},
        "flux": {"kind": "eligible", "alpha_ref": "test:alpha"},
        "is_flux_active": True,
        "validation_status": "modeled-PENDING",
        "verdict_status": "status_bearing_non_authoritative",
        "certification_ceiling": "never",
    }
    model = CondensationModel(CondensationTrain.create_default(),
                              vapor_pressure_data=vapor_pressure_data)
    flux = EvaporationFlux(
        species_kg_hr={species: 1.0}, total_kg_hr=1.0,
        carrier_authority_by_species={species: carrier},
    )
    melt = MeltState()
    melt.temperature_C = 1600.0
    # The production fixture supplies the real transport/collector geometry.
    generated_oxygen = model.route(flux, melt)
    assert model.operating_history[-1]["mixture_input_path"] == (
        "committed_oxygen_with_transport_carrier"
    )
    for partials in model.wall_species_partial_pressures_pa_by_segment.values():
        assert math.fsum(partials.values()) == pytest.approx(
            model.overhead_pressure_mbar * 100.0, rel=1e-9,
        )
    if species == "CrO":
        assert generated_oxygen.condensed_by_stage_species[
            STAGE_KEY_BY_NUMBER[2]
        ][species] > 0.0
    model.configure_operating_conditions(
        species_partial_pressures_mbar={
            species: model.overhead_pressure_mbar * 0.1,
            "O2": model.overhead_pressure_mbar * 0.1,
        },
    )
    model.retained_vapor_mol["O2"] = 100.0
    route = model.route(flux, melt)
    capture = route.condensed_by_stage_species.get(STAGE_KEY_BY_NUMBER[2], {}).get(species, 0.0)
    assert capture > 0.0, str(route.condensation_refusals_by_species)
    authority = route.condensation_authority_by_species[species]
    assert authority["carrier_authority"] == carrier
    assert authority["authoritative_for_condensation"] is False
    assert authority["condensed_mass_kg_hr"] > 0.0
    assert route.carrier_authority_by_species[species] == carrier
    booking = route.wall_reaction_booking_by_species[species]
    legs = booking["reaction_legs"]
    assert any(leg["stage_key"] == STAGE_KEY_BY_NUMBER[2] for leg in legs)
    condensed = route.condensed_for_species(species)
    wall = route.wall_deposit_by_species.get(species, 0.0)
    proposal = _dispatch_booking(
        formula_registry, species, booking, condensed + wall,
        wall_fraction=wall / (condensed + wall),
    )
    assert all(abs(net) < 1e-9 for net in _atom_net(proposal, formula_registry).values())


@pytest.mark.parametrize("carrier", ["Kr", "Ar", "N2", "O2"])
def test_complete_dalton_mixture_closes_at_every_segment(carrier) -> None:
    flows = {"SiO": 2.0, "CrO": 1.0, "O2": 3.0}
    flows[carrier] = flows.get(carrier, 0.0) + 4.0
    partials = _molar_flow_partials_pa(flows, 900.0)
    assert math.fsum(partials.values()) == pytest.approx(900.0, rel=1e-9)
    assert partials["SiO"] / partials["CrO"] == pytest.approx(2.0)
    stages = _segment_species_partial_pressures_pa(
        partials, 900.0, {"SiO": 1.0, "CrO": 1.0},
        {"first": {"SiO": 0.5, "CrO": 0.8},
         "second": {"SiO": 0.1, "CrO": 0.1}},
    )
    for local in stages.values():
        assert math.fsum(local.values()) == pytest.approx(900.0, rel=1e-9)
        assert local["O2"] > 0.0


def test_flagged_cro_commits_condensate_with_upstream_flag_and_reaction(
    vapor_pressure_data, feedstocks_data, setpoints_data,
) -> None:
    from tests.chemistry.conftest import _build_sim
    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    sim.melt.temperature_C = 1600.0
    carrier = {
        "species_id": "CrO",
        "pressure": {"kind": "value", "pa": 100.0},
        "flux": {"kind": "eligible", "alpha_ref": "test:alpha"},
        "is_flux_active": True,
        "validation_status": "modeled-PENDING",
        "verdict_status": "status_bearing_non_authoritative",
        "certification_ceiling": "never",
    }
    flux = EvaporationFlux(
        species_kg_hr={"CrO": 0.001}, total_kg_hr=0.001,
        carrier_authority_by_species={"CrO": carrier},
    )
    sim._configure_condensation_operating_conditions(flux)
    route = sim.condensation_model.route(flux, sim.melt)
    assert route.condensed_for_species("CrO") + route.wall_deposit_by_species.get("CrO", 0.0) > 0.0
    outcome = sim._route_evaporated_species_to_condensation(
        route, "CrO", 0.001, apply_evaporative_redox_source_terms=False,
    )
    assert outcome["evaporation_transition"] is not None
    lots = [lot for transition in sim.atom_ledger.transitions
            for lot in transition.credits if "condensation_authority" in lot.meta]
    assert lots
    for lot in lots:
        assert lot.meta["condensation_authority"]["carrier_authority"] == carrier
        assert lot.meta["condensation_authority"]["authoritative_for_condensation"] is False
        assert lot.meta["wall_reaction_booking"]["reaction_legs"]


def test_complete_mixture_does_not_invent_roundoff_carrier_after_capture() -> None:
    partials = _molar_flow_partials_pa(
        {"Fe": 5.0, "Na": 3.14159, "Kr": 0.0, "O2": 0.0}, 900.0,
    )
    downstream = _segment_species_partial_pressures_pa(
        partials, 900.0, {"Fe": 1.0, "Na": 1.0},
        {"cold": {"Fe": 1e-10, "Na": 1e-10}},
    )["cold"]
    # Uniform removal changes flow, not mole fraction. An inlet rounding
    # residual cannot become a physical carrier when vapours disappear.
    assert downstream == pytest.approx(partials, rel=1e-9, abs=1e-12)
    assert math.fsum(downstream.values()) == pytest.approx(900.0, rel=1e-9)

@pytest.mark.usefixtures("production_configured_condensation_route")
def test_wall_capture_spends_only_committed_oxygen(formula_registry) -> None:
    model = CondensationModel(CondensationTrain.create_default())
    model.train.collection_route["stage3_route"] = "divert"
    model.retained_vapor_mol["O2"] = 0.01
    route = model.route(
        EvaporationFlux(species_kg_hr={"SiO": 1.0}, total_kg_hr=1.0),
        MeltState(temperature_C=1600.0),
    )
    booking = route.wall_reaction_booking_by_species["SiO"]
    debit = booking["baffle_oxygen_debit_mol"] + booking["wall_oxygen_debit_mol"]
    credit = booking["baffle_oxygen_credit_mol"] + booking["wall_oxygen_credit_mol"]
    assert debit <= 0.01 + credit
    assert any(leg["reaction_id"] == "disproportionation"
               for leg in booking["reaction_legs"])
    assert any(leg["reaction_id"] == "oxidative"
               for leg in booking["reaction_legs"])


def test_zero_flow_closure_is_not_applicable() -> None:
    for partials in ({}, {"O2": 0.0, "Kr": 0.0}):
        assert _partial_pressure_closure_diagnostic(partials, 900.0) == {
            "status": "not_applicable", "reason": "no_advective_parcel",
            "relative_error": None,
        }


def test_uncommitted_reductive_credit_is_not_lent_to_next_capture() -> None:
    legs, oxygen_left, unbooked = _assign_declared_wall_capture(
        "CrO2", 1.0, T_K=_TABLE_T_K, p_local_pa=1.0e6,
        pO2_Pa=50.0, oxygen_mol=0.0, vapor_pressure_data=None,
    )
    assert unbooked == 0.0
    assert sum(leg["oxygen_credit_mol"] for leg in legs) == pytest.approx(0.25)
    assert oxygen_left == 0.0


def test_transport_does_not_promote_complete_map_roundoff_to_carrier() -> None:
    partials = _molar_flow_partials_pa({"Fe": 5.0, "Na": 3.14159}, 900.0)
    carrier, _ = _inlet_carrier_molar_flow_mol_s(
        {"Fe": 1.0, "Na": 1.0}, partials, 900.0, vapor_pressure_data=None,
    )
    assert carrier == 0.0


@pytest.mark.usefixtures("production_configured_condensation_route")
def test_zero_flow_route_counts_na_closure_without_deposit() -> None:
    model = CondensationModel(CondensationTrain.create_default())
    result = model.route(EvaporationFlux(), MeltState(temperature_C=1600.0))
    assert result.wall_deposit_by_species == {}
    assert result.condensed_by_stage_species == {}
    stages = model.last_stage_bulk_gas
    assert stages
    history = model.operating_history[-1]
    walls = history["segment_partial_pressure_closure"]
    for closure in [*walls.values(), *(row["partial_pressure_closure"] for row in stages)]:
        assert closure == {
            "status": "not_applicable", "reason": "no_advective_parcel",
            "relative_error": None,
        }
    assert history["no_advective_parcel_count"] == len(walls) + len(stages)


def _transition_o2_mol(transition, side):
    return math.fsum(
        lot.species_moles_for().get("O2", 0.0)
        for lot in getattr(transition, side)
        if lot.account == _OVERHEAD
    )


def _transition_flags(transition):
    return tuple(
        flag
        for lot in (*transition.debits, *transition.credits)
        for flag in lot.meta.get("flags", ())
    )


def _assert_lot_flag(transition, *, code, factor):
    lots = (*transition.debits, *transition.credits)
    assert lots
    for lot in lots:
        flags = lot.meta.get("flags", ())
        flag = next(flag for flag in flags if flag["code"] == code)
        assert flag["f"] == factor


def test_post_c4_plain_c2a_batch_reserves_evaporation_and_condensation_o2(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.melt.campaign = CampaignPhase.C2A
    sim.melt.campaign_hour = 3
    sim.melt.hour = 124
    # Reproduce the measured h124 order: exchange credits 4.863e-9 mol O2,
    # then AlO evaporation supplies 3.43e-10 mol. Its source evaporation does
    # not draw O2, so it stays full extent while the wall reaction shares the
    # reservation with CrO2/CrO3 evaporation and the Na2 booking.
    exchange_mol = 4.863e-9
    sim.atom_ledger.load_external_mol(
        "reservoir.fo2_buffer",
        {"O2": exchange_mol},
        source="h124 oxygen reservoir exchange fixture",
        material_origin="reagent",
    )
    exchange = sim._dispatch_and_commit(
        ChemistryIntent.OXYGEN_RESERVOIR_EXCHANGE,
        control_inputs={"dn_to_headspace_mol": exchange_mol},
    )
    assert exchange.transition is not None
    exchange_transition = sim.atom_ledger.transitions[-1]
    assert exchange_transition.name == "oxygen_reservoir_exchange"
    available_o2_mol = sim.atom_ledger.mol_by_account(_OVERHEAD)["O2"]

    al_capture_mol = 1.048e-9
    al_booking, al_kept_kg, _al_o2_left, _al_molar_mass = _book(
        sim.species_formula_registry,
        "AlO",
        pO2_Pa=50.0,
        p_local_pa=1e6,
        captured_mol=al_capture_mol,
        oxygen_mol=1.0,
    )
    assert al_booking is not None
    na2_booking, na2_kept_kg, _na2_o2_left, na2_molar_mass = _book(
        sim.species_formula_registry,
        "Na2",
        pO2_Pa=50.0,
        p_local_pa=1e6,
        captured_mol=8.895006489135e-9,
        oxygen_mol=1.0,
    )
    assert na2_booking is not None
    na2_kg = na2_kept_kg / na2_molar_mass
    na2_demand_mol = na2_booking["baffle_oxygen_debit_mol"]

    o2_molar_mass = resolve_species_formula(
        "O2", sim.species_formula_registry,
    ).molar_mass_kg_per_mol()
    al_stoich = sim._evaporation_stoich("AlO", sim.vapor_pressures[
        "oxide_vapors"]["AlO"])
    cr2_stoich = sim._evaporation_stoich("CrO2", sim.vapor_pressures[
        "oxide_vapors"]["CrO2"])
    cr3_stoich = sim._evaporation_stoich("CrO3", sim.vapor_pressures[
        "oxide_vapors"]["CrO3"])
    assert al_stoich["O2_per_product_kg"] > 0.0
    assert cr2_stoich["O2_per_product_kg"] < 0.0
    assert cr3_stoich["O2_per_product_kg"] < 0.0

    # Premise: the measured batch draws 3.333e-9 and 1.530e-9 mol O2 in
    # CrO2 and CrO3 evaporation, while the AlO and Na2 bookings demand their
    # production-resolved amounts. Algebra: m_vap=n_O2*M(O2)/|kg O2 per kg
    # vapor|. Units are mol*kg/mol divided by kg O2/kg vapor = kg vapor in
    # this one-hour tick. The single owner must apply one f to these draws and
    # both bookings; at full supply f=1 leaves every production extent intact.
    al_rate_kg_hr = 0.343e-9 * o2_molar_mass / al_stoich[
        "O2_per_product_kg"
    ]
    cr2_rate_kg_hr = 3.333e-9 * o2_molar_mass / abs(
        cr2_stoich["O2_per_product_kg"]
    )
    cr3_rate_kg_hr = 1.530e-9 * o2_molar_mass / abs(
        cr3_stoich["O2_per_product_kg"]
    )
    assert al_rate_kg_hr >= al_kept_kg
    fe_rate_kg_hr = 1.0e-8
    route = CondensationRouteResult(
        wall_route_species_order=("AlO", "CrO2", "CrO3", "Na2", "Fe"),
        remaining_by_species={
            "AlO": al_rate_kg_hr - al_kept_kg,
            "CrO2": 0.0,
            "CrO3": cr3_rate_kg_hr,
            "Na2": 0.0,
            "Fe": 0.0,
        },
        wall_reaction_booking_by_species={
            "AlO": al_booking,
            "Na2": na2_booking,
        },
    )
    monkeypatch.setattr(
        sim.condensation_model,
        "route",
        lambda _flux, _melt: route,
    )
    original_dispatch = sim._dispatch_only
    routed_species = []

    def require_route_reservation(
        intent, *, control_inputs, **_dispatch_context,
    ):
        if intent is ChemistryIntent.CONDENSATION_ROUTE:
            reservation = control_inputs.get("overhead_o2_reservation")
            assert reservation is not None
            assert reservation["status"] == "ok"
            routed_species.append(control_inputs["species"])
        return original_dispatch(intent, control_inputs=control_inputs)

    monkeypatch.setattr(sim, "_dispatch_only", require_route_reservation)

    transition_count = len(sim.atom_ledger.transitions)
    sim._route_to_condensation(EvaporationFlux(
        species_kg_hr={
            "AlO": al_rate_kg_hr,
            "CrO2": cr2_rate_kg_hr,
            "CrO3": cr3_rate_kg_hr,
            "Na2": na2_kg,
            "Fe": fe_rate_kg_hr,
        },
    ))

    transitions = sim.atom_ledger.transitions[transition_count:]
    by_name = {transition.name: transition for transition in transitions}
    expected_order = (
        "evaporate_AlO",
        "condense_AlO",
        "evaporate_CrO2",
        "condense_CrO2",
        "evaporate_CrO3",
        "evaporate_Na2",
        "condense_Na2",
        "evaporate_Fe",
        "condense_Fe",
    )
    actual_order = tuple(
        transition.name for transition in transitions
        if transition.name in expected_order
    )
    assert actual_order == expected_order
    assert routed_species == ["AlO", "CrO2", "CrO3", "Na2", "Fe"]
    reservation = route.overhead_o2_reservation
    assert reservation["status"] == "ok"
    assert reservation["available_mol"] == pytest.approx(
        available_o2_mol,
        rel=1e-12,
    )
    assert "AlO" not in reservation[
        "unscaled_o2_credit_mol_by_species"
    ]
    assert reservation["demanded_mol"] > reservation["available_mol"]
    assert reservation["gross_demanded_mol"] == pytest.approx(
        math.fsum(row["demanded_mol"] for row in reservation["consumers"]),
        rel=1e-12,
    )
    assert all(
        row["consumer"] != "overhead_bleed"
        for row in reservation["consumers"]
    )
    factor = reservation["f"]
    assert 0.0 < factor < 1.0
    assert set(reservation["scaled_species"]) == {
        "AlO", "CrO2", "CrO3", "Na2",
    }
    assert reservation["scaled_evaporation_species"] == ("CrO2", "CrO3")
    evap_demands = {
        row["species"]: row["demanded_mol"]
        for row in reservation["consumers"]
        if row["consumer"] == "oxidative_evaporation"
    }
    assert set(evap_demands) == {"CrO2", "CrO3"}
    assert evap_demands == pytest.approx(
        {"CrO2": 3.333e-9, "CrO3": 1.530e-9},
        rel=1e-12,
    )
    assert reservation[
        "evaporation_o2_credit_mol_by_species"
    ] == pytest.approx({"AlO": 0.343e-9}, rel=1e-12)
    assert _transition_o2_mol(
        by_name["evaporate_AlO"], "credits",
    ) == pytest.approx(0.343e-9, rel=1e-12)
    assert reservation[
        "condensation_o2_credit_mol_by_species"
    ]["CrO2"] == pytest.approx(3.333e-9, rel=1e-12)
    cr2_gross_demand = math.fsum(
        row["demanded_mol"]
        for row in reservation["consumers"]
        if row["species"] == "CrO2"
    )
    assert reservation["net_demanded_mol_by_species"]["CrO2"] == pytest.approx(
        cr2_gross_demand,
        rel=1e-12,
    )
    assert reservation["demanded_mol"] == pytest.approx(
        math.fsum(reservation["net_demanded_mol_by_species"].values()),
        rel=1e-12,
    )
    assert factor == pytest.approx(
        reservation["available_mol"] / reservation["demanded_mol"],
        rel=1e-12,
    )
    assert reservation[
        "submitted_evaporation_o2_debit_mol_by_species"
    ] == pytest.approx(
        {species: demand * factor for species, demand in evap_demands.items()},
        rel=1e-12,
    )
    assert _transition_o2_mol(
        by_name["evaporate_CrO2"], "debits",
    ) == pytest.approx(evap_demands["CrO2"] * factor, rel=1e-12)
    assert _transition_o2_mol(
        by_name["evaporate_CrO3"], "debits",
    ) == pytest.approx(evap_demands["CrO3"] * factor, rel=1e-12)

    for species, transition in (
        ("AlO", by_name["condense_AlO"]),
        ("Na2", by_name["condense_Na2"]),
    ):
        assert _transition_o2_mol(transition, "debits") == pytest.approx(
            reservation["submitted_o2_debit_mol_by_species"][species],
            rel=1e-12,
        )
        assert reservation[
            "submitted_o2_debit_mol_by_species"][species
        ] == pytest.approx(
            math.fsum(
                row["demanded_mol"] for row in reservation["consumers"]
                if row["species"] == species
                and row["consumer"] != "oxidative_evaporation"
            ) * factor,
            rel=1e-12,
        )
    assert reservation[
        "submitted_o2_debit_mol_by_species"]["Na2"] == pytest.approx(
            na2_demand_mol * factor,
            rel=1e-12,
        )

    scaled_transitions = (
        by_name["evaporate_AlO"],
        by_name["evaporate_CrO2"],
        by_name["evaporate_CrO3"],
        by_name["evaporate_Na2"],
        by_name["condense_AlO"],
        by_name["condense_CrO2"],
        by_name["condense_Na2"],
    )
    for transition in scaled_transitions:
        _assert_lot_flag(
            transition,
            code="overhead_o2_supply_limited",
            factor=factor,
        )
    flagged_transition_names = {
        transition.name
        for transition in transitions
        if any(
            flag.get("code") == "overhead_o2_supply_limited"
            for flag in _transition_flags(transition)
        )
    }
    assert flagged_transition_names == {
        transition.name for transition in scaled_transitions
    }
    assert "reservation_refreshed_unlisted_consumer" not in reservation
    assert not any(
        flag.get("code") == "reservation_refreshed_unlisted_consumer"
        for transition in transitions
        for flag in _transition_flags(transition)
    )
    assert sim.atom_ledger.mol_by_account(_OVERHEAD).get("O2", 0.0) >= 0.0


@pytest.mark.usefixtures("production_configured_condensation_route")
def test_scaled_evaporation_draws_allocate_last_ulp_without_negative_balance(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.melt.campaign = CampaignPhase.C2A
    sim.melt.campaign_hour = 3
    sim.melt.hour = 124

    # These O2 demands and A make separately rounded raw*f draws exceed A by
    # one ULP. Rates come from production stoichiometry; the final consumer
    # must use the live ledger balance immediately before its draw.
    target_available_mol = 7.1064211392e-7
    opening_o2_mol = float(
        sim.atom_ledger.mol_by_account(_OVERHEAD).get("O2", 0.0) or 0.0
    )
    exchange_mol = target_available_mol - opening_o2_mol
    sim.atom_ledger.load_external_mol(
        "reservoir.fo2_buffer",
        {"O2": exchange_mol},
        source="last-consumer rounding fixture",
        material_origin="reagent",
    )
    exchange = sim._dispatch_and_commit(
        ChemistryIntent.OXYGEN_RESERVOIR_EXCHANGE,
        control_inputs={"dn_to_headspace_mol": exchange_mol},
    )
    assert exchange.transition is not None
    # The oxygen headspace is one physically mixed pool across the batch;
    # retain the ledger's mixed-origin partial-withdrawal guard elsewhere.
    sim.atom_ledger.mark_amalgamated_pool(_OVERHEAD, ("O",))
    available_o2_mol = float(
        sim.atom_ledger.mol_by_account(_OVERHEAD)["O2"]
    )

    raw_draws_mol = {"CrO2": 1.00052e-6, "CrO3": 3.28e-10}
    oxygen_molar_mass = resolve_species_formula(
        "O2", sim.species_formula_registry,
    ).molar_mass_kg_per_mol()
    stoich_by_species = {
        species: sim._evaporation_stoich(
            species,
            sim.vapor_pressures["oxide_vapors"][species],
        )
        for species in raw_draws_mol
    }
    rates_kg_hr = {
        species: draw_mol * oxygen_molar_mass / abs(
            stoich_by_species[species]["O2_per_product_kg"]
        )
        for species, draw_mol in raw_draws_mol.items()
    }
    cr3_molar_mass = resolve_species_formula(
        "CrO3", sim.species_formula_registry,
    ).molar_mass_kg_per_mol()
    cr3_booking, cr3_kept_kg, _cr3_o2_left, _cr3_mass = _book(
        sim.species_formula_registry,
        "CrO3",
        pO2_Pa=50.0,
        p_local_pa=1.0e6,
        captured_mol=0.5 * rates_kg_hr["CrO3"] / cr3_molar_mass,
        oxygen_mol=0.0,
        surface="wall",
    )
    assert cr3_booking is not None
    cr3_raw_credit = cr3_booking["wall_oxygen_credit_mol"]
    assert cr3_raw_credit > 0.0
    cr3_raw_leg = dict(cr3_booking["reaction_legs"][0])
    route = CondensationRouteResult(
        wall_route_species_order=("CrO2", "CrO3"),
        remaining_by_species={
            "CrO2": rates_kg_hr["CrO2"],
            "CrO3": rates_kg_hr["CrO3"] - cr3_kept_kg,
        },
        wall_deposit_fraction_by_species={"CrO3": 1.0},
        wall_deposit_account_fractions_by_species={
            "CrO3": {WALL_DEPOSIT_ACCOUNT: 1.0},
        },
        wall_reaction_booking_by_species={"CrO3": cr3_booking},
    )
    monkeypatch.setattr(
        sim.condensation_model,
        "route",
        lambda _flux, _melt: route,
    )
    live_balance_before_final_draw = {}
    original_credit = sim._credit_evaporation_transition

    def record_live_balance(species, *args, **kwargs):
        if species == "CrO3":
            live_balance_before_final_draw[species] = float(
                sim.atom_ledger.mol_by_account(_OVERHEAD).get("O2", 0.0)
                or 0.0
            )
        return original_credit(species, *args, **kwargs)

    monkeypatch.setattr(
        sim, "_credit_evaporation_transition", record_live_balance,
    )

    demand_mol = math.fsum(raw_draws_mol.values())
    factor = available_o2_mol / demand_mol
    naive_draw_sum = math.fsum(
        draw * factor for draw in raw_draws_mol.values()
    )
    assert naive_draw_sum > available_o2_mol

    first_transition = len(sim.atom_ledger.transitions)
    sim._route_to_condensation(EvaporationFlux(
        species_kg_hr=rates_kg_hr,
    ))
    transitions = sim.atom_ledger.transitions[first_transition:]
    by_name = {transition.name: transition for transition in transitions}
    actual_draws = [
        _transition_o2_mol(by_name[f"evaporate_{species}"], "debits")
        for species in ("CrO2", "CrO3")
    ]
    final_available_mol = float(
        sim.atom_ledger.mol_by_account(_OVERHEAD).get("O2", 0.0) or 0.0
    )
    reserved_consumers = route.overhead_o2_reservation["consumers"]
    expected_final_draw = min(
        reserved_consumers[-1]["demanded_mol"] * factor,
        live_balance_before_final_draw["CrO3"],
    )

    assert route.overhead_o2_reservation["f"] == pytest.approx(
        factor, rel=1e-15,
    )
    actual_final_draw = actual_draws[-1]
    assert actual_final_draw <= expected_final_draw
    assert expected_final_draw - actual_final_draw <= math.ulp(
        expected_final_draw,
    )
    # The transition builder and source projection use equivalent but
    # differently ordered floating-point arithmetic; their O2 totals may
    # differ by one representable value while denoting the same draw.
    assert reserved_consumers[-1]["reserved_mol"] == pytest.approx(
        actual_final_draw, rel=0.0, abs=math.ulp(actual_final_draw),
    )
    assert route.overhead_o2_reservation[
        "submitted_evaporation_o2_debit_mol_by_species"
    ]["CrO3"] == pytest.approx(
        actual_final_draw, rel=0.0, abs=math.ulp(actual_final_draw),
    )
    committed_credit = _transition_o2_mol(
        by_name["condense_CrO3"], "credits",
    )
    scaled_cr3_leg = route.wall_reaction_booking_by_species[
        "CrO3"
    ]["reaction_legs"][0]
    cr3_extent = actual_draws[-1] / raw_draws_mol["CrO3"]
    assert scaled_cr3_leg["vapour_mol"] == pytest.approx(
        cr3_raw_leg["vapour_mol"] * cr3_extent, rel=1e-12,
    )
    assert scaled_cr3_leg["oxygen_credit_mol"] == pytest.approx(
        cr3_raw_leg["oxygen_credit_mol"] * cr3_extent, rel=1e-12,
    )
    assert committed_credit == pytest.approx(
        cr3_raw_credit * cr3_extent, rel=1e-12,
    )
    assert final_available_mol == pytest.approx(
        committed_credit, rel=1e-10, abs=1e-24,
    )
    assert abs(math.fsum(actual_draws) - available_o2_mol) <= math.ulp(
        available_o2_mol
    )


@pytest.mark.usefixtures("production_configured_condensation_route")
def test_live_o2_clamp_runs_for_nonfinal_evaporation_consumer(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.melt.campaign = CampaignPhase.C2A
    sim.melt.campaign_hour = 3
    sim.melt.hour = 124

    raw_draws_mol = {"CrO2": 1.00052e-6, "CrO3": 3.28e-10}
    oxygen_molar_mass = resolve_species_formula(
        "O2", sim.species_formula_registry,
    ).molar_mass_kg_per_mol()
    stoich_by_species = {
        species: sim._evaporation_stoich(
            species,
            sim.vapor_pressures["oxide_vapors"][species],
        )
        for species in raw_draws_mol
    }
    rates_kg_hr = {
        species: draw_mol * oxygen_molar_mass / abs(
            stoich_by_species[species]["O2_per_product_kg"]
        )
        for species, draw_mol in raw_draws_mol.items()
    }
    opening_o2_mol = float(
        sim.atom_ledger.mol_by_account(_OVERHEAD).get("O2", 0.0) or 0.0
    )
    # Keep the later TiO wall consumer supply-limited while leaving enough
    # live O2 for CrO3's scaled evaporation to clear its transition floor.
    available_o2_mol = 0.1
    assert opening_o2_mol < available_o2_mol
    sim.atom_ledger.load_external_mol(
        _OVERHEAD,
        {"O2": available_o2_mol - opening_o2_mol},
        source="nonfinal evaporation consumer regression",
        material_origin="reagent",
    )
    sim.atom_ledger.mark_amalgamated_pool(_OVERHEAD, ("O",))

    ti_booking, _ti_kept_kg, _ti_o2_left, _ti_molar_mass = _book(
        sim.species_formula_registry,
        "TiO",
        pO2_Pa=50.0,
        p_local_pa=1.0e6,
        captured_mol=1.0,
        oxygen_mol=10.0,
        surface="wall",
    )
    assert ti_booking is not None
    assert ti_booking["wall_oxygen_debit_mol"] > 0.0
    ti_condensed_mol = math.fsum(
        float(leg.get("vapour_mol") or 0.0)
        for leg in ti_booking["reaction_legs"]
    )
    ti_condensed_kg = ti_condensed_mol * resolve_species_formula(
        "TiO", sim.species_formula_registry,
    ).molar_mass_kg_per_mol()
    route = CondensationRouteResult(
        wall_route_species_order=("CrO2", "CrO3", "TiO"),
        remaining_by_species=dict(rates_kg_hr),
        wall_reaction_booking_by_species={"TiO": ti_booking},
    )
    original_reserve = CondensationRouteResult._reserve_overhead_oxygen
    stale_plan_used = False

    def stale_batch_plan(result, available_mol, **kwargs):
        nonlocal stale_plan_used
        if not stale_plan_used:
            stale_plan_used = True
            return original_reserve(result, available_mol + 1.0, **kwargs)
        return original_reserve(result, available_mol, **kwargs)

    monkeypatch.setattr(
        CondensationRouteResult,
        "_reserve_overhead_oxygen",
        stale_batch_plan,
    )
    monkeypatch.setattr(
        sim.condensation_model,
        "route",
        lambda _flux, _melt: route,
    )
    original_dispatch = sim._dispatch_only
    dispatch_outcomes = {}

    def capture_dispatch(intent, *, control_inputs, **dispatch_context):
        result = original_dispatch(
            intent,
            control_inputs=control_inputs,
            **dispatch_context,
        )
        if intent is ChemistryIntent.CONDENSATION_ROUTE:
            dispatch_outcomes[control_inputs["species"]] = result
        return result

    monkeypatch.setattr(sim, "_dispatch_only", capture_dispatch)
    live_before_cr3 = {}
    original_credit = sim._credit_evaporation_transition

    def record_cr3_balance(species, *args, **kwargs):
        if species == "CrO3":
            live_before_cr3[species] = float(
                sim.atom_ledger.mol_by_account(_OVERHEAD).get("O2", 0.0)
                or 0.0
            )
        return original_credit(species, *args, **kwargs)

    monkeypatch.setattr(
        sim, "_credit_evaporation_transition", record_cr3_balance,
    )
    transition_start = len(sim.atom_ledger.transitions)

    sim._route_to_condensation(EvaporationFlux(
        species_kg_hr=rates_kg_hr,
    ))
    sim.atom_ledger.load_external_mol(
        _OVERHEAD,
        {"TiO": ti_condensed_mol},
        source="nonfinal evaporation consumer regression",
        material_origin="reagent",
    )
    sim.atom_ledger.mark_amalgamated_pool(_OVERHEAD, ("Ti", "O"))
    sim._dispatch_condensation_route("TiO", ti_condensed_kg, {}, route)

    transitions = sim.atom_ledger.transitions[transition_start:]
    by_name = {transition.name: transition for transition in transitions}
    reservation = route.overhead_o2_reservation
    consumers = reservation["consumers"]
    assert consumers[-1]["species"] == "TiO"
    assert consumers[-1]["consumer"] != "oxidative_evaporation"
    assert "evaporate_CrO3" in by_name
    assert "condense_TiO" in by_name, (
        (
            dispatch_outcomes.get("TiO").status
            if dispatch_outcomes.get("TiO") is not None else None,
            getattr(
                getattr(dispatch_outcomes.get("TiO"), "transition", None),
                "name",
                None,
            ),
            {
                key: dispatch_outcomes["TiO"].diagnostic.get(key)
                for key in (
                    "reason",
                    "reason_skipped",
                    "credited_condensed_kg",
                    "wall_reaction_booking",
                    "flags",
                )
            } if dispatch_outcomes.get("TiO") is not None else None,
        ),
        route.overhead_o2_reservation,
        sim.atom_ledger.mol_by_account(_OVERHEAD).get("O2", 0.0),
    )
    actual_cr3_draw = _transition_o2_mol(
        by_name["evaporate_CrO3"], "debits",
    )
    actual_tio_draw = _transition_o2_mol(by_name["condense_TiO"], "debits")
    assert live_before_cr3["CrO3"] > 0.0
    assert 0.0 < actual_cr3_draw < live_before_cr3["CrO3"]
    assert actual_tio_draw > 0.0
    cr3_consumer = next(
        row for row in consumers
        if row["consumer"] == "oxidative_evaporation"
        and row["species"] == "CrO3"
    )
    assert cr3_consumer["reserved_mol"] == actual_cr3_draw
    assert reservation[
        "submitted_evaporation_o2_debit_mol_by_species"
    ]["CrO3"] == actual_cr3_draw
    assert reservation[
        "submitted_o2_debit_mol_by_species"
    ]["TiO"] == actual_tio_draw
    assert any(
        flag.get("code") == "overhead_o2_supply_limited"
        for flag in _transition_flags(by_name["condense_TiO"])
    )
    committed_o2_debits = math.fsum(
        _transition_o2_mol(transition, "debits")
        for transition in transitions
    )
    assert committed_o2_debits <= available_o2_mol
    assert sim.atom_ledger.mol_by_account(_OVERHEAD).get("O2", 0.0) >= 0.0
