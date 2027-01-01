from __future__ import annotations

import json
import math
import threading
from types import SimpleNamespace

import pytest

from simulator.accounting.exceptions import (
    AccountingError,
    OriginUnresolvedError,
    OverdraftError,
)
from simulator.accounting.ledger import (
    AccountPolicy,
    AtomLedger,
    KNOWN_LEDGER_ACCOUNTS,
    LedgerTransition,
    _apply_lot,
)
from simulator.accounting.ledger_api import LEDGER_SCHEMA_VERSION, LedgerAPI
from simulator.accounting.formulas import resolve_species_formula
from simulator.accounting.lots import MaterialLot
from simulator.accounting.queries import AccountingQueries
from simulator.account_ids import CONDENSATION_RETAINED_HOLDUP_ACCOUNT


def test_terminal_rump_class_projection_preserves_numeric_pin():
    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.cleaned_melt", {"SiO2": 2.0, "CaO": 1.0},
        material_origin="feedstock",
    )
    classes = AccountingQueries(SimpleNamespace(atom_ledger=ledger)).terminal_rump_by_class()
    # Pre-consolidation output at 8e9bd1c9f; taxonomy edits must preserve
    # the existing major-oxide projections bit for bit.
    assert {key: value.hex() for key, value in classes.items()} == {
        "refractory_oxides": "0x1.cb61fe21d96eap-5",
        "silicate_residual": "0x1.ec332f01754b0p-4",
        "unextracted_metals": "0x0.0p+0",
        "other": "0x0.0p+0",
    }


@pytest.mark.parametrize("species", ["Y2O3", "Sc2O3", "ZrO2", "HfO2", "ThO2", "UO2"])
@pytest.mark.parametrize("account", ["process.cleaned_melt", "terminal.slag"])
def test_terminal_rump_classifies_refractory_trace_oxides(species, account):
    ledger = AtomLedger()
    ledger.load_external_mol(account, {species: 1.0}, material_origin="feedstock")
    before = ledger.close_report()
    classes = AccountingQueries(SimpleNamespace(atom_ledger=ledger)).terminal_rump_by_class()
    assert classes == {
        "refractory_oxides": ledger.projected_total_kg_by_account(account),
        "silicate_residual": 0.0,
        "unextracted_metals": 0.0,
        "other": 0.0,
    }
    assert ledger.close_report() == before


def _api() -> LedgerAPI:
    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"SiO2": 2.0, "CaO": 1.0}, material_origin="feedstock")
    ledger.load_external_mol("process.metal_phase_float_layer", {"Al": 4.0}, material_origin="feedstock")
    ledger.load_external_mol("process.metal_phase_bottom_pool", {"Fe": 5.0}, material_origin="feedstock")
    ledger.load_external_mol("terminal.oxygen_melt_offgas_stored", {"O2": 6.0}, material_origin="feedstock")
    ledger.load_external_mol("terminal.oxygen_melt_offgas_captured", {"O2": 7.0}, material_origin="feedstock")
    ledger.load_external_mol("terminal.oxygen_melt_offgas_vented_to_vacuum", {"O2": 8.0}, material_origin="feedstock")
    ledger.set_account_policy(
        "reservoir.fo2_buffer",
        AccountPolicy.reservoir("reservoir.fo2_buffer"),
    )
    terminal_rump_kg = ledger.project_account_kg("process.cleaned_melt")
    sim = SimpleNamespace(
        atom_ledger=ledger,
        train=SimpleNamespace(stages=[]),
        _unspent_additive_reagents_kg=lambda: {},
        _terminal_rump_by_species=lambda: dict(terminal_rump_kg),
        _terminal_rump_by_class=lambda: {
            "refractory_oxides": 0.0,
            "silicate_residual": sum(terminal_rump_kg.values()),
            "unextracted_metals": 0.0,
            "other": 0.0,
        },
    )
    return LedgerAPI(sim)


def test_initial_balance_preserves_positive_sub_tolerance_mass():
    ledger = AtomLedger(initial_balances={"initial": {"Si": 3e-13}})

    assert ledger.project_account_kg("initial") == {"Si": pytest.approx(3e-13)}


def test_initial_balance_clips_negative_tolerance_dust_to_zero():
    ledger = AtomLedger(initial_balances={"initial": {"Si": -5e-13}})

    assert ledger.kg_by_account("initial").get("Si", 0.0) == 0.0


def test_initial_balance_refuses_negative_mass_below_tolerance():
    with pytest.raises(AccountingError):
        AtomLedger(initial_balances={"initial": {"Si": -2e-12}})


def test_unauthorized_subtolerance_overdraw_moves_only_available_stock():
    ledger = AtomLedger()
    account = "process.raw_feedstock"
    sodium_mass = resolve_species_formula("Na", ledger.registry).molar_mass_kg_per_mol()
    ledger.load_external_mol(
        account,
        {"Na": 1.0},
        source="one-mol stock",
        material_origin="feedstock",
    )

    # Premise: normal accounts may not carry negative stock. Algebra: the
    # requested 1 + 1e-14 mol is within the full-stock kg/molar-mass identity
    # tolerance, so the canonical debit and matching credit are exactly the
    # stored 1 mol. Units are mol Na and kg Na. Limit: larger excesses still
    # raise OverdraftError.
    applied = ledger.move(
        "subtolerance_overdraw_is_full_stock",
        account,
        "terminal.offgas",
        {"Na": (1.0 + 1.0e-14) * sodium_mass},
    )

    assert applied.debits[0].species_moles_for(ledger.registry)["Na"] == 1.0
    assert "Na" not in ledger.mol_by_account(account)
    assert ledger.mol_by_account("terminal.offgas")["Na"] == 1.0


def test_near_full_debit_retains_unmatched_species_residue():
    species = "SiO"
    formula = resolve_species_formula(species, None)
    stock_mol = 1.0
    debit_mol = stock_mol - 2.0e-14
    balances = {"pool": {species: stock_mol}}

    # Premise: a debit leaves a positive 2e-14 mol species remainder, inside
    # the old 5e-14 relative prune band. Algebra: stock = debit + remainder;
    # retaining both sides preserves the counterpart transition exactly.
    # Units are mol SiO. Limit: the test is a near-full debit, not an overdraft.
    _apply_lot(
        balances,
        MaterialLot(
            "pool",
            {species: debit_mol * formula.molar_mass_kg_per_mol()},
        ),
        sign=-1.0,
        tolerance_kg=1.0e-12,
        registry=None,
    )

    residue_mol = balances["pool"][species]
    assert residue_mol > 0.0
    assert residue_mol == pytest.approx(stock_mol - debit_mol, abs=1.0e-15)
    assert debit_mol + residue_mol == pytest.approx(stock_mol, abs=1.0e-15)


def test_full_stock_identity_move_uses_canonical_stored_moles():
    ledger = AtomLedger()
    account = "process.overhead_gas"
    species = "SiO"
    formula = resolve_species_formula(species, ledger.registry)
    ledger.load_external_mol(
        account, {species: 0.75}, source="full-drain feedstock",
        material_origin="feedstock",
    )
    ledger.load_external_mol(
        account, {species: 0.25}, source="full-drain reagent",
        material_origin="reagent",
    )
    stock_mol = ledger.physical_mol_by_account(account)[species]
    stock_kg = ledger.kg_by_account(account)[species]

    ledger.move(
        "full_overhead_sio_drain", account, "terminal.offgas",
        {species: stock_kg},
    )

    # Premise: the requested mass is the stored full stock; recomputing kg/M
    # can differ from stored mol by one rounding step. Algebra: both identity
    # lots must carry exactly stock_mol, so the source remainder is 0 mol SiO.
    # Units are mol SiO. Limit: a request more than four kg ULPs below stock
    # follows the partial-debit path and keeps its remainder.
    assert ledger.physical_mol_by_account(account).get(species, 0.0) == 0.0
    assert species not in ledger._species_origin_shares.get(account, {}).get("O", {})
    moved_mol = ledger.physical_mol_by_account("terminal.offgas")[species]
    assert moved_mol == stock_mol
    assert moved_mol * formula.molar_mass_kg_per_mol() == pytest.approx(
        stock_kg, rel=0.0, abs=1.0e-17
    )


def test_full_raw_feedstock_na_move_does_not_leave_unattributed_float_dust():
    ledger = AtomLedger()
    source = "process.raw_feedstock"
    ledger.load_external_mol(
        source, {"Na": 1.0}, source="raw sodium full-drain fixture",
        material_origin="feedstock",
    )
    stock_kg = ledger.kg_by_account(source)["Na"]

    ledger.move(
        "full_raw_sodium_transfer", source, "terminal.offgas",
        {"Na": stock_kg},
    )

    # Premise: this identity transfer requests the source's entire stored Na
    # mass. Algebra carries the canonical 1 mol Na through both lots, leaving
    # exactly 0 mol in raw feedstock and no origin-unattributed remainder.
    # Units are mol Na. Limit: partial requests retain their residual origins.
    assert ledger.physical_mol_by_account(source).get("Na", 0.0) == 0.0
    assert ledger.origin_atom_moles_by_account().get(source, {}).get(
        "Na", {}
    ) == {}
    assert ledger.unresolved_origin_atom_moles_by_account().get(
        source, {}
    ).get("Na", 0.0) == 0.0
    assert ledger.physical_mol_by_account("terminal.offgas")["Na"] == 1.0


def test_near_full_mixed_overhead_sio_debit_keeps_species_origin_shares():
    ledger = AtomLedger()
    account = "process.overhead_gas"
    species = "SiO"
    formula = resolve_species_formula(species, ledger.registry)
    stock_mol = 1.0
    debit_mol = stock_mol - 2.0e-14
    fractions = {"feedstock": 0.75, "reagent": 0.25}
    for origin, fraction in fractions.items():
        ledger.load_external_mol(
            account, {species: stock_mol * fraction},
            source=f"partial SiO {origin}", material_origin=origin,
        )

    ledger.move(
        "partial_overhead_sio_debit", account, "terminal.offgas",
        {species: debit_mol * formula.molar_mass_kg_per_mol()},
    )

    # physical_mol_by_account applies the outward reporting cutoff; the raw
    # canonical balance is the value that must retain this sub-floor remainder.
    remaining_mol = ledger.mol_by_account(account)[species]
    book = ledger._species_origin_shares[account]["O"][species]
    # Premise: a debit leaves a well-mixed composition unchanged. The 2e-14
    # mol remainder retains its input 75:25 shares. Units are dimensionless
    # fractions; physical origin amounts are projected from share × stock.
    assert remaining_mol > 0.0
    assert book["feedstock"] == pytest.approx(fractions["feedstock"], rel=0.0, abs=1e-15)
    assert book["reagent"] == pytest.approx(fractions["reagent"], rel=0.0, abs=1e-15)
    assert book.get("unresolved", 0.0) == 0.0


def test_small_overhead_o2_debit_closes_against_large_mixed_stock():
    ledger = AtomLedger()
    account = "process.overhead_gas"
    species = "O2"
    formula = resolve_species_formula(species, ledger.registry)
    stock_by_origin_mol = {"feedstock": 5_000.0, "reagent": 5_000.0}
    for origin, stock_mol in stock_by_origin_mol.items():
        ledger.load_external_mol(
            account,
            {species: stock_mol},
            source=f"large O2 reservoir {origin}",
            material_origin=origin,
        )

    debit_mol = 7.73509693387e-7
    ledger.move(
        "small_mixed_o2_partial_debit",
        account,
        "terminal.offgas",
        {species: debit_mol * formula.molar_mass_kg_per_mol()},
    )

    debit = ledger.transitions[-1].debits[0]
    physical_o_atoms = debit.atom_moles_for(ledger.registry)["O"]
    origin_o_atoms = debit.origin_atom_moles
    tracked_o_atoms = math.fsum(
        origin_o_atoms[origin]["O"]
        for origin in ("feedstock", "reagent")
    )
    # Premise: a small partial draw from a large well-mixed O2 tank removes
    # each input origin in its 1:1 share. Algebra closes the directly allocated
    # origin withdrawals to the transition's O atoms; subtracting a rounded
    # remainder from a 10,000 mol stock could lose low bits of this 7.7e-7 mol
    # debit. Units are mol O-atoms. Limit: the 5e-14 relative gate applies to
    # this transition, with no absolute floor.
    assert tracked_o_atoms == pytest.approx(
        physical_o_atoms, rel=5.0e-14, abs=0.0
    )
    assert origin_o_atoms["feedstock"]["O"] == pytest.approx(
        physical_o_atoms / 2.0, rel=5.0e-14, abs=0.0
    )
    assert origin_o_atoms["reagent"]["O"] == pytest.approx(
        physical_o_atoms / 2.0, rel=5.0e-14, abs=0.0
    )
    remaining = ledger._species_origin_shares[account]["O"][species]
    assert remaining["feedstock"] == pytest.approx(0.5, rel=0.0, abs=1e-15)
    assert remaining["reagent"] == pytest.approx(0.5, rel=0.0, abs=1e-15)


def test_partial_mixed_overhead_sio_debit_uses_species_origins():
    ledger = AtomLedger()
    account = "process.overhead_gas"
    species = "SiO"
    formula = resolve_species_formula(species, ledger.registry)
    for origin in ("feedstock", "reagent"):
        ledger.load_external_mol(
            account,
            {species: 1.0},
            source=f"overhead SiO {origin}",
            material_origin=origin,
        )

    ledger.move(
        "partial_mixed_overhead_sio_debit",
        account,
        "terminal.offgas",
        {species: 0.5 * formula.molar_mass_kg_per_mol()},
    )

    debit = ledger.transitions[-1].debits[0]
    # Premise: overhead SiO is one species pool with 1 mol of each input
    # origin. Algebra draws 0.5 mol SiO * 1 Si/SiO = 0.5 mol Si-atoms, split
    # 0.25 mol per origin; units are mol atoms. Limit: this is a well-mixed
    # species draw and does not model spatially selective wall capture.
    assert debit.origin_atom_moles["feedstock"]["Si"] == pytest.approx(
        0.25, rel=5.0e-14, abs=0.0
    )
    assert debit.origin_atom_moles["reagent"]["Si"] == pytest.approx(
        0.25, rel=5.0e-14, abs=0.0
    )


def test_small_cleaned_melt_debit_maps_shuttle_origins_without_cancellation():
    ledger = AtomLedger()
    account = "process.cleaned_melt"
    oxide = "Na2O"
    parent_mol_by_origin = {"feedstock": 5_000.0, "reagent": 5_000.0}
    for origin, parent_mol in parent_mol_by_origin.items():
        ledger.load_external_mol(
            account,
            {oxide: parent_mol},
            source=f"large Na2O parent {origin}",
            material_origin=origin,
        )

    # INPUTS: each source contributes 5,000 mol Na2O. The small draw is the
    # RH03 runner's diagnosed 7.73509693387e-7 mol parent amount.
    parent_draw_mol = 7.73509693387e-7
    na_mol = 2.0 * parent_draw_mol
    o2_mol = 0.5 * parent_draw_mol
    transition = LedgerTransition(
        name="small_shuttle_sodium_evaporation",
        debits=(ledger.debit_mol(account, {oxide: parent_draw_mol}),),
        credits=(
            ledger.credit_mol(
                "process.overhead_gas",
                # 1 Na2O molecule yields 1 Na2 molecule and 1/2 O2 molecule;
                # Na2's atom count supplies the 2W Na atoms. Using 2W here
                # would double the molecule count and break Na conservation.
                {"Na2": parent_draw_mol, "O2": o2_mol},
                meta={
                    "origin_credit_sources": {
                        "process.overhead_gas": {
                            "Na2": {
                                "Na": [{
                                    "account": account,
                                    "species": oxide,
                                    "mol_atoms": na_mol,
                                }]
                            },
                            "O2": {
                                "O": [{
                                    "account": account,
                                    "species": oxide,
                                    "mol_atoms": parent_draw_mol,
                                }]
                            },
                        }
                    }
                },
            ),
        ),
    )

    applied = ledger.apply(transition)
    debit_origins = applied.debits[0].origin_atom_moles
    credits = applied.credits[0]
    # Premise: cleaned_melt is a well-mixed element pool and the Na2O debit is
    # split 1:1 by the supplied INPUTS. Algebra directly allocates W*I_i/sum(I)
    # for Na (2W mol-atoms) and O (W mol-atoms); products inherit those same
    # parent-species shares. Units are mol element-atoms. Limit: only this
    # well-mixed account is covered; local melt zoning is not modelled.
    for element, amount in (("Na", na_mol), ("O", parent_draw_mol)):
        for origin in ("feedstock", "reagent"):
            assert debit_origins[origin][element] == pytest.approx(
                amount / 2.0, rel=5.0e-14, abs=0.0
            )
    for species, element, amount in (
        ("Na2", "Na", na_mol),
        ("O2", "O", parent_draw_mol),
    ):
        for origin in ("feedstock", "reagent"):
            assert credits.origin_atom_moles[origin][element] == pytest.approx(
                amount / 2.0, rel=5.0e-14, abs=0.0
            ), species


def test_cleaned_melt_share_vector_survives_small_debit():
    ledger = AtomLedger()
    account = "process.cleaned_melt"
    species = "MgO"
    loaded = math.fsum((8_000.0, 2_000.0, 1.0 / 3.0))
    physical_before = math.nextafter(loaded, math.inf)
    ledger.load_external_mol(
        account,
        {species: physical_before},
        source="one-ulp mixed-origin cleaned melt fixture",
        material_origin="feedstock",
    )
    shares = {
        "feedstock": 8_000.0 / loaded,
        "reagent": 2_000.0 / loaded,
        "unresolved": (1.0 / 3.0) / loaded,
    }
    ledger._origin_shares[account]["O"] = shares

    # Premise: only composition is stored for the well-mixed melt pool.
    # Algebra: each origin amount is share × physical O stock; a debit reads
    # debit × share and leaves the shares unchanged. Units are mol O-atoms and
    # dimensionless fractions. Limit: there is no separately rounded book to
    # re-anchor after this one-ULP stock/input difference.
    assert math.fsum(shares.values()) == pytest.approx(
        1.0, rel=0.0, abs=4 * math.ulp(1.0)
    )
    ledger.move(
        "small_debit_after_cleaned_melt_scale",
        account,
        "terminal.offgas",
        {species: 1.0e-3 * resolve_species_formula(
            species, ledger.registry
        ).molar_mass_kg_per_mol()},
    )

    physical_after = ledger.mol_by_account(account)[species]
    projected = ledger.origin_atom_moles_by_account()[account]["O"]
    unresolved = ledger.unresolved_origin_atom_moles_by_account()[account]["O"]
    tracked_after = math.fsum((*projected.values(), unresolved))
    assert tracked_after == pytest.approx(physical_after, rel=5.0e-14, abs=0.0)
    assert ledger._origin_shares[account]["O"] == shares
    assert projected["feedstock"] > 0.0
    assert projected["reagent"] > 0.0
    assert unresolved > 0.0


def test_cleaned_melt_element_share_debit_spans_mixed_species():
    ledger = AtomLedger()
    account = "process.cleaned_melt"
    ledger.load_external_mol(
        account, {"MgO": 1.0}, source="feedstock MgO", material_origin="feedstock"
    )
    ledger.load_external_mol(
        account, {"FeO": 1.0}, source="reagent FeO", material_origin="reagent"
    )
    debit_mol = {"MgO": 0.25, "FeO": 0.25}
    source_rows = {
        species: {
            element: [{
                "account": account,
                "species": species,
                "mol_atoms": amount * float(
                    resolve_species_formula(species, ledger.registry).elements[element]
                ),
            }]
            for element in resolve_species_formula(
                species, ledger.registry
            ).elements
        }
        for species, amount in debit_mol.items()
    }
    credit = ledger.credit_mol(
        "terminal.offgas",
        debit_mol,
        meta={"origin_credit_sources": {"terminal.offgas": source_rows}},
    )
    transition = ledger.apply(LedgerTransition(
        name="mixed_species_cleaned_melt_share_debit",
        debits=(ledger.debit_mol(account, debit_mol),),
        credits=(credit,),
    ))

    # Premise: cleaned melt has one well-mixed O share vector per element,
    # even when MgO and FeO are both debited. Algebra: the 0.25 mol O from
    # each species totals 0.5 mol O, split by the loaded 1:1 O-origin share;
    # Mg and Fe retain their own account-element shares. Units are mol atoms.
    # Limit: local melt zoning is not modelled; it would require another pool.
    assert transition.debits[0].origin_atom_moles["feedstock"]["O"] == pytest.approx(
        0.25, rel=0.0, abs=1.0e-15
    )
    assert transition.debits[0].origin_atom_moles["reagent"]["O"] == pytest.approx(
        0.25, rel=0.0, abs=1.0e-15
    )
    assert transition.credits[0].origin_atom_moles["feedstock"]["O"] == pytest.approx(
        0.25, rel=0.0, abs=1.0e-15
    )
    assert transition.credits[0].origin_atom_moles["reagent"]["O"] == pytest.approx(
        0.25, rel=0.0, abs=1.0e-15
    )
    assert transition.credits[0].attribution_method_by_element["O"] == "tracked"


def test_near_full_single_origin_account_debit_keeps_physical_cr_dust():
    ledger = AtomLedger()
    account = "process.overhead_gas"
    species = "CrO3"
    ledger.load_external_mol(
        account,
        {species: 1.0},
        source="feedstock chromia vapor",
        material_origin="feedstock",
    )
    # Premise: composition is independent of stock magnitude. Algebra: a
    # partial debit leaves the feedstock share at 1, and the public amount is
    # share × (1 - debit) mol Cr. Leave 2e-14 mol CrO3, outside the four
    # kg-ULP full-drain identity where a one-ULP remainder vanishes.
    projected_mol = 1.0 - 2.0e-14
    ledger.apply(LedgerTransition(
        name="near_full_overhead_cr_debit",
        debits=(ledger.debit_mol(account, {species: projected_mol}),),
        credits=(ledger.credit_mol("terminal.offgas", {species: projected_mol}),),
    ))

    physical_remaining = ledger.mol_by_account(account)[species]
    feedstock_remaining = ledger.origin_atom_moles_by_account()[account][
        "Cr"
    ]["feedstock"]
    expected_remaining = 1.0 - projected_mol
    assert expected_remaining > 0.0
    assert physical_remaining == pytest.approx(expected_remaining, rel=0.0, abs=0.0)
    assert ledger._species_origin_shares[account]["Cr"][species] == {
        "feedstock": 1.0
    }
    assert feedstock_remaining == pytest.approx(expected_remaining, rel=0.0, abs=0.0)


def test_unresolved_cro3_drain_does_not_recover_cr_from_reagent_cro():
    ledger = AtomLedger()
    account = "process.overhead_gas"
    main_cr_mol = 1.0e6
    dust_cr_mol = 5.0e-11
    # INPUTS contain unresolved CrO3 and reagent CrO. Their account-level Cr
    # total rounds at the CrO3 scale, but a CrO3 debit must only sample its own
    # species book; the tiny CrO's reagent Cr remains in place. Units are mol.
    # initial_balances is kg, so convert the 1e6 mol fixture through the
    # canonical CrO3 registry mass before constructing the ledger.
    ledger = AtomLedger(initial_balances={account: {
        "CrO3": main_cr_mol
        * resolve_species_formula("CrO3").molar_mass_kg_per_mol(),
    }})
    ledger.load_external_mol(
        account,
        {"CrO": dust_cr_mol},
        source="reagent CrO vapor dust",
        material_origin="reagent",
    )
    ledger.apply(LedgerTransition(
        name="condense_Cr",
        debits=(ledger.debit_mol(account, {"CrO3": main_cr_mol}),),
        credits=(ledger.credit_mol("terminal.offgas", {"CrO3": main_cr_mol}),),
    ))

    remaining = ledger.mol_by_account()[account]
    # Premise: account-level fsum loses 5e-11 mol Cr beside 1e6 mol CrO3.
    # Algebra is species-local, so draining CrO3 leaves the reagent CrO book
    # at its loaded 5e-11 mol Cr. Units are mol Cr atoms. Limit: this asserts
    # species separation, not a recovery rule for unresolved CrO3.
    assert remaining == {"CrO": pytest.approx(dust_cr_mol)}
    assert "CrO3" not in ledger._species_origin_shares[account]["Cr"]
    assert ledger._species_origin_shares[account]["Cr"]["CrO"] == {
        "reagent": 1.0
    }


def test_credit_merge_uses_surviving_species_stock_after_sibling_drain():
    ledger = AtomLedger()
    account = "process.overhead_gas"
    cro3_mass = resolve_species_formula(
        "CrO3", ledger.registry
    ).molar_mass_kg_per_mol()
    ledger.load_external_mol(
        account, {"CrO3": 1.0e6}, source="feedstock CrO3",
        material_origin="feedstock",
    )
    ledger.load_external_mol(
        account, {"CrO": 5.0e-11}, source="feedstock CrO",
        material_origin="feedstock",
    )
    ledger.move(
        "drain_sibling_cro3", account, "terminal.offgas",
        {"CrO3": 1.0e6 * cro3_mass},
    )
    ledger.load_external_mol(
        account, {"CrO": 1.0e-11}, source="reagent CrO",
        material_origin="reagent",
    )

    # Premise: the CrO species physically holds 5e-11 mol feedstock Cr before
    # the 1e-11 mol reagent credit; the 1e6 mol CrO3 sibling is already gone.
    # Algebra weights shares by that pre-credit species stock, so origins are
    # 5e-11 and 1e-11 mol Cr (and O). Units are mol atoms. Limit: the gas
    # species are separate pools; no account-wide sibling recovery is used.
    origins = ledger.origin_atom_moles_by_account()[account]
    for element in ("Cr", "O"):
        assert origins[element]["feedstock"] == pytest.approx(
            5.0e-11, rel=1.0e-14, abs=0.0
        )
        assert origins[element]["reagent"] == pytest.approx(
            1.0e-11, rel=1.0e-14, abs=0.0
        )


def test_large_credit_preserves_small_existing_origin_share():
    ledger = AtomLedger()
    account = "process.overhead_gas"
    ledger.load_external_mol(
        account, {"Na": 1.0}, source="feedstock Na",
        material_origin="feedstock",
    )
    ledger.load_external_mol(
        account, {"Na": 1.0e16}, source="reagent Na",
        material_origin="reagent",
    )

    # Premise: the first 1 mol remains the species' stock immediately before
    # a 1e16 mol reagent credit. Algebra gives feedstock share
    # 1/(1 + 1e16), rounded to 1e-16. Units are a dimensionless share; limit:
    # the readout's atom amount is necessarily rounded at the 1e16 mol scale.
    assert ledger._species_origin_shares[account]["Na"]["Na"][
        "feedstock"
    ] == pytest.approx(1.0e-16, rel=1.0e-15, abs=0.0)


def test_cr_o3_and_cro_species_keep_independent_origin_books():
    ledger = AtomLedger()
    account = "process.overhead_gas"
    ledger.load_external_mol(
        account, {"CrO3": 1.0}, source="feedstock CrO3", material_origin="feedstock"
    )
    ledger.load_external_mol(
        account, {"CrO": 1.0}, source="reagent CrO", material_origin="reagent"
    )

    ledger.move(
        "drain_feedstock_cro3", account, "terminal.offgas",
        {"CrO3": resolve_species_formula("CrO3", ledger.registry).molar_mass_kg_per_mol()},
    )

    books = ledger._species_origin_shares[account]["Cr"]
    assert books["CrO"]["reagent"] == pytest.approx(1.0, rel=0.0, abs=0.0)
    assert "CrO3" not in books


@pytest.mark.parametrize(
    ("species", "sibling_species", "element"),
    [("K", "K2", "K"), ("Mg", "Mg2", "Mg")],
)
def test_mixed_overhead_cation_debit_uses_only_its_species_book(
    species, sibling_species, element
):
    ledger = AtomLedger()
    account = "process.overhead_gas"
    ledger.load_external_mol(
        account,
        {species: 1.0},
        source=f"feedstock {species} vapor",
        material_origin="feedstock",
    )
    ledger.load_external_mol(
        account,
        {sibling_species: 1.0},
        source=f"reagent {sibling_species} vapor",
        material_origin="reagent",
    )
    formula = resolve_species_formula(species, ledger.registry)
    debit_mol = 0.5
    transition = ledger.move(
        f"partial_{species}_vapor_debit",
        account,
        "terminal.offgas",
        {
            species: debit_mol * formula.molar_mass_kg_per_mol(),
        },
    )

    # Premise: the account contains two vapour species of one cation with
    # different origins. Algebra debits 0.5 mol of only the named species,
    # which carries 0.5 mol of that element from its feedstock origin; the
    # sibling's reagent atoms remain untouched. Units are mol element-atoms.
    # Limit: each gas species is its own pool; only cleaned melt and the FO2
    # buffer use account-level pool-ratio attribution.
    debit = transition.debits[0]
    assert debit.attribution_method_by_element[element] == "tracked"
    assert debit.origin_atom_moles["feedstock"][element] == pytest.approx(
        0.5, rel=0.0, abs=0.0
    )
    assert debit.origin_atom_moles.get("reagent", {}).get(element, 0.0) == 0.0
    assert ledger._species_origin_shares[account][element][sibling_species][
        "reagent"
    ] == pytest.approx(
        1.0,
        rel=0.0,
        abs=0.0,
    )


@pytest.mark.parametrize("reverse_order", [False, True], ids=["cro3-first", "cro-first"])
def test_same_transition_cr_species_debit_order_preserves_origins(reverse_order):
    ledger = AtomLedger()
    account = "process.overhead_gas"
    stock = {"CrO3": 1.0e6, "CrO": 5.0e-11}
    ledger.load_external_mol(
        account, {"CrO3": stock["CrO3"]}, source="feedstock CrO3", material_origin="feedstock"
    )
    ledger.load_external_mol(
        account, {"CrO": stock["CrO"]}, source="feedstock CrO", material_origin="feedstock"
    )
    debit = {"CrO3": stock["CrO3"], "CrO": 2.0e-11}
    if reverse_order:
        debit = dict(reversed(tuple(debit.items())))
    credit = ledger.credit_mol("terminal.offgas", debit)
    ledger.apply(LedgerTransition(
        name="same_transition_species_order",
        debits=(ledger.debit_mol(account, debit),),
        credits=(credit,),
    ))

    # Premise: species are separate origin pools even when one transition
    # debits both. Algebra removes 1e6 mol CrO3 from feedstock and 2e-11 mol
    # from the 5e-11 mol feedstock CrO pool; both insertion orders leave 3e-11
    # mol feedstock Cr. Units are mol Cr atoms; limits are these species-local
    # booked debits, not an account-wide pooled withdrawal.
    assert ledger._species_origin_shares[account]["Cr"]["CrO"] == {
        "feedstock": pytest.approx(1.0, rel=0.0, abs=0.0)
    }
    assert ledger.mol_by_account(account)["CrO"] == pytest.approx(
        3.0e-11, rel=0.0, abs=5.0e-27
    )


def test_near_full_mixed_overhead_na2_debit_keeps_origin_shares_in_species_book():
    ledger = AtomLedger()
    account = "process.overhead_gas"
    species = "Na2"
    formula = resolve_species_formula(species, ledger.registry)
    stock_mol = 1.0
    debit_mol = stock_mol - 2.0e-14
    fractions = {"feedstock": 0.75, "reagent": 0.25}
    for origin, fraction in fractions.items():
        ledger.load_external_mol(
            account,
            {species: stock_mol * fraction},
            source=f"partial Na2 {origin}",
            material_origin=origin,
        )

    ledger.move(
        "partial_overhead_na2_debit",
        account,
        "terminal.offgas",
        {species: debit_mol * formula.molar_mass_kg_per_mol()},
    )

    # physical_mol_by_account applies the outward reporting cutoff; the raw
    # canonical balance is the value that must retain this sub-floor remainder.
    remaining_mol = ledger.mol_by_account(account)[species]
    book = ledger._species_origin_shares[account]["Na"][species]
    # Premise: Na2's origin composition is stored in dimensionless shares.
    # Algebra leaves those shares unchanged for a partial debit; atom amounts
    # are derived later from species stock × formula coefficient × share.
    # Limit: a full drain removes the species book.
    assert remaining_mol > 0.0
    assert book["feedstock"] == pytest.approx(fractions["feedstock"], rel=0.0, abs=1e-15)
    assert book["reagent"] == pytest.approx(fractions["reagent"], rel=0.0, abs=1e-15)
    assert book.get("unresolved", 0.0) == 0.0


def test_near_full_mixed_overhead_atomic_na_debit_keeps_origin_shares():
    ledger = AtomLedger()
    account = "process.overhead_gas"
    species = "Na"
    formula = resolve_species_formula(species, ledger.registry)
    input_shares = {"feedstock": 0.75, "reagent": 0.25}
    stock_mol = 1.0
    requested_debit_mol = stock_mol - 2.0e-14
    for origin, share in input_shares.items():
        ledger.load_external_mol(
            account,
            {species: stock_mol * share},
            source=f"partial Na {origin}",
            material_origin=origin,
        )

    ledger.move(
        "partial_overhead_atomic_na_debit",
        account,
        "terminal.offgas",
        {
            species: requested_debit_mol
            * formula.molar_mass_kg_per_mol()
        },
    )

    # physical_mol_by_account applies the outward reporting cutoff; the raw
    # canonical balance is the value that must retain this sub-floor remainder.
    remaining_mol = ledger.mol_by_account(account)[species]
    book = ledger._species_origin_shares[account]["Na"][species]
    # Premise: a near-full partial Na draw leaves a positive species stock.
    # Algebra computes that remainder before subtracting the pro-rata origin
    # debit; Na has one atom per molecule, so units are mol Na-atoms. Limit: a
    # canonical full drain still removes the complete book.
    assert remaining_mol > 0.0
    assert book["feedstock"] == pytest.approx(input_shares["feedstock"], rel=0.0, abs=1e-15)
    assert book["reagent"] == pytest.approx(input_shares["reagent"], rel=0.0, abs=1e-15)
    assert book.get("unresolved", 0.0) == 0.0


def test_near_full_mixed_overhead_na_debit_closes_sub_gate_remainder():
    ledger = AtomLedger()
    account = "process.overhead_gas"
    species = "Na"
    available_mol = 0.5845726099995358
    debit_mol = 0.5845726089734927
    stock_by_origin = {
        "feedstock": 0.75 * available_mol,
        "reagent": available_mol - 0.75 * available_mol,
    }
    assert math.fsum(stock_by_origin.values()) == available_mol
    for origin, amount in stock_by_origin.items():
        ledger.load_external_mol(
            account,
            {species: amount},
            source=f"near-full Na {origin}",
            material_origin=origin,
        )

    transition_name = "near_full_mixed_overhead_na_debit"
    credit = ledger.credit_mol(
        "terminal.offgas",
        {species: debit_mol},
        meta={
            "origin_credit_sources": {
                "terminal.offgas": {
                    species: {
                        "Na": [{
                            "account": account,
                            "species": species,
                            "mol_atoms": debit_mol,
                        }]
                    }
                }
            }
        },
    )
    applied = ledger.apply(LedgerTransition(
        name=transition_name,
        debits=(ledger.debit_mol(account, {species: debit_mol}),),
        credits=(credit,),
    ))

    remaining_mol = ledger.mol_by_account(account)[species]
    origin_book = ledger._species_origin_shares[account]["Na"][species]
    expected_remaining_mol = available_mol - debit_mol
    # Premise: a debit leaves the pre-debit composition unchanged. Algebra:
    # the 1.026e-9 mol remainder has the INPUTS ratio 75:25. Units are
    # dimensionless shares; public origin amounts are derived from physical
    # remainder × share, so no independent residue is closed or gated.
    assert applied.name == transition_name
    # This terminal lot inherits a tracked species pool, even though the
    # pro-rata draw has both reagent and feedstock origins.
    assert applied.credits[0].attribution_method_by_element["Na"] == "tracked"
    assert remaining_mol == pytest.approx(
        expected_remaining_mol, rel=0.0, abs=math.ulp(available_mol)
    )
    assert math.fsum(origin_book.values()) == pytest.approx(1.0, rel=0.0, abs=4*math.ulp(1.0))
    for origin, stock_mol in stock_by_origin.items():
        # The well-mixed remainder retains the loaded 75:25 origin ratio;
        # differences are bounded by one ULP at the ~0.58 mol source scale.
        expected_share = stock_mol / available_mol
        assert origin_book[origin] == pytest.approx(expected_share, rel=0.0, abs=4*math.ulp(1.0))


def test_retained_holdup_debit_uses_species_origins_not_account_mix():
    ledger = AtomLedger()
    account = CONDENSATION_RETAINED_HOLDUP_ACCOUNT
    ledger.load_external_mol(
        account, {"SiO": 1.0}, source="retained feedstock SiO",
        material_origin="feedstock",
    )
    ledger.load_external_mol(
        account, {"CrO3": 1.0}, source="retained reagent CrO3",
        material_origin="reagent",
    )
    requested_debit_mol = 0.5
    formula = resolve_species_formula("SiO", ledger.registry)
    ledger.move(
        "partial_retained_sio_debit",
        account,
        "terminal.offgas",
        {
            "SiO": requested_debit_mol
            * formula.molar_mass_kg_per_mol()
        },
    )

    applied = ledger.transitions[-1]
    debit = applied.debits[0].origin_atom_moles
    # Premise: holdup parks SiO and CrO3 side by side, not as one mixed
    # oxygen reservoir. Algebra, 0.5 mol SiO * 1 O/SiO = 0.5 mol O-atoms,
    # all from the feedstock SiO; the reagent CrO3 oxygen is not a donor.
    # Units are mol O-atoms. Limit: each retained species keeps its own origin
    # mix; this does not model within-species spatial zoning.
    assert debit["feedstock"]["O"] == pytest.approx(
        0.5, rel=1.0e-12, abs=1.0e-15
    )
    assert debit.get("reagent", {}).get("O", 0.0) == pytest.approx(
        0.0, rel=0.0, abs=1.0e-15
    )
    books = ledger._species_origin_shares[account]["O"]
    assert books["SiO"] == {"feedstock": 1.0}
    assert books["CrO3"] == {"reagent": 1.0}
    # Public origin atom readouts are share × live stock: 0.5 mol SiO leaves
    # 0.5 feedstock mol O, while 1 mol CrO3 retains 3 reagent mol O.
    public_o = ledger.origin_atom_moles_by_account()[account]["O"]
    assert public_o["feedstock"] == pytest.approx(0.5, rel=0.0, abs=1e-15)
    assert public_o["reagent"] == pytest.approx(3.0, rel=0.0, abs=1e-15)


def test_species_book_flow_uses_committed_gross_from_that_species():
    ledger = AtomLedger()
    account = "process.overhead_gas"
    species = "CrO3"
    sibling_o2 = 1.0e6
    ledger.load_external_mol(
        account,
        {species: 0.5},
        source="feedstock CrO3",
        material_origin="feedstock",
    )
    ledger.load_external_mol(
        account,
        {"O2": sibling_o2},
        source="feedstock O2",
        material_origin="feedstock",
    )
    transition = LedgerTransition(
        name="species_book_gross_scope",
        debits=(ledger.debit_mol(account, {species: 0.5, "O2": sibling_o2}),),
        credits=(ledger.credit_mol("terminal.offgas", {
            species: 0.5,
            "O2": sibling_o2,
        }),),
    )

    # Premise: only committed withdrawals enter this book-scoped journal.
    # Algebra: 0.5 mol CrO3 × 3 O atoms/molecule = 1.5 mol O-atoms; the 1e6
    # mol O2 sibling has a separate species key. Units are mol O-atoms. Limit:
    # this reads a committed species flow, not account-wide gross oxygen.
    ledger.apply(transition)
    gross = ledger.gross_account_flows()["withdrawals"]["species_mol_by_account"][account]
    assert gross[species] == pytest.approx(0.5, rel=0.0, abs=0.0)
    assert gross["O2"] == pytest.approx(sibling_o2, rel=0.0, abs=0.0)
    assert gross[species] * resolve_species_formula(
        species, ledger.registry
    ).elements["O"] == pytest.approx(1.5, rel=0.0, abs=0.0)


@pytest.mark.parametrize(
    "account",
    ["process.overhead_gas", "process.cleaned_melt", "reservoir.fo2_buffer"],
)
def test_tiny_identity_transfer_folds_subatom_origin_share(account):
    ledger = AtomLedger()
    if account == "reservoir.fo2_buffer":
        ledger.set_account_policy(account, AccountPolicy.reservoir(account))
    for origin in ("feedstock", "reagent"):
        ledger.load_external_mol(
            account, {"Na": 1.0e-180}, source=f"tiny {origin} Na",
            material_origin=origin,
        )

    transition = ledger.transfer(
        "tiny_mixed_na_transfer",
        (ledger.debit_mol(account, {"Na": 1.0e-180}),),
        (ledger.credit_mol("terminal.offgas", {"Na": 1.0e-180}),),
    )

    # Premise: each origin supplies half of a 2e-180 mol Na pool, but each
    # half is far below one atom. Rule 23 folds that sub-atom part into the
    # largest origin (feedstock wins the equal-weight tie), so debit and
    # credit each carry 1e-180 mol-atoms feedstock and zero reagent. Units are
    # mol Na-atoms. Limit: the physical Na transfer remains 1e-180 mol.
    for lot in (transition.debits[0], transition.credits[0]):
        assert lot.origin_atom_moles["feedstock"]["Na"] == pytest.approx(
            1.0e-180, rel=1.0e-15, abs=0.0
        )
        assert lot.origin_atom_moles.get("reagent", {}).get("Na", 0.0) == pytest.approx(
            0.0, rel=0.0, abs=0.0
        )


@pytest.mark.parametrize("account", ["process.cleaned_melt", "reservoir.fo2_buffer"])
def test_single_origin_na_debit_from_element_share_pool(account):
    ledger = AtomLedger()
    if account == "reservoir.fo2_buffer":
        ledger.set_account_policy(account, AccountPolicy.reservoir(account))
    ledger.load_external_mol(
        account,
        {"Na": 1.0},
        source="single-origin Na",
        material_origin="feedstock",
    )

    applied = ledger.move(
        "single_origin_na_debit",
        account,
        "terminal.offgas",
        {"Na": resolve_species_formula("Na").molar_mass_kg_per_mol()},
    )

    assert applied.debits[0].origin_atom_moles["feedstock"]["Na"] == pytest.approx(
        1.0, rel=0.0, abs=0.0
    )
    assert applied.credits[0].origin_atom_moles["feedstock"]["Na"] == pytest.approx(
        1.0, rel=0.0, abs=0.0
    )


def test_authorized_unseeded_reagent_reservoir_draw_is_reagent_origin():
    ledger = AtomLedger()
    reservoir = "reservoir.reagent.Na"
    molar_mass = resolve_species_formula("Na").molar_mass_kg_per_mol()
    ledger.set_account_policy(
        reservoir,
        AccountPolicy.reservoir(reservoir, {"Na": molar_mass}),
    )

    applied = ledger.move(
        "authorized_reagent_credit_line_draw",
        reservoir,
        "process.reagent_inventory",
        {"Na": molar_mass},
        material_origin="reagent",
    )

    assert ledger.mol_by_account(reservoir)["Na"] == pytest.approx(
        -1.0, rel=0.0, abs=0.0
    )
    assert ledger.mol_by_account("process.reagent_inventory")["Na"] == pytest.approx(
        1.0, rel=0.0, abs=0.0
    )
    assert applied.credits[0].origin_atom_moles["reagent"]["Na"] == pytest.approx(
        1.0, rel=0.0, abs=0.0
    )


@pytest.mark.parametrize("account", ["process.cleaned_melt", "reservoir.fo2_buffer"])
def test_cleaned_pool_same_transition_cro3_to_cro_and_o2(account):
    ledger = AtomLedger()
    if account == "reservoir.fo2_buffer":
        ledger.set_account_policy(account, AccountPolicy.reservoir(account))
    ledger.load_external_mol(
        account,
        {"CrO3": 1.0},
        source="feedstock CrO3",
        material_origin="feedstock",
    )
    source = {"account": account, "species": "CrO3"}
    credits = (
        ledger.credit_mol(
            account,
            {"CrO": 1.0},
            meta={"origin_credit_sources": {account: {"CrO": {
                "Cr": [{**source, "mol_atoms": 1.0}],
                "O": [{**source, "mol_atoms": 1.0}],
            }}}},
        ),
        ledger.credit_mol(
            account,
            {"O2": 1.0},
            meta={"origin_credit_sources": {account: {"O2": {
                "O": [{**source, "mol_atoms": 2.0}],
            }}}},
        ),
    )
    applied = ledger.apply(LedgerTransition(
        name="cleaned_pool_cro3_reduction",
        debits=(ledger.debit_mol(account, {"CrO3": 1.0}),),
        credits=credits,
    ))

    assert ledger.mol_by_account(account) == {"CrO": 1.0, "O2": 1.0}
    assert applied.credits[0].origin_atom_moles["feedstock"] == {
        "Cr": pytest.approx(1.0), "O": pytest.approx(1.0)
    }
    assert applied.credits[1].origin_atom_moles["feedstock"]["O"] == pytest.approx(
        2.0, rel=0.0, abs=0.0
    )


def test_opt_in_origin_invariant_names_transition_account_element_and_sums(
    monkeypatch,
):
    ledger = AtomLedger()
    account = "process.cleaned_melt"
    ledger.load_external_mol(
        account,
        {"Ti": 1.0},
        source="origin invariant fixture",
        material_origin="feedstock",
    )
    ledger._origin_shares[account]["Ti"] = {"feedstock": 0.5}
    monkeypatch.setattr(ledger, "_check_origin_invariant", True)

    # Premise: share vectors, rather than a second absolute stock, define
    # tracked composition. Algebra: this deliberately sums to 0.5, outside the
    # invariant's four-ULP normalization bound. Units are dimensionless shares.
    # Limit: the physical-vs-origin amount cannot drift for this pool.
    with pytest.raises(OriginUnresolvedError) as caught:
        ledger.transfer("invariant_transition", (), ())
    message = str(caught.value)
    assert "invariant_transition" in message
    assert "account='process.cleaned_melt'" in message
    assert "element='Ti'" in message
    assert "sum=0.5" in message


def test_account_discovery_is_registry_complete_and_requires_zero_plumbing(monkeypatch):
    api = _api()
    ids = {row["id"] for row in api.accounts()["accounts"]}
    assert ids == set(KNOWN_LEDGER_ACCOUNTS)

    synthetic = frozenset(set(KNOWN_LEDGER_ACCOUNTS) | {"process.synthetic_new_account"})
    monkeypatch.setattr("simulator.accounting.ledger.KNOWN_LEDGER_ACCOUNTS", synthetic)
    synthetic_ids = {
        row["id"]
        for row in LedgerAPI(api.sim).accounts()["accounts"]
    }
    assert "process.synthetic_new_account" in synthetic_ids


def test_account_units_match_ledger_ground_truth_and_are_basis_aware():
    api = _api()
    ledger = api.ledger
    assert api.account("process.cleaned_melt", units="kg")["species"] == ledger.kg_by_account("process.cleaned_melt")
    assert api.account("process.cleaned_melt", units="mol")["species"] == ledger.project_account_mol("process.cleaned_melt")
    wt = api.account("process.cleaned_melt", units="wt_pct")
    assert wt["basis"] == "oxide"
    assert sum(wt["species"].values()) == pytest.approx(100.0)
    metal_wt = api.account("process.metal_phase_float_layer", units="wt_pct")
    assert metal_wt["basis"] == "elemental"
    assert metal_wt["species"] == {"Al": pytest.approx(100.0)}


def test_signed_accounts_omit_wt_pct_instead_of_renormalizing_mass():
    api = _api()
    signed = "reservoir.fo2_buffer"
    assert api.accounts()["accounts"]
    result = api.account(signed, units="wt_pct")
    assert result["species"] is None
    assert result["wt_pct_basis"] == "omitted_for_signed_account"
    assert api.account(signed, units="kg")["species"] == {}
    assert api.account(signed, units="mol")["species"] == {}


def test_named_views_preserve_tap_and_oxygen_account_distinctions():
    api = _api()
    assert LEDGER_SCHEMA_VERSION == "3.0.0"
    assert api.view("melt_pot_upper_tap")["data"]["account"] == "process.metal_phase_float_layer"
    assert api.view("melt_pot_bottom_tap")["data"]["account"] == "process.metal_phase_bottom_pool"
    oxygen = api.view("oxygen_partition")["data"]
    assert oxygen["melt_offgas_stored"] != oxygen["melt_offgas_captured"]
    assert oxygen["melt_offgas_captured"] != oxygen["melt_offgas_vented"]
    terminal_ceramic = api.view("terminal_ceramic")["data"]
    assert "classifier" not in terminal_ceramic
    assert terminal_ceramic["match_status"] == "no_match"
    physical = terminal_ceramic["physical_composition"]
    assert physical["species_mol"] == {"CaO": 1.0, "SiO2": 2.0}
    assert physical["species_kg"] == api.queries.terminal_rump_by_species()
    assert physical["class_kg"] == api.queries.terminal_rump_by_class()
    assert physical["mass_kg"] == pytest.approx(
        sum(physical["species_kg"].values())
    )
    assert physical["basis"] == {
        "species_kg": "kg_projected_from_mol_ledger",
        "species_mol": "mol_atom_ledger",
        "class_kg": "kg_reporting_projection",
        "oxide_wt_pct": "oxide_wt_pct_normalized_volatiles_free",
    }
    assert api.view("condensation_train")["view"] == "condensation_train"
    assert api.view("offgas")["data"] == {"terminal": {}, "near_melt": {}}
    assert api.view("wall_deposits")["data"]["segments_kg"] == {}
    industrial_glass = api.view("industrial_glass")["data"]
    assert "early_tap_mode" not in industrial_glass
    assert industrial_glass["projection_basis"] == "hypothetical_early_tap"
    assert "does not assert that the run selected an early tap" in industrial_glass["note"]
    assert "species_kg" in industrial_glass
    assert "oxide_wt_pct" in industrial_glass
    assert api.view("stage_purity")["view"] == "stage_purity"


def test_wt_pct_compatibility_ignores_malformed_values():
    from simulator.accounting.ledger_api import oxide_wt_pct_from_kg

    assert oxide_wt_pct_from_kg(None) == {}
    assert oxide_wt_pct_from_kg({"SiO2": 2.0, "bad": "nope", "O2": 9.0}) == {"SiO2": 100.0}


def test_snapshot_is_versioned_attested_and_read_only():
    api = _api()
    before = json.dumps(api.ledger.close_report(), sort_keys=True)
    snapshot = api.snapshot()
    after = json.dumps(api.ledger.close_report(), sort_keys=True)
    assert before == after
    assert snapshot["ledger_schema_version"] == LEDGER_SCHEMA_VERSION
    assert snapshot["provenance"]["mass_balance_attested"] is True
    assert snapshot["provenance"]["balance_tolerance_kg"] == 1.0e-12
    assert snapshot["provenance"]["balance_projection_relative_tolerance"] == 1.0e-12
    assert snapshot["provenance"]["balance_projection_absolute_floor_kg"] == 1.0e-15
    assert api.accounts()["ledger_schema_version"] == LEDGER_SCHEMA_VERSION


def _assert_byte_identical_read(api: LedgerAPI, read) -> None:
    before = json.dumps(api.ledger.close_report(), sort_keys=True).encode()
    read()
    after = json.dumps(api.ledger.close_report(), sort_keys=True).encode()
    assert after == before


def test_every_l1_resource_and_named_view_is_byte_identical_read_only():
    api = _api()
    reads = [api.accounts, api.snapshot]
    reads.extend(
        lambda account=account, units=units: api.account(account, units=units)
        for account in sorted(KNOWN_LEDGER_ACCOUNTS)
        for units in ("kg", "mol", "wt_pct")
    )
    reads.append(lambda: api.account_pattern("process.wall_deposit_segment_*"))
    reads.extend(lambda view=view: api.view(view) for view in api.view_names())
    for read in reads:
        _assert_byte_identical_read(api, read)


def test_every_http_ledger_get_is_typed_and_byte_identical_read_only(monkeypatch):
    monkeypatch.setenv("FLASK_SECRET_KEY", "ledger-test")
    import app as app_module
    from web.events import _simulations, _sim_locks

    api = _api()
    sid = "ledger-rest-test"
    client_id = "ledger-browser-test"
    _simulations[sid] = {
        "session": SimpleNamespace(simulator=api.sim),
        "run_id": "ledger-rest-run",
        "ledger_client_id": client_id,
    }
    _sim_locks[sid] = threading.RLock()
    client = app_module.create_app().test_client()
    with client.session_transaction() as browser_session:
        browser_session['ledger_client_id'] = client_id
    urls = [
        "/api/ledger/accounts",
        "/api/ledger/snapshot",
        "/api/ledger/account?pattern=process.wall_deposit_segment_*",
    ]
    urls.extend(
        f"/api/ledger/account/{account}?units={units}"
        for account in sorted(KNOWN_LEDGER_ACCOUNTS)
        for units in ("kg", "mol", "wt_pct")
    )
    urls.extend(
        f"/api/ledger/views/{view}"
        for view in api.view_names()
    )
    try:
        for url in urls:
            _assert_byte_identical_read(api, lambda url=url: _assert_http_ok(client, url))
        assert client.get("/api/ledger/account/not.real").status_code == 404
        assert client.get("/api/ledger/views/not_real").status_code == 404
        assert client.get(
            "/api/ledger/account/process.cleaned_melt?units=grams"
        ).status_code == 400
    finally:
        _simulations.pop(sid, None)
        _sim_locks.pop(sid, None)


def _assert_http_ok(client, url: str) -> None:
    response = client.get(url)
    assert response.status_code == 200, response.get_json()


def _assert_read_plane_transport_error(response, expected_status: int) -> None:
    """Read-plane GET errors: HTTP 4xx + JSON object with a non-empty string ``error``.

    Independent of the command-plane ``{error, error_type}`` shape: extra keys
    are additive, and a body that is only ``{"error": ...}`` remains valid.
    """
    assert response.status_code == expected_status, response.get_json()
    body = response.get_json()
    assert isinstance(body, dict)
    error = body.get("error")
    assert isinstance(error, str) and error.strip() != ""


def test_http_ledger_transport_errors_return_json_error_body(monkeypatch):
    monkeypatch.setenv("FLASK_SECRET_KEY", "ledger-test")
    import app as app_module
    from web.events import _simulations, _sim_locks

    api = _api()
    sid = "ledger-error-body-test"
    client_id = "ledger-error-body-browser"
    _simulations[sid] = {
        "session": SimpleNamespace(simulator=api.sim),
        "run_id": "ledger-error-body-run",
        "ledger_client_id": client_id,
    }
    _sim_locks[sid] = threading.RLock()
    client = app_module.create_app().test_client()
    with client.session_transaction() as browser_session:
        browser_session["ledger_client_id"] = client_id
    try:
        unknown_account = client.get("/api/ledger/account/not.real")
        _assert_read_plane_transport_error(
            unknown_account,
            404,
        )
        assert unknown_account.get_json()["error"] == (
            "unknown ledger account: not.real"
        )
        unknown_view = client.get("/api/ledger/views/not_real")
        _assert_read_plane_transport_error(
            unknown_view,
            404,
        )
        assert unknown_view.get_json()["error"] == "unknown ledger view: not_real"
        _assert_read_plane_transport_error(
            client.get("/api/ledger/account/process.cleaned_melt?units=grams"),
            400,
        )
    finally:
        _simulations.pop(sid, None)
        _sim_locks.pop(sid, None)
