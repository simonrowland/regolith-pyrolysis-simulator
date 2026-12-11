from __future__ import annotations

import json
import math
import threading
from types import SimpleNamespace

import pytest

from simulator.accounting.exceptions import AccountingError, OriginUnresolvedError
from simulator.accounting.ledger import (
    AccountPolicy,
    AtomLedger,
    KNOWN_LEDGER_ACCOUNTS,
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
    assert species not in ledger._overhead_species_o_origin_moles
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
    assert ledger.origin_unattributed_atom_moles_by_account().get(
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

    remaining_mol = ledger.physical_mol_by_account(account)[species]
    book = ledger._overhead_species_o_origin_moles[species]
    # Premise: a 2e-14 mol physical remainder is a real partial debit, not a
    # full drain. Algebra: well-mixed pro-rata depletion leaves each origin at
    # its input fraction of the remainder. Units are mol O-atoms. Limit: this
    # checks molecular SiO provenance and does not infer a zero from tolerance.
    assert remaining_mol > 0.0
    assert book["feedstock"] == pytest.approx(
        remaining_mol * fractions["feedstock"], rel=1.0e-12, abs=1.0e-29
    )
    assert book["reagent"] == pytest.approx(
        remaining_mol * fractions["reagent"], rel=1.0e-12, abs=1.0e-29
    )
    assert ledger._overhead_species_o_unresolved_moles.get(species, 0.0) == 0.0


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

    remaining_mol = ledger.physical_mol_by_account(account)[species]
    book = ledger._overhead_species_na_origin_moles[species]
    na_atoms_per_molecule = float(formula.elements["Na"])
    # Premise: Na2 carries two Na atoms per molecule and its remaining
    # molecules retain the pre-debit origin fractions. Algebra multiplies
    # physical remainder [mol Na2] by 2 [mol Na-atoms/mol Na2] and each
    # dimensionless share. Limit: this near-full partial debit preserves its
    # positive residue; a true full drain clears the species book.
    assert remaining_mol > 0.0
    assert book["feedstock"] == pytest.approx(
        remaining_mol * na_atoms_per_molecule * fractions["feedstock"],
        rel=1.0e-12,
        abs=1.0e-29,
    )
    assert book["reagent"] == pytest.approx(
        remaining_mol * na_atoms_per_molecule * fractions["reagent"],
        rel=1.0e-12,
        abs=1.0e-29,
    )
    assert ledger._overhead_species_na_unresolved_moles.get(species, 0.0) == 0.0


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

    remaining_mol = ledger.physical_mol_by_account(account)[species]
    book = ledger._overhead_species_na_origin_moles[species]
    # Premise: a near-full partial Na draw leaves a positive species stock.
    # Algebra computes that remainder before subtracting the pro-rata origin
    # debit; Na has one atom per molecule, so units are mol Na-atoms. Limit: a
    # canonical full drain still removes the complete book.
    assert remaining_mol > 0.0
    assert book["feedstock"] == pytest.approx(
        remaining_mol * input_shares["feedstock"], rel=1.0e-12, abs=1.0e-29
    )
    assert book["reagent"] == pytest.approx(
        remaining_mol * input_shares["reagent"], rel=1.0e-12, abs=1.0e-29
    )
    assert ledger._overhead_species_na_unresolved_moles.get(species, 0.0) == 0.0


def test_near_full_mixed_retained_holdup_debit_preserves_pool_ratio():
    ledger = AtomLedger()
    account = CONDENSATION_RETAINED_HOLDUP_ACCOUNT
    species = "SiO"
    formula = resolve_species_formula(species, ledger.registry)
    input_shares = {"feedstock": 0.7, "reagent": 0.3}
    stock_mol = 1.0
    requested_debit_mol = stock_mol - 2.0e-14
    for origin, share in input_shares.items():
        ledger.load_external_mol(
            account,
            {species: stock_mol * share},
            source=f"retained SiO {origin}",
            material_origin=origin,
        )

    ledger.move(
        "near_full_retained_sio_debit",
        account,
        "terminal.offgas",
        {
            species: requested_debit_mol
            * formula.molar_mass_kg_per_mol()
        },
    )

    remaining_mol = ledger.physical_mol_by_account(account)[species]
    remaining_origins = ledger.origin_atom_moles_by_account()[account]["O"]
    unresolved = ledger.unresolved_origin_atom_moles_by_account().get(
        account, {}
    ).get("O", 0.0)
    # Premise: the 2e-14 mol remainder is a positive partial draw from a
    # well-mixed retained-vapor reservoir. Algebra assigns W*I_origin/sum(I)
    # to the debit and (stock-W)*I_origin/sum(I) to the remainder. Units are
    # mol O-atoms; limits are inlet-only, coproduct-only, and zero draws, where
    # all molecules keep their single origin and no bucket is consumed.
    assert remaining_mol > 0.0
    assert remaining_origins["feedstock"] == pytest.approx(
        remaining_mol * input_shares["feedstock"], rel=1.0e-12, abs=1.0e-29
    )
    assert remaining_origins["reagent"] == pytest.approx(
        remaining_mol * input_shares["reagent"], rel=1.0e-12, abs=1.0e-29
    )
    assert unresolved == 0.0
    assert ledger.origin_attribution_methods_by_account()[account]["O"] == (
        "pool_ratio"
    )


def test_cro3_species_origin_book_reanchors_each_commit_and_keeps_gate():
    ledger = AtomLedger()
    account = "process.overhead_gas"
    species = "CrO3"
    formula = resolve_species_formula(species, ledger.registry)
    ledger.load_external_mol(
        account,
        {species: 1.0},
        source="CrO3 species-book closure fixture",
        material_origin="feedstock",
    )

    # Premise: repeated species transfers can each round by a few ulps.
    # Algebra: every commit re-anchors the CrO3 O-origin sum to 3*n(CrO3),
    # preventing those bounded per-commit residues from accumulating. Units
    # are mol O-atoms. Limit: a single discrepancy above 5e-14 relative still
    # refuses instead of being scaled into a plausible origin allocation.
    step_mol = 1.0e-4
    molar_mass = formula.molar_mass_kg_per_mol()
    for index in range(100):
        ledger.move(
            f"cro3_origin_reanchor_{index}",
            account,
            "terminal.offgas",
            {species: step_mol * molar_mass},
        )
        physical_o = (
            3.0 * ledger.mol_by_account(account).get(species, 0.0)
        )
        tracked_o = math.fsum(
            ledger._overhead_species_o_origin_moles[species].values()
        ) + ledger._overhead_species_o_unresolved_moles.get(species, 0.0)
        assert tracked_o == pytest.approx(
            physical_o, rel=5.0e-14, abs=0.0
        )

    ledger._overhead_species_o_origin_moles[species]["feedstock"] *= (
        1.0 + 8.0e-14
    )
    with pytest.raises(
        OriginUnresolvedError,
        match="overhead species provenance is out of sync",
    ):
        ledger.transfer("cro3_single_commit_drift", (), ())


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
    ledger._origin_atom_moles[account]["Ti"]["feedstock"] -= 1.0e-10
    monkeypatch.setenv("REGOLITH_ORIGIN_INVARIANT", "1")

    # Premise: the opt-in check compares raw projected inventory before the
    # generic reconciler can rescale origins. Algebra: 1 mol physical Ti versus
    # (1-1e-10) mol tracked Ti differs by 1e-10 relative, above 5e-14. Units
    # are mol Ti-atoms. Limit: default-off runs do not pay for this scan.
    with pytest.raises(OriginUnresolvedError) as caught:
        ledger.transfer("invariant_transition", (), ())
    message = str(caught.value)
    assert "invariant_transition" in message
    assert "account=process.cleaned_melt" in message
    assert "element=Ti" in message
    assert "physical=1" in message and "tracked=" in message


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


def test_every_http_ledger_get_is_typed_and_byte_identical_read_only():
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


def test_http_ledger_transport_errors_return_json_error_body():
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
