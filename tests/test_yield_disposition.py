import math
from types import SimpleNamespace

import pytest

from simulator.accounting import (
    AccountPolicy,
    AtomLedger,
    LedgerTransition,
    MaterialLot,
    MaterialOriginError,
    OverdraftError,
)
from simulator.accounting.formulas import resolve_species_formula
from simulator.accounting.ledger import _close_enough
from simulator.accounting.lots import (
    POOL_WITHDRAWAL_RELATIVE_TOLERANCE,
)
from simulator.accounting.yield_disposition import (
    MELT_RETAINED_SUBDISPOSITIONS,
    OriginUnresolvedError,
    YIELD_DISPOSITION_BINS,
    YIELD_DISPOSITION_MELT_BOUNDARY_PARTITION,
    YieldDispositionError,
    build_yield_disposition,
    capture_ledger_snapshot,
    ledger_snapshots_from_sim,
)


def _sim(ledger: AtomLedger) -> SimpleNamespace:
    return SimpleNamespace(atom_ledger=ledger)


def _campaign_move_mol(
    ledger: AtomLedger,
    name: str,
    debit_account: str,
    credit_account: str,
    species_mol: dict[str, float],
    campaign: str,
) -> None:
    debit = ledger.debit_mol(debit_account, species_mol, source=name)
    credit = ledger.credit_mol(
        credit_account,
        species_mol,
        source=name,
        meta={"campaign": campaign},
    )
    ledger.apply(LedgerTransition(name, (debit,), (credit,)))


def _row(payload: dict, element: str) -> dict:
    return next(
        row
        for row in payload["fraction_table"]["rows"]
        if row["element"] == element
    )


def test_melt_boundary_partition_covers_disposition_bins_once() -> None:
    partition = YIELD_DISPOSITION_MELT_BOUNDARY_PARTITION
    assigned = (
        *partition.left_melt,
        *partition.not_left_melt,
        *partition.cleanup_sequestered,
    )

    assert len(assigned) == len(set(assigned))
    assert set(assigned) == set(YIELD_DISPOSITION_BINS)


def test_campaign_snapshot_captures_only_condensation_origin_state() -> None:
    ledger = AtomLedger()
    ledger.load_external(
        "process.cleaned_melt",
        {"FeO": 1.0},
        source="feedstock",
        material_origin="feedstock",
    )
    ledger.load_external(
        "process.condensation_train",
        {"Na": 1.0},
        source="feedstock",
        material_origin="feedstock",
    )
    sim = _sim(ledger)

    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=0, campaign="C0", campaign_hour=0),
    )

    snapshot = ledger_snapshots_from_sim(sim)[0]
    assert set(snapshot["ledger"]) == {"process.condensation_train"}
    assert set(snapshot["material_origin_atom_moles_by_account"]) == {
        "process.condensation_train"
    }
    assert snapshot["material_origin_atom_moles_by_account"][
        "process.condensation_train"
    ]["Na"]["feedstock"] == pytest.approx(
        1.0 / resolve_species_formula("Na", {}).molar_mass_kg_per_mol()
    )
    assert set(snapshot["gross_inputs"]) == {
        "ledger",
        "material_origin_atom_moles_by_account",
        "origin_unattributed_atom_moles_by_account",
    }
    assert set(snapshot["gross_withdrawals"]) == {
        "ledger",
        "material_origin_atom_moles_by_account",
        "origin_unattributed_atom_moles_by_account",
    }
    assert [
        event["direction"] for event in snapshot["gross_events"]
    ] == ["inputs"]


@pytest.mark.parametrize("element, dimer", [("Na", "Na2"), ("K", "K2")])
@pytest.mark.parametrize("corrupt_origin", [False, True])
def test_yield_reads_live_pool_shares_not_historical_origin_snapshots(
    element, dimer, corrupt_origin,
) -> None:
    ledger = AtomLedger()
    account = "process.condensation_train"
    ledger.load_external_mol(
        account, {element: 1.0, dimer: 5.0e-10},
        source="feedstock", material_origin="feedstock",
    )
    molar_kg = resolve_species_formula(element, ledger.registry).molar_mass_kg_per_mol()
    # Premise: the request is (1 + 2*ulp(1 mol))*M kg. For Na and K, that
    # difference, 2*ulp(1 mol)*M kg, is within four ULPs of the stored kg
    # value M, so the shared kg-identity rule canonicalizes a full drain.
    # Algebra carries exactly 1 mol of the atom species to offgas, leaving 0
    # mol there while 5e-10 mol of the dimer remains. Units are kg/mol, kg,
    # and mol species. Limit: requests beyond four kg ULPs remain ordinary.
    ledger.move(
        "near_full_withdrawal", account, "terminal.offgas",
        {element: (1.0 + 2 * math.ulp(1.0)) * molar_kg},
    )
    assert ledger.mol_by_account(account).get(element, 0.0) == 0.0
    assert ledger.mol_by_account(account)[dimer] == pytest.approx(5.0e-10)
    sim = _sim(ledger)
    capture_ledger_snapshot(sim, SimpleNamespace(hour=1, campaign="C2A", campaign_hour=1))
    # A later refill makes this a historical snapshot, as in the C0 run.
    ledger.load_external_mol(
        account, {element: 1.0}, source="feedstock", material_origin="feedstock",
    )
    snapshots = ledger_snapshots_from_sim(sim)
    if corrupt_origin:
        snapshots[0]["material_origin_atom_moles_by_account"][account][element][
            "feedstock"
        ] += 1.0e-12
    payload = build_yield_disposition(sim, snapshots)
    assert payload["schema_version"] == "5.0"
    assert payload["closure"]["maximum_residual_fraction"] <= 5.0e-14


def test_near_full_mixed_origin_withdrawal_retains_proportional_residue() -> None:
    ledger = AtomLedger()
    account = "process.cleaned_melt"
    starting_mol = 1.0
    ledger.load_external_mol(
        account,
        {"Na": 0.6},
        source="feedstock sodium",
        material_origin="feedstock",
    )
    ledger.load_external_mol(
        account,
        {"Na": 0.4},
        source="reagent sodium",
        material_origin="reagent",
    )
    molar_mass = resolve_species_formula("Na", ledger.registry).molar_mass_kg_per_mol()
    # Premise: a 1-2e-14 mol underdraw leaves real stock even though it is
    # inside the 5e-14 relative provenance gate. Algebra: 1 - (1-2e-14) =
    # 2e-14 mol, split 60:40 into feedstock and reagent by their loaded shares.
    # Units are mol Na-atoms. Limit: only an exact/slight overdraw can use the
    # full-pool rounding path; a positive physical remainder is never erased.
    debit_mol = starting_mol - 2.0e-14
    ledger.move(
        "near_full_mixed_origin_withdrawal",
        account,
        "terminal.offgas",
        {"Na": debit_mol * molar_mass},
    )
    physical_remainder = ledger.mol_by_account(account).get("Na", 0.0)
    origins = ledger.origin_atom_moles_by_account().get(account, {}).get(
        "Na", {}
    )
    unresolved = ledger.unresolved_origin_atom_moles_by_account().get(
        account, {}
    ).get("Na", 0.0)
    assert physical_remainder == pytest.approx(
        starting_mol - debit_mol, rel=1.0e-2, abs=1.0e-28
    )
    assert origins["feedstock"] == pytest.approx(
        0.6 * physical_remainder, rel=1.0e-2, abs=1.0e-28
    )
    assert origins["reagent"] == pytest.approx(
        0.4 * physical_remainder, rel=1.0e-2, abs=1.0e-28
    )
    assert unresolved == 0.0


def test_yield_disposition_counts_cartridge_residue_mass() -> None:
    from simulator.account_ids import ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT

    ledger = AtomLedger()
    ledger.load_external(
        ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT,
        {"Fe": 4.0, "SiO2": 3.0, "MgO": 1.0},
        source="stage-4 cartridge solids",
        material_origin="feedstock",
    )

    payload = build_yield_disposition(_sim(ledger))

    fe = _row(payload, "Fe")
    assert fe["destination_fractions"]["product_condensed"] == pytest.approx(1.0)
    residue_streams = [
        stream
        for stream in payload["terminal_species_streams"]
        if stream["account"] == ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT
    ]
    assert {stream["species"] for stream in residue_streams} == {
        "Fe",
        "MgO",
        "SiO2",
    }
    assert {
        stream["destination"] for stream in residue_streams
    } == {"product_condensed"}
    assert payload["closure"]["maximum_residual_fraction"] <= 5.0e-14


def test_clean_feedstock_closes_on_element_basis_with_chart_payload() -> None:
    ledger = AtomLedger()
    ledger.load_external(
        "process.cleaned_melt",
        {"FeO": 1.0, "SiO2": 2.0},
        source="feedstock",
        material_origin="feedstock",
    )

    payload = build_yield_disposition(_sim(ledger))

    assert tuple(payload["destination_bins"]) == YIELD_DISPOSITION_BINS
    assert payload["closure"]["maximum_residual_fraction"] <= 5.0e-14
    assert {node["kind"] for node in payload["nodes"]} == {
        "feedstock_element",
        "destination",
    }
    fe = _row(payload, "Fe")
    assert fe["attribution_method"] == "tracked"
    assert fe["destination_fractions"]["melt_retained"] == pytest.approx(1.0)
    assert sum(fe["destination_fractions"].values()) == pytest.approx(
        1.0, abs=5.0e-14
    )
    assert any(
        link["element"] == "Fe"
        and link["target"] == "destination:melt_retained"
        for link in payload["links"]
    )
    assert tuple(
        payload["melt_retained_subdispositions"]["subdispositions"]
    ) == MELT_RETAINED_SUBDISPOSITIONS
    assert {
        stream["species"] for stream in payload["terminal_species_streams"]
    } == {"FeO", "SiO2"}
    si = next(
        row
        for row in payload["melt_retained_subdispositions"]["rows"]
        if row["element"] == "Si"
    )
    assert si["subdisposition_fractions"]["oxide_unextracted"] == pytest.approx(1.0)
    assert si["subdisposition_fractions"]["refractory_rump"] == pytest.approx(0.0)


def test_origin_split_excludes_reagent_atoms_without_scaling_feedstock() -> None:
    ledger = AtomLedger()
    ledger.load_external(
        "process.raw_feedstock",
        {"Na": 1.0},
        source="feedstock",
        material_origin="feedstock",
    )
    ledger.load_external(
        "reservoir.reagent.Na",
        {"Na": 0.5},
        source="reagent",
        material_origin="reagent",
    )
    # Premise: this rollback fixture is meant to exercise the strict provenance
    # pool gate, not the looser physical ledger tolerance. Algebra: half of
    # 5e-14*1 mol remains inside that gate; units are mol Na. Limits: larger
    # overdraws still refuse.
    ledger.move(
        "feedstock_na_capture",
        "process.raw_feedstock",
        "process.condensation_train",
        {"Na": 1.0},
    )
    ledger.move(
        "reagent_na_capture",
        "reservoir.reagent.Na",
        "process.condensation_train",
        {"Na": 0.5},
    )

    payload = build_yield_disposition(_sim(ledger))

    na = _row(payload, "Na")
    assert na["destination_fractions"]["product_condensed"] == pytest.approx(1.0)
    assert na["attribution_method"] == "tracked"
    reagent = payload["reagent_cycle"]["rows"][0]
    assert reagent["element"] == "Na"
    assert reagent["input_mol_atoms"] == pytest.approx(
        reagent["terminal_excluded_mol_atoms"]
    )
    assert reagent["closure_residual_fraction"] == pytest.approx(0.0)


def test_clean_c2a_recovered_reagent_roundoff_does_not_invent_origin() -> None:
    physical_mol = 0.22746831458806405
    molar_kg = resolve_species_formula("Na", {}).molar_mass_kg_per_mol()
    ledger = AtomLedger()
    physical_kg = physical_mol * molar_kg
    ledger.load_external(
        "process.raw_feedstock",
        {"Na": physical_kg},
        source="clean C2A feedstock Na",
        material_origin="feedstock",
    )
    ledger.move(
        "clean_C2A_recovered_Na",
        "process.raw_feedstock",
        "process.reagent_inventory",
        {"Na": physical_kg},
    )

    payload = build_yield_disposition(_sim(ledger))

    assert payload["reagent_cycle"]["rows"] == []
    na = _row(payload, "Na")
    assert na["destination_fractions"]["product_condensed"] == pytest.approx(
        1.0,
        abs=5.0e-14,
    )


def test_origin_unattributed_is_counted_in_strict_mass_closure() -> None:
    charged_mol = 1.0e6
    relative_tolerance = AtomLedger().relative_tolerance
    boundary_mol = charged_mol * relative_tolerance
    molar_kg = resolve_species_formula("O", {}).molar_mass_kg_per_mol()

    def disposition(remainder_mol: float) -> dict:
        ledger = AtomLedger(
            initial_balances={
                "process.cleaned_melt": {
                    "O": remainder_mol * molar_kg,
                },
            }
        )
        ledger.load_external(
            "process.cleaned_melt",
            {"O": charged_mol * molar_kg},
            source="feedstock O",
            material_origin="feedstock",
        )
        return build_yield_disposition(_sim(ledger))

    payload = disposition(0.99 * boundary_mol)
    assert payload["reagent_cycle"]["rows"] == []
    assert payload["closure"]["origin_dust_limit_mol_atoms"] == pytest.approx(
        boundary_mol
    )
    assert payload["origin_unattributed"]["terminal_mol_atoms_by_element"][
        "O"
    ] == pytest.approx(0.99 * boundary_mol)
    assert payload["closure"]["maximum_residual_fraction"] <= 5.0e-14
    with pytest.raises(
        OriginUnresolvedError,
        match=r"cumulative origin_unattributed exceeds attribution limit for O",
    ):
        disposition(1.01 * boundary_mol)


def test_pure_origin_unattributed_stream_uses_declared_schema_value() -> None:
    charged_mol = 1.0e6
    unresolved_mol = (
        0.5
        * charged_mol
        * AtomLedger().relative_tolerance
    )
    sodium_molar_kg = resolve_species_formula(
        "Na",
        {},
    ).molar_mass_kg_per_mol()
    ledger = AtomLedger(
        initial_balances={
            "terminal.offgas": {
                "Na": unresolved_mol * sodium_molar_kg,
            }
        }
    )
    ledger.load_external_mol(
        "process.cleaned_melt",
        {"O": charged_mol},
        source="feedstock O",
        material_origin="feedstock",
    )

    payload = build_yield_disposition(_sim(ledger))
    row = next(
        row
        for row in payload["terminal_species_streams"]
        if row["species"] == "Na"
    )

    assert row["origin_scope"] == "origin_unattributed"
    assert row["attribution_method"] == "origin_unattributed"


def test_sub_reportable_terminal_origin_dust_keeps_its_stream_row() -> None:
    oxygen_molar_kg = resolve_species_formula(
        "O",
        {},
    ).molar_mass_kg_per_mol()
    ledger = AtomLedger(
        initial_balances={
            "process.overhead_gas": {
                "O": 1.4e-17 * oxygen_molar_kg,
            },
        }
    )
    sodium_molar_kg = resolve_species_formula(
        "Na",
        {},
    ).molar_mass_kg_per_mol()
    ledger.load_external(
        "process.cleaned_melt",
        {"Na": sodium_molar_kg},
        source="charged feedstock scale",
        material_origin="feedstock",
    )

    payload = build_yield_disposition(_sim(ledger))

    assert [row["element"] for row in payload["fraction_table"]["rows"]] == ["Na"]
    assert {
        row["species"] for row in payload["terminal_species_streams"]
    } == {"Na", "O"}
    oxygen_row = next(
        row
        for row in payload["terminal_species_streams"]
        if row["species"] == "O"
    )
    assert oxygen_row["terminal_kg"] == pytest.approx(
        1.4e-17 * oxygen_molar_kg
    )


def test_unstamped_external_producer_raises_typed_error() -> None:
    with pytest.raises(
        MaterialOriginError,
        match="external material load requires material_origin",
    ):
        AtomLedger().load_external(
            "process.cleaned_melt",
            {"FeO": 1.0},
            source="unstamped producer",
        )


def test_partial_mixed_origin_withdrawal_uses_share_book() -> None:
    ledger = AtomLedger()
    ledger.load_external(
        "process.raw_feedstock",
        {"Na": 1.0},
        material_origin="feedstock",
    )
    ledger.load_external(
        "reservoir.reagent.Na",
        {"Na": 0.5},
        material_origin="reagent",
    )
    ledger.move(
        "feedstock_na_to_untyped_mix",
        "process.raw_feedstock",
        "process.reagent_inventory",
        {"Na": 1.0},
    )
    ledger.move(
        "reagent_na_to_untyped_mix",
        "reservoir.reagent.Na",
        "process.reagent_inventory",
        {"Na": 0.5},
    )

    ledger.move(
        "withdraw_tracked_ratio",
        "process.reagent_inventory",
        "process.condensation_train",
        {"Na": 0.75},
    )
    destination = ledger.origin_atom_moles_by_account()[
        "process.condensation_train"
    ]["Na"]
    assert destination["feedstock"] == pytest.approx(0.5, rel=0.0, abs=0.0)
    assert destination["reagent"] == pytest.approx(0.25, rel=0.0, abs=0.0)
    payload = build_yield_disposition(_sim(ledger))
    assert _row(payload, "Na")["attribution_method"] == "tracked"


@pytest.mark.parametrize("element", ("Na", "Mg"))
def test_cleaned_melt_pool_uses_input_ratio_and_closes_exactly(
    element: str,
) -> None:
    ledger = AtomLedger()
    ledger.load_external(
        "process.cleaned_melt",
        {element: 1.0},
        source="feedstock",
        material_origin="feedstock",
    )
    ledger.load_external(
        "process.cleaned_melt",
        {element: 0.5},
        source="reagent",
        material_origin="reagent",
    )
    ledger.move(
        "withdraw_pool",
        "process.cleaned_melt",
        "process.condensation_train",
        {element: 0.75},
    )

    payload = build_yield_disposition(_sim(ledger))
    balance = ledger.origin_atom_moles_by_account()["process.condensation_train"][
        element
    ]
    assert balance["feedstock"] / sum(balance.values()) == pytest.approx(2.0 / 3.0)
    assert balance["reagent"] / sum(balance.values()) == pytest.approx(1.0 / 3.0)
    assert _row(payload, element)["attribution_method"] == "tracked"
    assert payload["reagent_cycle"]["rows"][0]["attribution_method"] == "tracked"
    assert {
        row["attribution_method"] for row in payload["links"]
    } == {"tracked"}
    assert {
        row["attribution_method"]
        for row in payload["terminal_species_streams"]
    } == {"tracked"}
    assert payload["closure"]["maximum_residual_fraction"] == pytest.approx(0.0)
    assert payload["reagent_cycle"]["closure_residual_fraction"] == pytest.approx(0.0)


def test_stage0_uses_recorded_observer_origin() -> None:
    ledger = AtomLedger()
    molar_kg = {
        species: resolve_species_formula(species, {}).molar_mass_kg_per_mol()
        for species in ("C", "CO", "SO2", "SO3")
    }
    ledger.load_external(
        "process.stage0_salt_feed",
        {"SO3": molar_kg["SO3"]},
        source="feedstock sulfate",
        material_origin="feedstock",
    )
    ledger.load_external(
        "reservoir.reagent.C",
        {"C": molar_kg["C"]},
        source="batch additive C",
        material_origin="reagent",
    )
    ledger.move(
        "draw_C_reagent_to_process",
        "reservoir.reagent.C",
        "process.reagent_inventory",
        {"C": molar_kg["C"]},
        material_origin="reagent",
    )
    ledger.apply(
        LedgerTransition(
            name="stage0_sulfate_carbon_cleanup",
            debits=(
                MaterialLot(
                    "process.stage0_salt_feed",
                    {"SO3": molar_kg["SO3"]},
                ),
                MaterialLot(
                    "process.reagent_inventory",
                    {"C": molar_kg["C"]},
                ),
            ),
            credits=(
                MaterialLot("terminal.offgas", {"CO": molar_kg["CO"]}),
                MaterialLot("terminal.offgas", {"SO2": molar_kg["SO2"]}),
            ),
        )
    )

    payload = build_yield_disposition(_sim(ledger))

    committed = ledger.transitions[-1]
    assert [lot.material_origin for lot in committed.debits] == [
        "feedstock",
        "reagent",
    ]
    assert all(
        set(lot.attribution_method_by_element.values()) == {"tracked"}
        for lot in committed.credits
    )
    assert _row(payload, "S")["destination_fractions"]["offgas_vented"] == pytest.approx(
        1.0
    )
    assert _row(payload, "O")["destination_fractions"]["offgas_vented"] == pytest.approx(
        1.0
    )
    assert {row["element"] for row in payload["reagent_cycle"]["rows"]} == {"C"}
    assert all(
        row["attribution_method"] == "tracked"
        for row in payload["fraction_table"]["rows"]
    )


def test_genuinely_unknown_origin_raises_typed_error() -> None:
    molar_kg = {
        species: resolve_species_formula(species, {}).molar_mass_kg_per_mol()
        for species in ("C", "CO", "SO2", "SO3")
    }
    ledger = AtomLedger(
        initial_balances={
            "process.reagent_inventory": {"C": molar_kg["C"]},
        }
    )
    ledger.load_external(
        "process.stage0_salt_feed",
        {"SO3": molar_kg["SO3"]},
        source="feedstock sulfate",
        material_origin="feedstock",
    )
    ledger.apply(
        LedgerTransition(
            name="stage0_missing_origin_observer",
            debits=(
                MaterialLot(
                    "process.stage0_salt_feed",
                    {"SO3": molar_kg["SO3"]},
                ),
                MaterialLot(
                    "process.reagent_inventory",
                    {"C": molar_kg["C"]},
                ),
            ),
            credits=(
                MaterialLot("terminal.offgas", {"CO": molar_kg["CO"]}),
                MaterialLot("terminal.offgas", {"SO2": molar_kg["SO2"]}),
            ),
        )
    )

    with pytest.raises(
        OriginUnresolvedError,
        match=r"cumulative origin_unattributed exceeds attribution limit for C",
    ):
        build_yield_disposition(_sim(ledger))


def test_offsetting_origins_remain_typed_without_account_inference() -> None:
    molar_kg = resolve_species_formula("Na", {}).molar_mass_kg_per_mol()
    ledger = AtomLedger()
    ledger.load_external(
        "process.raw_feedstock",
        {"Na": molar_kg},
        source="feedstock Na",
        material_origin="feedstock",
    )
    ledger.move(
        "park_feedstock_na_in_reagent_inventory",
        "process.raw_feedstock",
        "process.reagent_inventory",
        {"Na": molar_kg},
    )
    ledger.load_external(
        "reservoir.reagent.Na",
        {"Na": molar_kg},
        source="reagent Na",
        material_origin="reagent",
    )
    ledger.move(
        "vent_reagent_na",
        "reservoir.reagent.Na",
        "terminal.offgas",
        {"Na": molar_kg},
    )

    payload = build_yield_disposition(_sim(ledger))
    assert _row(payload, "Na")["destination_fractions"][
        "product_condensed"
    ] == pytest.approx(1.0)
    assert payload["reagent_cycle"]["closure_residual_fraction"] == pytest.approx(0.0)


def test_condensation_pool_campaign_shares_split_captured_product() -> None:
    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.raw_feedstock",
        {"Na": 0.5},
        source="feedstock",
        material_origin="feedstock",
    )
    sim = _sim(ledger)
    _campaign_move_mol(
        ledger,
        "cleanup_capture",
        "process.raw_feedstock",
        "process.condensation_train",
        {"Na": 0.1},
        "C0",
    )
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=0, campaign="C0", campaign_hour=0),
    )
    _campaign_move_mol(
        ledger,
        "main_capture",
        "process.raw_feedstock",
        "process.condensation_train",
        {"Na": 0.4},
        "C2A",
    )
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=1, campaign="C2A", campaign_hour=0),
    )

    payload = build_yield_disposition(sim, ledger_snapshots_from_sim(sim))

    fractions = _row(payload, "Na")["destination_fractions"]
    assert fractions["cleanup_volatile_product"] == pytest.approx(0.2)
    assert fractions["product_condensed"] == pytest.approx(0.8)
    atoms = _row(payload, "Na")["destination_mol_atoms"]
    assert atoms["cleanup_volatile_product"] == pytest.approx(0.1)
    assert atoms["product_condensed"] == pytest.approx(0.4)


def test_yield_report_attributes_tiny_refill_to_capturing_campaign() -> None:
    ledger = AtomLedger()
    account = "process.condensation_train"
    sim = _sim(ledger)
    ledger.load_external_mol(
        "process.raw_feedstock",
        {"Na": 0.5},
        source="feedstock Na",
        material_origin="feedstock",
    )
    _campaign_move_mol(
        ledger, "cleanup_capture", "process.raw_feedstock", account,
        {"Na": 0.1}, "C0",
    )
    capture_ledger_snapshot(
        sim, SimpleNamespace(hour=0, campaign="C0", campaign_hour=0)
    )
    _campaign_move_mol(
        ledger, "main_capture", "process.raw_feedstock", account,
        {"Na": 0.4}, "C2A",
    )
    capture_ledger_snapshot(
        sim, SimpleNamespace(hour=1, campaign="C2A", campaign_hour=0)
    )
    ledger.move(
        "withdraw_cleanup_and_main",
        account,
        "terminal.offgas",
        {"Na": 0.2 * resolve_species_formula("Na", ledger.registry).molar_mass_kg_per_mol()},
    )
    capture_ledger_snapshot(
        sim, SimpleNamespace(hour=2, campaign="C2A", campaign_hour=1)
    )

    ledger.move(
        "drain_exact_ledger_remainder",
        account,
        "terminal.offgas",
        {
            "Na": 0.3
            * resolve_species_formula("Na", ledger.registry).molar_mass_kg_per_mol()
        },
    )
    capture_ledger_snapshot(
        sim, SimpleNamespace(hour=3, campaign="C2A", campaign_hour=2)
    )
    ledger.load_external_mol(
        "process.raw_feedstock",
        {"Na": 1.0e-16},
        source="feedstock Na refill",
        material_origin="feedstock",
    )
    _campaign_move_mol(
        ledger, "cleanup_refill", "process.raw_feedstock", account,
        {"Na": 1.0e-16}, "C0",
    )
    capture_ledger_snapshot(
        sim, SimpleNamespace(hour=4, campaign="C5", campaign_hour=0)
    )

    # The ledger's physical stock and campaign share book are authoritative.
    # The idle C5 snapshot cannot relabel the 1e-16 mol C0 refill.
    payload = build_yield_disposition(sim, ledger_snapshots_from_sim(sim))
    na_row = _row(payload, "Na")
    # The fraction table denominator is all 0.5 mol of feedstock Na across
    # campaigns, so the refill's table fraction is 2e-16; campaign attribution
    # is asserted against destination moles, not that pool-wide fraction.
    assert na_row["destination_fractions"]["cleanup_volatile_product"] == pytest.approx(
        1.0e-16 / 0.5, rel=1.0e-14, abs=0.0
    )
    assert na_row["destination_fractions"].get("product_condensed", 0.0) == 0.0
    assert na_row["destination_mol_atoms"][
        "cleanup_volatile_product"
    ] == pytest.approx(1.0e-16, rel=1.0e-14, abs=0.0)
    assert na_row["destination_mol_atoms"].get("product_condensed", 0.0) == 0.0
    assert payload["closure"]["maximum_residual_fraction"] <= 5.0e-14


@pytest.mark.parametrize("element", ("Na", "K"))
def test_condensation_campaign_pool_withdrawal_uses_input_ratio(
    element: str,
) -> None:
    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.raw_feedstock",
        {element: 2.0},
        source="feedstock",
        material_origin="feedstock",
    )
    sim = _sim(ledger)
    _campaign_move_mol(
        ledger,
        "cleanup_capture",
        "process.raw_feedstock",
        "process.condensation_train",
        {element: 1.0},
        "C0",
    )
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=0, campaign="C0", campaign_hour=0),
    )
    _campaign_move_mol(
        ledger,
        "main_capture",
        "process.raw_feedstock",
        "process.condensation_train",
        {element: 1.0},
        "C2A",
    )
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=1, campaign="C2A", campaign_hour=0),
    )
    ledger.move(
        "shared_pool_withdrawal",
        "process.condensation_train",
        "terminal.offgas",
        {
            element: 0.5
            * resolve_species_formula(element, ledger.registry)
            .molar_mass_kg_per_mol()
        },
    )
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=2, campaign="C2A", campaign_hour=1),
    )

    payload = build_yield_disposition(sim, ledger_snapshots_from_sim(sim))

    fractions = _row(payload, element)["destination_fractions"]
    assert fractions["cleanup_volatile_product"] == pytest.approx(0.375)
    assert fractions["product_condensed"] == pytest.approx(0.375)
    assert fractions["offgas_vented"] == pytest.approx(0.25)
    assert _row(payload, element)["attribution_method"] == "tracked"
    assert {
        row["attribution_method"]
        for row in payload["terminal_species_streams"]
        if row["account"] == "process.condensation_train"
    } == {"tracked"}
    assert payload["closure"]["maximum_residual_fraction"] == pytest.approx(0.0)


def test_condensation_dust_edge_uses_tracked_share_book() -> None:
    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.cleaned_melt",
        {"O": 1.0e6},
        source="feedstock oxygen",
        material_origin="feedstock",
    )
    ledger.load_external_mol(
        "process.raw_feedstock",
        {"Na": 1.0005},
        source="feedstock sodium",
        material_origin="feedstock",
    )
    attribution_band = (1.0e6 + 1.0005) * ledger.relative_tolerance
    assert 0.0005 < attribution_band < 1.0
    sim = _sim(ledger)
    sodium_molar_kg = resolve_species_formula(
        "Na",
        {},
    ).molar_mass_kg_per_mol()
    ledger.move(
        "cleanup_capture",
        "process.raw_feedstock",
        "process.condensation_train",
        {"Na": 0.0005 * sodium_molar_kg},
    )
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=0, campaign="C0", campaign_hour=0),
    )
    ledger.move(
        "main_capture",
        "process.raw_feedstock",
        "process.condensation_train",
        {"Na": 1.0 * sodium_molar_kg},
    )
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=1, campaign="C2A", campaign_hour=0),
    )
    ledger.move(
        "dust_edge_pool_withdrawal",
        "process.condensation_train",
        "terminal.offgas",
        {"Na": 1.00025 * sodium_molar_kg},
    )
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=2, campaign="C2A", campaign_hour=1),
    )

    payload = build_yield_disposition(sim, ledger_snapshots_from_sim(sim))

    assert _row(payload, "Na")["attribution_method"] == "tracked"
    assert {
        row["attribution_method"]
        for row in payload["terminal_species_streams"]
        if row["account"] == "process.condensation_train"
    } == {"tracked"}


def test_condensation_campaign_uses_live_species_share_book_when_snapshot_origins_absent() -> None:
    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.raw_feedstock",
        {"Na": 1.0},
        source="feedstock",
        material_origin="feedstock",
    )
    _campaign_move_mol(
        ledger,
        "cleanup_capture",
        "process.raw_feedstock",
        "process.condensation_train",
        {"Na": 1.0},
        "C0",
    )
    sim = _sim(ledger)
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=0, campaign="C0", campaign_hour=0),
    )
    snapshot = ledger_snapshots_from_sim(sim)[0]
    snapshot.pop("material_origin_atom_moles_by_account")
    snapshot.pop("origin_attribution_methods_by_account")
    payload = build_yield_disposition(sim, (snapshot,))

    # Typed origin comes only from the live share book; historical snapshot
    # origin balances are not read by the report.
    assert _row(payload, "Na")["destination_fractions"][
        "cleanup_volatile_product"
    ] == pytest.approx(1.0)
    assert _row(payload, "Na")["attribution_method"] == "tracked"
    assert payload["closure"]["maximum_residual_fraction"] <= 5.0e-14


def test_condensation_campaign_origin_uses_live_species_share_book() -> None:
    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.raw_feedstock",
        {"Na": 0.4},
        source="cleanup feedstock Na",
        material_origin="feedstock",
    )
    ledger.load_external_mol(
        "process.reagent_inventory",
        {"Na": 0.6},
        source="main reagent Na",
        material_origin="reagent",
    )
    sim = _sim(ledger)
    _campaign_move_mol(
        ledger,
        "cleanup_capture",
        "process.raw_feedstock",
        "process.condensation_train",
        {"Na": 0.4},
        "C0",
    )
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=0, campaign="C0", campaign_hour=0),
    )
    _campaign_move_mol(
        ledger,
        "main_capture",
        "process.reagent_inventory",
        "process.condensation_train",
        {"Na": 0.6},
        "C2A",
    )
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=1, campaign="C2A", campaign_hour=0),
    )

    payload = build_yield_disposition(sim, ledger_snapshots_from_sim(sim))

    # Premise: campaign and origin are joint shares. C0 captures 0.4 mol of
    # pure feedstock Na and C2A captures 0.6 mol of pure reagent Na; units are
    # mol Na atoms. A later snapshot cannot relabel either captured portion.
    rows = [
        row for row in payload["terminal_species_streams"]
        if row["account"] == "process.condensation_train"
    ]
    assert {row["destination"]: row["terminal_mol"] for row in rows} == {
        "cleanup_volatile_product": pytest.approx(0.4),
        "product_condensed": pytest.approx(0.6),
    }
    assert {row["attribution_method"] for row in rows} == {"tracked"}
    assert _row(payload, "Na")["destination_fractions"][
        "cleanup_volatile_product"
    ] == pytest.approx(0.4)
    assert _row(payload, "Na")["destination_fractions"][
        "product_condensed"
    ] == pytest.approx(0.6)
    destination_feedstock_atoms = _row(payload, "Na")["destination_mol_atoms"]
    assert destination_feedstock_atoms["cleanup_volatile_product"] == pytest.approx(
        0.4, rel=0.0, abs=1.0e-15
    )
    assert destination_feedstock_atoms.get("product_condensed", 0.0) == 0.0
    assert payload["closure"]["maximum_residual_fraction"] <= 5.0e-14


def test_same_interval_pool_input_and_withdrawal_use_gross_counters() -> None:
    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.raw_feedstock",
        {"Na": 3.0},
        source="feedstock",
        material_origin="feedstock",
    )
    sim = _sim(ledger)
    _campaign_move_mol(
        ledger,
        "cleanup_capture",
        "process.raw_feedstock",
        "process.condensation_train",
        {"Na": 2.0},
        "C0",
    )
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=0, campaign="C0", campaign_hour=0),
    )
    _campaign_move_mol(
        ledger,
        "main_capture",
        "process.raw_feedstock",
        "process.condensation_train",
        {"Na": 1.0},
        "C2A",
    )
    ledger.move(
        "same_interval_withdrawal",
        "process.condensation_train",
        "terminal.offgas",
        {
            "Na": 0.6
            * resolve_species_formula("Na", ledger.registry)
            .molar_mass_kg_per_mol()
        },
    )
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=1, campaign="C2A", campaign_hour=0),
    )

    payload = build_yield_disposition(sim, ledger_snapshots_from_sim(sim))

    fractions = _row(payload, "Na")["destination_fractions"]
    # The 0.6 mol debit leaves the 2:1 campaign shares unchanged in the
    # remaining 2.4 mol pool: 1.6 cleanup and 0.8 main-sequence Na.
    assert fractions["cleanup_volatile_product"] == pytest.approx(1.6 / 3.0)
    assert fractions["product_condensed"] == pytest.approx(0.8 / 3.0)
    assert fractions["offgas_vented"] == pytest.approx(0.6 / 3.0)
    assert _row(payload, "Na")["attribution_method"] == "tracked"


def test_same_interval_withdrawal_before_input_preserves_event_order() -> None:
    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.raw_feedstock",
        {"Na": 3.0},
        source="feedstock",
        material_origin="feedstock",
    )
    sim = _sim(ledger)
    _campaign_move_mol(
        ledger,
        "cleanup_capture",
        "process.raw_feedstock",
        "process.condensation_train",
        {"Na": 2.0},
        "C0",
    )
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=0, campaign="C0", campaign_hour=0),
    )
    ledger.move(
        "same_interval_withdrawal",
        "process.condensation_train",
        "terminal.offgas",
        {
            "Na": 0.6
            * resolve_species_formula("Na", ledger.registry)
            .molar_mass_kg_per_mol()
        },
    )
    _campaign_move_mol(
        ledger,
        "main_capture",
        "process.raw_feedstock",
        "process.condensation_train",
        {"Na": 1.0},
        "C2A",
    )
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=1, campaign="C2A", campaign_hour=0),
    )

    payload = build_yield_disposition(sim, ledger_snapshots_from_sim(sim))

    fractions = _row(payload, "Na")["destination_fractions"]
    assert fractions["cleanup_volatile_product"] == pytest.approx(1.4 / 3.0)
    assert fractions["product_condensed"] == pytest.approx(1.0 / 3.0)
    assert fractions["offgas_vented"] == pytest.approx(0.6 / 3.0)
    assert _row(payload, "Na")["attribution_method"] == "tracked"


@pytest.mark.parametrize("dust_factor", (0.5, 1.0, 1.1))
def test_condensation_campaign_dust_is_pro_rata_without_commingling_refusal(
    dust_factor: float,
) -> None:
    main_mol = 1.0e6
    dust_mol = dust_factor * main_mol * AtomLedger().relative_tolerance
    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.raw_feedstock",
        {"Fe": main_mol + dust_mol},
        source="feedstock iron",
        material_origin="feedstock",
    )
    sim = _sim(ledger)
    iron_molar_kg = resolve_species_formula("Fe", {}).molar_mass_kg_per_mol()
    ledger.move(
        "cleanup_capture",
        "process.raw_feedstock",
        "process.condensation_train",
        {"Fe": dust_mol * iron_molar_kg},
    )
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=0, campaign="C0", campaign_hour=0),
    )
    ledger.move(
        "main_capture",
        "process.raw_feedstock",
        "process.condensation_train",
        {"Fe": main_mol * iron_molar_kg},
    )
    ledger.move(
        "main_withdrawal",
        "process.condensation_train",
        "terminal.offgas",
        {"Fe": 0.5 * iron_molar_kg},
    )
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=1, campaign="C2A", campaign_hour=0),
    )

    payload = build_yield_disposition(sim, ledger_snapshots_from_sim(sim))
    assert payload["closure"]["maximum_residual_fraction"] <= 5.0e-14
    assert _row(payload, "Fe")["attribution_method"] == "tracked"


def test_origin_unattributed_salami_sequence_refuses_cumulatively() -> None:
    charged_mol = 1000.0
    limit_mol = charged_mol * AtomLedger().relative_tolerance
    oxygen_molar_kg = resolve_species_formula(
        "O",
        {},
    ).molar_mass_kg_per_mol()
    piece_mol = 0.09 * limit_mol
    initial_balances = {
        f"process.unattributed_source_{index}": {
            "O": piece_mol * oxygen_molar_kg,
        }
        for index in range(12)
    }
    ledger = AtomLedger(initial_balances=initial_balances)
    ledger.load_external_mol(
        "process.cleaned_melt",
        {"O": charged_mol},
        source="feedstock O",
        material_origin="feedstock",
    )
    sim = _sim(ledger)
    for index in range(12):
        ledger.move(
            f"salami_input_{index}",
            f"process.unattributed_source_{index}",
            "process.condensation_train",
            {"O": piece_mol * oxygen_molar_kg},
        )
        capture_ledger_snapshot(
            sim,
            SimpleNamespace(
                hour=2 * index,
                campaign="C0" if index < 6 else "C2A",
                campaign_hour=index,
            ),
        )
        ledger.move(
            f"salami_withdrawal_{index}",
            "process.condensation_train",
            "terminal.offgas",
            {"O": piece_mol * oxygen_molar_kg},
        )
        capture_ledger_snapshot(
            sim,
            SimpleNamespace(
                hour=2 * index + 1,
                campaign="C0" if index < 6 else "C2A",
                campaign_hour=index,
            ),
        )

    events = ledger_snapshots_from_sim(sim)[-1]["gross_events"]
    withdrawals = [
        event["origin_unattributed_atom_moles"]["O"]
        for event in events
        if event["direction"] == "withdrawals"
    ]
    assert withdrawals == pytest.approx([piece_mol] * 12)
    assert math.fsum(withdrawals) == pytest.approx(1.08 * limit_mol)

    with pytest.raises(
        OriginUnresolvedError,
        match=r"cumulative origin_unattributed exceeds attribution limit for O",
    ):
        build_yield_disposition(sim, ledger_snapshots_from_sim(sim))


def test_origin_unattributed_recirculation_counts_unique_mass_once() -> None:
    charged_mol = 1000.0
    limit_mol = charged_mol * AtomLedger().relative_tolerance
    sodium_molar_kg = resolve_species_formula(
        "Na",
        {},
    ).molar_mass_kg_per_mol()
    unresolved_mol = 0.6 * limit_mol
    ledger = AtomLedger(
        initial_balances={
            "process.unattributed_source": {
                "Na": unresolved_mol * sodium_molar_kg,
            }
        }
    )
    ledger.load_external_mol(
        "process.cleaned_melt",
        {"O": charged_mol},
        source="feedstock O",
        material_origin="feedstock",
    )
    sim = _sim(ledger)
    for hour, (source, target) in enumerate(
        (
            ("process.unattributed_source", "process.condensation_train"),
            ("process.condensation_train", "process.recycle_buffer"),
            ("process.recycle_buffer", "process.condensation_train"),
            ("process.condensation_train", "terminal.offgas"),
        )
    ):
        ledger.move(
            f"cycle_{hour}",
            source,
            target,
            {"Na": unresolved_mol * sodium_molar_kg},
        )
        capture_ledger_snapshot(
            sim,
            SimpleNamespace(hour=hour, campaign="C0", campaign_hour=hour),
        )

    payload = build_yield_disposition(sim, ledger_snapshots_from_sim(sim))

    assert payload["origin_unattributed"][
        "cumulative_mol_atoms_by_element"
    ]["Na"] == pytest.approx(unresolved_mol)
    assert payload["origin_unattributed"][
        "terminal_mol_atoms_by_element"
    ]["Na"] == pytest.approx(unresolved_mol)


def test_ledger_relative_tolerance_has_no_one_mol_scale_floor() -> None:
    # Premise: the values are 1e-12 and 2e-12 mol, so the residual is 1e-12;
    # relative tolerance 1e-9 permits only 2e-21 mol and absolute allowance is
    # zero. Units are mol. Limit: max(|a|,|b|), not max(...,1), sets the scale.
    assert not _close_enough(1.0e-12, 2.0e-12, 0.0, 1.0e-9)


def test_origin_withdrawal_uses_relative_provenance_gate_not_atom_tolerance() -> None:
    """A physical atom tolerance cannot authorize an origin shortfall."""
    atom_tolerance_mol = 1.0e-6
    shortfall_mol_atoms = 0.5 * atom_tolerance_mol
    ledger = AtomLedger(
        account_policies=(
            AccountPolicy.reservoir(
                "reservoir.fo2_buffer",
                credit_limit_kg_by_species={"O2": 1.0},
            ),
        ),
        atom_tolerance_mol=atom_tolerance_mol,
    )
    ledger.load_external_mol(
        "reservoir.fo2_buffer",
        {"O2": 0.5},
        source="feedstock oxygen buffer",
        material_origin="feedstock",
    )
    before_kg = sum(ledger.total_kg_by_account().values())
    before_origins = ledger.origin_atom_moles_by_account()
    # Premise: the old physical allowance is 1e-6 mol O, but the provenance
    # gate is 5e-14 * 1.0 = 5e-14 mol O. The requested 5e-7 mol O shortfall
    # is 1e7 times that bound, so it must refuse. Units are mol O-atoms;
    # physical mass remains unchanged because projection fails before commit.
    with pytest.raises(OverdraftError):
        ledger.move(
            "origin_shortfall_beyond_relative_gate",
            "reservoir.fo2_buffer",
            "terminal.offgas",
            {
                "O2": (
                    0.5 + shortfall_mol_atoms / 2.0
                ) * resolve_species_formula(
                    "O2", {}
                ).molar_mass_kg_per_mol()
            },
        )
    assert sum(ledger.total_kg_by_account().values()) == pytest.approx(
        before_kg, rel=0.0, abs=0.0
    )
    assert ledger.origin_atom_moles_by_account() == before_origins


def test_origin_shortfall_invent_mutation_proof() -> None:
    """Physical atom tolerance cannot pad an intentionally mutated debit.

    This buffer withdrawal is a test-only shortfall mutation, not a production
    headspace overdraw; the typed refusal proves the origin gate is stricter.
    """
    atom_tolerance_mol = 1.0e-6
    shortfall_mol_atoms = 0.5 * atom_tolerance_mol
    # The requested O debit is 1.0000005 mol-atoms against 1.0 available.
    # Its 5e-7 shortfall is 1e7 times the 5e-14 relative origin gate, even
    # though it fits the wider 1e-6 physical atom tolerance; provenance must
    # refuse without changing the buffer. Units are mol O-atoms.
    assert shortfall_mol_atoms == pytest.approx(5.0e-7, rel=0.0, abs=0.0)
    ledger = AtomLedger(
        account_policies=(
            AccountPolicy.reservoir(
                "reservoir.fo2_buffer",
                credit_limit_kg_by_species={"O2": 1.0},
            ),
        ),
        atom_tolerance_mol=atom_tolerance_mol,
    )
    ledger.load_external_mol(
        "reservoir.fo2_buffer",
        {"O2": 0.5},
        source="feedstock oxygen buffer",
        material_origin="feedstock",
    )
    before_kg = ledger.total_kg_by_account()
    before_origins = ledger.origin_atom_moles_by_account()
    with pytest.raises(OverdraftError):
        ledger.move(
            "within_origin_tolerance_mutation",
            "reservoir.fo2_buffer",
            "terminal.offgas",
            {
                "O2": (
                    0.5 + shortfall_mol_atoms / 2.0
                ) * resolve_species_formula(
                    "O2", {}
                ).molar_mass_kg_per_mol()
            },
        )
    assert ledger.total_kg_by_account() == before_kg
    assert ledger.origin_atom_moles_by_account() == before_origins



def test_origin_withdrawal_beyond_ledger_atom_tolerance_raises_typed() -> None:
    atom_tolerance_mol = 1.0e-6
    ledger = AtomLedger(
        account_policies=(
            AccountPolicy.reservoir(
                "reservoir.fo2_buffer",
                credit_limit_kg_by_species={"O2": 1.0},
            ),
        ),
        atom_tolerance_mol=atom_tolerance_mol,
    )
    ledger.load_external_mol(
        "reservoir.fo2_buffer",
        {"O2": 0.5},
        source="feedstock oxygen buffer",
        material_origin="feedstock",
    )

    with pytest.raises(OverdraftError):
        ledger.move(
            "beyond_origin_tolerance",
            "reservoir.fo2_buffer",
            "terminal.offgas",
            {
                "O2": (
                    0.5
                    + 2.0 * atom_tolerance_mol / 2.0
                )
                * resolve_species_formula("O2", {}).molar_mass_kg_per_mol()
            },
        )

def test_ledger_pool_overdraw_preserves_gross_counters() -> None:
    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.pool",
        {"Na": 1.0},
        source="feedstock",
        material_origin="feedstock",
    )
    before = ledger.gross_account_flows()

    with pytest.raises(OverdraftError) as exc_info:
        ledger.move(
            "overdraw",
            "process.pool",
            "terminal.offgas",
            {
                "Na": (
                    1.1
                    * resolve_species_formula(
                        "Na",
                        {},
                    ).molar_mass_kg_per_mol()
                )
            },
        )

    # Account policy validates the physical balance before provenance
    # attribution; the failed debit must not alter gross flow counters.
    assert exc_info.value.__cause__ is None
    assert ledger.gross_account_flows() == before


def test_hour_rollback_snapshot_owns_gross_and_cumulative_state() -> None:
    from simulator.run_executor import _snapshot_atom_ledger

    ledger = AtomLedger()
    ledger.load_external(
        "process.raw_feedstock",
        {"Na": 1.0},
        source="feedstock",
        material_origin="feedstock",
    )
    snapshot = _snapshot_atom_ledger(ledger)
    assert snapshot.__dict__ == ledger.__dict__
    snapshot_flows = snapshot.gross_account_flows()
    snapshot_events = snapshot.gross_account_flow_events()
    snapshot_unattributed = (
        snapshot.cumulative_origin_unattributed_atom_moles()
    )

    # Premise: this test exercises the allowed full-pool roundoff boundary,
    # whose provenance gate is 5e-14 rather than the looser physical ledger
    # tolerance. Algebra: a 1 mol stock plus half that relative gate is
    # clipped to the existing 1 mol origin pool; both amounts are mol Na.
    # Limit: an overdraw beyond 5e-14 must still refuse.
    ledger.move(
        "later_mutation",
        "process.raw_feedstock",
        "process.condensation_train",
        {
            "Na": (
                1.0
                + 0.5 * POOL_WITHDRAWAL_RELATIVE_TOLERANCE
            )
        },
    )

    assert ledger.cumulative_origin_unattributed_atom_moles() == snapshot_unattributed
    assert snapshot.gross_account_flows() == snapshot_flows
    assert snapshot.gross_account_flow_events() == snapshot_events
    assert (
        snapshot.cumulative_origin_unattributed_atom_moles()
        == snapshot_unattributed
    )


def _refusal_sequence_session(
    refusal_count: int,
):
    from simulator.campaigns import CampaignHoldTargetRefusal
    from simulator.core import PyrolysisSimulator
    from simulator.state import CondensationTrain
    from simulator.session import SimSession

    ledger = AtomLedger()
    ledger.load_external(
        "process.raw_feedstock",
        {"Na": 1.0},
        source="feedstock",
        material_origin="feedstock",
    )
    sim = object.__new__(PyrolysisSimulator)
    # A terminal refusal reads the lazy condensation model after rollback.
    # Supply its construction inputs while leaving both models unbuilt.
    sim.setpoints = {}
    sim.vapor_pressure_catalog_data = {}
    sim.materials = None
    sim.species_formula_registry = {}
    sim.lab_geometry = None
    sim.train = CondensationTrain.create_default()
    sim._overhead_headspace_config = {}
    sim._overhead_condenser_geometry_config = {}
    sim._overhead_model = None
    sim._condensation_model = None
    sim._poisoned_hour = None
    sim._pending_shuttle_bakeout_cycle_increment = ""
    sim._chem_registry = {}
    sim._chem_kernel = object()
    sim._build_chemistry_kernel = lambda: object()
    sim.atom_ledger = ledger
    sim.melt = SimpleNamespace(hour=0)
    sim.record = SimpleNamespace(snapshots=[])
    sim.pending_decision = None
    sim.is_complete = lambda: False
    attempts = {"remaining_refusals": refusal_count}

    def step_one_hour():
        active_ledger = sim.atom_ledger
        active_ledger.move(
            "hourly_pool_capture",
            "process.raw_feedstock",
            "process.condensation_train",
            {
                "Na": (
                    1.0
                    + 0.5 * POOL_WITHDRAWAL_RELATIVE_TOLERANCE
                )
            },
        )
        active_ledger.load_external_mol(
            "process.reagent_added",
            {"O": 1.0},
            source="hourly reagent",
            material_origin="reagent",
        )
        if attempts["remaining_refusals"]:
            attempts["remaining_refusals"] -= 1
            raise CampaignHoldTargetRefusal(
                {"detail": "synthetic C6 terminal refusal"}
            )
        sim.melt.hour += 1
        return SimpleNamespace(hour=sim.melt.hour)

    sim._step_one_hour = step_one_hour
    session = SimSession()
    session._sim = sim
    session._build_per_hour_summary = lambda _sim, _snapshot: {}
    return session, sim


def test_session_multi_refusal_then_continue_matches_unattempted_hours() -> None:
    from simulator.accounting.ledger import snapshot_atom_ledger
    from simulator.campaigns import CampaignHoldTargetRefusal

    session, sim = _refusal_sequence_session(2)
    initial_ledger = snapshot_atom_ledger(sim.atom_ledger)

    for _ in range(2):
        with pytest.raises(CampaignHoldTargetRefusal):
            session.advance()
        assert sim.atom_ledger.__dict__ == initial_ledger.__dict__

    session.advance()
    baseline_session, baseline_sim = _refusal_sequence_session(0)
    baseline_session.advance()

    assert sim.atom_ledger.__dict__ == baseline_sim.atom_ledger.__dict__
    assert len(sim.atom_ledger.transitions) == 1
    assert len(sim.atom_ledger.gross_account_flow_events()) == 4


def test_run_executor_refusal_rollback_owns_all_ledger_state() -> None:
    from simulator.accounting.ledger import snapshot_atom_ledger
    from simulator.campaigns import CampaignHoldTargetRefusal
    from simulator.run_executor import RunExecutor

    session, sim = _refusal_sequence_session(0)
    initial_ledger = snapshot_atom_ledger(sim.atom_ledger)

    def refuse_directly():
        active_ledger = sim.atom_ledger
        active_ledger.move(
            "outer_snapshot_pool_capture",
            "process.raw_feedstock",
            "process.condensation_train",
            {"Na": 1.0},
        )
        active_ledger.load_external_mol(
            "process.reagent_added",
            {"O": 1.0},
            source="outer snapshot reagent",
            material_origin="reagent",
        )
        raise CampaignHoldTargetRefusal(
            {"detail": "synthetic executor terminal refusal"}
        )

    session.advance = refuse_directly
    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.status == "refused"
    assert sim.atom_ledger.__dict__ == initial_ledger.__dict__


def test_yield_disposition_state_persists_within_run_and_resets_between_runs() -> None:
    from pathlib import Path

    import yaml

    from simulator.core import PyrolysisSimulator
    from simulator.melt_backend.base import InternalAnalyticalBackend

    data_dir = Path(__file__).parent.parent / "data"
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        yaml.safe_load((data_dir / "setpoints.yaml").read_text()),
        yaml.safe_load((data_dir / "feedstocks.yaml").read_text()),
        yaml.safe_load((data_dir / "vapor_pressures.yaml").read_text()),
    )
    sim.load_batch("lunar_mare_low_ti", mass_kg=1.0)
    first_gross = sim.atom_ledger.gross_account_flows()
    first_events = sim.atom_ledger.gross_account_flow_events()
    first_unattributed = (
        sim.atom_ledger.cumulative_origin_unattributed_atom_moles()
    )
    sim.atom_ledger.load_external(
        "process.condensation_train",
        {"Na": 1.0},
        source="first-run flow",
        material_origin="feedstock",
    )
    # Premise: keep this test's synthetic dust within the provenance gate so
    # its purpose remains state persistence rather than a physical-tolerance
    # overdraw. Algebra: half of 5e-14*1 mol; units are mol Na. Larger excesses
    # are rejected by the origin pool allocator.
    sim.atom_ledger.move(
        "first_run_unattributed_dust",
        "process.condensation_train",
        "terminal.offgas",
        {
            "Na": (
                1.0
                + 0.5 * POOL_WITHDRAWAL_RELATIVE_TOLERANCE
            )
        },
    )
    assert sim.atom_ledger.gross_account_flows() != first_gross
    assert sim.atom_ledger.gross_account_flow_events() != first_events
    assert (
        sim.atom_ledger.cumulative_origin_unattributed_atom_moles()
        == first_unattributed
    )
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=0, campaign="C0", campaign_hour=0),
    )
    capture_ledger_snapshot(
        sim,
        SimpleNamespace(hour=1, campaign="C2A", campaign_hour=0),
    )
    assert len(ledger_snapshots_from_sim(sim)) == 2

    sim.load_batch("lunar_mare_low_ti", mass_kg=1.0)

    assert ledger_snapshots_from_sim(sim) == ()
    assert sim.atom_ledger.gross_account_flows() == first_gross
    assert sim.atom_ledger.gross_account_flow_events() == first_events
    assert (
        sim.atom_ledger.cumulative_origin_unattributed_atom_moles()
        == first_unattributed
    )


def test_native_metal_taps_remain_distinct_from_retained_metal_phase() -> None:
    ledger = AtomLedger()
    ledger.load_external(
        "process.metal_phase_bottom_pool",
        {"Fe": 1.0},
        source="feedstock bottom pool",
        material_origin="feedstock",
    )
    ledger.load_external(
        "process.metal_phase_float_layer",
        {"Si": 0.5},
        source="feedstock float layer",
        material_origin="feedstock",
    )
    ledger.load_external(
        "terminal.drain_tap_material",
        {"Fe": 0.25},
        source="feedstock drain tap",
        material_origin="feedstock",
    )

    payload = build_yield_disposition(_sim(ledger))

    fe = _row(payload, "Fe")["destination_fractions"]
    assert fe["metal_phase_retained"] == pytest.approx(0.8)
    assert fe["product_tapped"] == pytest.approx(0.2)
    si = _row(payload, "Si")["destination_fractions"]
    assert si["metal_phase_retained"] == pytest.approx(1.0)
    streams = payload["terminal_species_streams"]
    assert any(
        row["account"] == "process.metal_phase_bottom_pool"
        and row["species"] == "Fe"
        for row in streams
    )
    assert any(
        row["account"] == "process.metal_phase_float_layer"
        and row["species"] == "Si"
        for row in streams
    )


def test_stage0_salt_feed_is_dispositioned_as_cleanup_sequestered() -> None:
    account = "process.stage0_salt_feed"
    ledger = AtomLedger()
    ledger.load_external(
        account,
        {"FeSO4": 0.4, "CaSO4": 0.6},
        source="retained Stage 0 salts",
        material_origin="feedstock",
    )

    payload = build_yield_disposition(_sim(ledger))

    salt_streams = {
        stream["species"]: stream
        for stream in payload["terminal_species_streams"]
        if stream["account"] == account
    }
    assert set(salt_streams) == {"FeSO4", "CaSO4"}
    assert salt_streams["FeSO4"]["destination"] == "cleanup_sequestered"
    assert salt_streams["FeSO4"]["terminal_kg"] == pytest.approx(0.4)
    assert salt_streams["CaSO4"]["destination"] == "cleanup_sequestered"
    assert salt_streams["CaSO4"]["terminal_kg"] == pytest.approx(0.6)


def test_known_metal_staging_and_condensation_holdup_accounts_are_mapped() -> None:
    ledger = AtomLedger()
    ledger.load_external(
        "process.metal_phase",
        {"Fe": 1.0},
        source="feedstock metal staging",
        material_origin="feedstock",
    )
    ledger.load_external(
        "process.condensation_retained_holdup",
        {"SiO": 1.0},
        source="feedstock condensation holdup",
        material_origin="feedstock",
    )

    payload = build_yield_disposition(_sim(ledger))

    assert _row(payload, "Fe")["destination_fractions"][
        "metal_phase_retained"
    ] == pytest.approx(1.0)
    for element in ("Si", "O"):
        assert _row(payload, element)["destination_fractions"][
            "overhead_terminal_inventory"
        ] == pytest.approx(1.0)


@pytest.mark.parametrize(
    "account",
    ("process.future_mystery", "reservoir.reagent.future"),
)
def test_unknown_nonzero_terminal_account_fails_closed(account: str) -> None:
    ledger = AtomLedger()
    ledger.load_external(
        account,
        {"Fe": 2.0e-12},
        source="feedstock",
        material_origin="feedstock",
    )

    with pytest.raises(
        YieldDispositionError,
        match="unknown nonzero terminal account",
    ):
        build_yield_disposition(_sim(ledger))


@pytest.mark.parametrize(
    ("account", "species"),
    (
        ("reservoir.reagent.C", "C"),
        ("reservoir.reagent.K", "K"),
        ("reservoir.reagent.Mg", "Mg"),
        ("reservoir.reagent.Na", "Na"),
        ("process.c7_al_credit", "Al"),
    ),
)
def test_explicit_terminal_reagent_accounts_reconcile_outside_feedstock_yield(
    account: str,
    species: str,
) -> None:
    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.raw_feedstock",
        {"Fe": 1.0},
        source="feedstock",
        material_origin="feedstock",
    )
    ledger.load_external_mol(
        account,
        {species: 1.0},
        source="reagent",
        material_origin="reagent",
    )

    payload = build_yield_disposition(_sim(ledger))

    assert [row["element"] for row in payload["fraction_table"]["rows"]] == ["Fe"]
    reagent_row = next(
        row
        for row in payload["reagent_cycle"]["rows"]
        if row["element"] == species
    )
    assert reagent_row["input_mol_atoms"] == pytest.approx(
        reagent_row["terminal_excluded_mol_atoms"]
    )
    assert reagent_row["closure_residual_fraction"] == pytest.approx(0.0)
    assert any(
        row["account"] == account
        and row["destination"] == "charge_unprocessed"
        and row["species"] == species
        for row in payload["terminal_species_streams"]
    )


def test_authorized_reagent_debt_closes_yield_disposition() -> None:
    account = "reservoir.reagent.Na"
    molar_mass = resolve_species_formula("Na").molar_mass_kg_per_mol()
    policy = AccountPolicy.reservoir(account, {"Na": molar_mass})
    ledger = AtomLedger(account_policies=(policy,))
    ledger.load_external_mol(
        account,
        {"Na": 2.0},
        source="authorized reagent load",
        material_origin="reagent",
    )
    ledger.move(
        "authorized_three_mole_draw",
        account,
        "process.reagent_inventory",
        {"Na": 3.0 * molar_mass},
        material_origin="reagent",
    )

    payload = build_yield_disposition(_sim(ledger))
    reagent_row = next(
        row for row in payload["reagent_cycle"]["rows"]
        if row["element"] == "Na"
    )
    # Premise: the authorised credit line starts with 2 mol reagent Na, then
    # transfers 3 mol into the process inventory and records a signed -1 mol
    # reservoir balance. Algebra: 3 mol inventory + (-1 mol reservoir) = the
    # 2 mol input. Units are mol Na atoms; limit: only policy-authorised debt
    # is counted as signed reagent, while ordinary reservoirs cannot go below
    # zero.
    assert ledger.mol_by_account(account)["Na"] == pytest.approx(
        -1.0, rel=0.0, abs=0.0
    )
    assert reagent_row["input_mol_atoms"] == pytest.approx(
        2.0, rel=0.0, abs=0.0
    )
    assert reagent_row["terminal_excluded_mol_atoms"] == pytest.approx(
        2.0, rel=0.0, abs=0.0
    )
    assert reagent_row["closure_residual_fraction"] == pytest.approx(
        0.0, rel=0.0, abs=0.0
    )


def test_constructor_seeded_authorized_reagent_reservoir_closes_yield() -> None:
    account = "reservoir.reagent.Na"
    molar_mass = resolve_species_formula("Na").molar_mass_kg_per_mol()
    policy = AccountPolicy.reservoir(account, {"Na": molar_mass})
    ledger = AtomLedger(
        account_policies=(policy,),
        initial_balances={account: {"Na": 2.0 * molar_mass}},
    )

    payload = build_yield_disposition(_sim(ledger))
    reagent_row = next(
        row for row in payload["reagent_cycle"]["rows"]
        if row["element"] == "Na"
    )
    # Premise: constructor stock is an initial reagent input even though it
    # has no external-load event. Algebra: the policy classifies 2 mol Na as
    # reagent and the untouched reservoir exposes the same 2 mol at report
    # time. Units are mol Na atoms; limit: this applies to the configured
    # species credit line, not arbitrary accounts with a reagent-like name.
    assert reagent_row["input_mol_atoms"] == pytest.approx(
        2.0, rel=0.0, abs=0.0
    )
    assert reagent_row["terminal_excluded_mol_atoms"] == pytest.approx(
        2.0, rel=0.0, abs=0.0
    )
    assert reagent_row["closure_residual_fraction"] == pytest.approx(
        0.0, rel=0.0, abs=0.0
    )


def test_project_account_kg_records_dust_clamped() -> None:
    ledger = AtomLedger()
    ledger.load_external(
        "process.cleaned_melt",
        {"SiO2": 1.0},
        material_origin="feedstock",
    )
    # Inject a second species with display-only negative dust within tolerance.
    mm = resolve_species_formula("FeO", ledger.registry).molar_mass_kg_per_mol()
    dust_kg = -1.0e-16
    species_mol = dict(ledger.mol_by_account("process.cleaned_melt"))
    species_mol["FeO"] = dust_kg / mm
    ledger._balances["process.cleaned_melt"] = species_mol
    ledger._movement_scale_kg.setdefault("process.cleaned_melt", {})["FeO"] = 1.0

    dust: dict[str, float] = {}
    projected = ledger.project_account_kg(
        "process.cleaned_melt", dust_clamped_kg=dust
    )
    assert projected.get("SiO2", 0.0) > 0.0
    assert "FeO" not in projected
    assert dust.get("FeO", 0.0) < 0.0


def test_project_account_dust_clamp_mutation_proof() -> None:
    """Mutation proof: without dust_clamped_kg the forgiven dust is invisible."""
    ledger = AtomLedger()
    ledger.load_external(
        "process.cleaned_melt",
        {"SiO2": 1.0},
        material_origin="feedstock",
    )
    mm = resolve_species_formula("FeO", ledger.registry).molar_mass_kg_per_mol()
    species_mol = dict(ledger.mol_by_account("process.cleaned_melt"))
    species_mol["FeO"] = -1.0e-16 / mm
    ledger._balances["process.cleaned_melt"] = species_mol
    ledger._movement_scale_kg.setdefault("process.cleaned_melt", {})["FeO"] = 1.0

    silent = ledger.project_account_kg("process.cleaned_melt")
    dust: dict[str, float] = {}
    visible = ledger.project_account_kg(
        "process.cleaned_melt", dust_clamped_kg=dust
    )
    assert "FeO" not in silent and "FeO" not in visible
    assert dust.get("FeO", 0.0) < 0.0


def test_terminal_species_filter_does_not_apply_atom_epsilon_to_species_moles() -> None:
    from simulator.accounting.yield_disposition import _positive_species

    species_mol = {"Na": 1.0e-18, "SiO2": 1.0e-18}
    assert _positive_species(species_mol) == species_mol


def test_terminal_origin_dust_streams_and_summary_agree() -> None:
    ledger = AtomLedger()
    ledger.load_external(
        "process.cleaned_melt",
        {"SiO2": 1.0},
        material_origin="feedstock",
    )
    ledger._balances["process.overhead_gas"] = {
        "Na": 1.5e-18,
        "SiO2": 0.5e-18,
    }

    payload = build_yield_disposition(_sim(ledger))
    unattributed = payload["origin_unattributed"]
    assert unattributed["terminal_mol_atoms_by_element"] == {
        "Na": pytest.approx(1.5e-18),
        "O": pytest.approx(1.0e-18),
        "Si": pytest.approx(0.5e-18),
    }
    assert unattributed["terminal_mol_atoms_by_account"] == {
        "process.overhead_gas": {
            "Na": pytest.approx(1.5e-18),
            "O": pytest.approx(1.0e-18),
            "Si": pytest.approx(0.5e-18),
        }
    }
    overhead_streams = [
        row
        for row in payload["terminal_species_streams"]
        if row["account"] == "process.overhead_gas"
    ]
    assert overhead_streams
    assert all(
        row["origin_scope"] == "origin_unattributed"
        for row in overhead_streams
    )
