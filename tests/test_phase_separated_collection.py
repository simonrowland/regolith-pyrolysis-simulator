"""Stage-3 topology and conservative silica admission (d-268, chunk 3)."""
from __future__ import annotations

import copy

import pytest

from simulator.account_ids import STAGE_COLLECTION_BACKING_ACCOUNTS
from simulator.campaigns import CampaignManager
from simulator.condensation import (
    CondensationModel, CondensationRouteResult, DepositionInputRefusal, Stage3SilicaExposureRefusal,
)
from simulator.condensation_routing import (
    K_TRAP_STAGE_KEY,
    NA_COLLECTOR_STAGE_KEY,
    STAGE_KEY_BY_NUMBER,
)
from simulator.config import load_config_bundle
from simulator.core import PyrolysisSimulator
from simulator.melt_backend.base import InternalAnalyticalBackend
from simulator.recipe import RecipePatch, RecipeSchema, RecipeValidationError
from simulator.state import CampaignPhase, CondensationTrain, EvaporationFlux, MeltState


def _model(route="divert", *, hard_gate=True):
    model = CondensationModel(CondensationTrain.create_default())
    model.hard_stage3_gate = hard_gate
    model.train.collection_route["stage3_route"] = route
    model.configure_operating_conditions(
        overhead_pressure_mbar=1.0,
        species_partial_pressures_mbar={"Na": 0.3, "K": 0.3, "SiO": 0.4},
        stage_area_m2_by_stage={str(i): 1.0 for i in range(8)},
    )
    return model


def _sim(setpoints=None):
    bundle = load_config_bundle()
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    return PyrolysisSimulator(
        backend, setpoints if setpoints is not None else bundle.setpoints,
        bundle.feedstocks, bundle.vapor_pressures,
    )


def _assert_stage3_single_stream_oxygen_basis(model, result, committed_o2_mol):
    from simulator.physical_constants import PA_PER_BAR

    partial_pressures = model.wall_species_partial_pressures_pa
    if committed_o2_mol == 0.0:
        # d-402: zero-flow O2 is N/A; a complete stream may omit it or carry
        # an explicit zero, but neither supplies oxygen to the reactive route.
        assert partial_pressures.get("O2", 0.0) == 0.0
        stream_po2_bar = 0.0
    else:
        assert "O2" in partial_pressures
        stream_po2_bar = partial_pressures["O2"] / PA_PER_BAR
    for reaction in result.stage3_reactive_alkali_by_species.values():
        available_o2_mol = reaction["available_oxygen_mol"]
        assert 0.0 <= available_o2_mol <= committed_o2_mol + 1e-15
        if committed_o2_mol == 0.0:
            assert available_o2_mol == 0.0
        assert reaction["stream_oxygen_mol"] == 0.0
        if stream_po2_bar == 0.0:
            assert reaction["pO2_bar"] == 0.0
        else:
            assert reaction["pO2_bar"] == pytest.approx(stream_po2_bar)
        if committed_o2_mol > 0.0:
            assert reaction["pO2_source"] == "stream_dalton_o2_partial"


def _reservation_remaining_mol(reservation, species_order):
    remaining = float(reservation["available_mol"])
    submitted = reservation["submitted_o2_debit_mol_by_species"]
    for species in species_order:
        debit = float(submitted.get(species, 0.0))
        assert debit <= remaining
        remaining -= debit
    return remaining


def _reserved_stage3_uptake_mol_by_species(reservation):
    return {
        str(consumer["species"]): 4.0 * float(consumer["reserved_mol"])
        for consumer in reservation["consumers"]
        if consumer["consumer"] == "stage3_reactive_alkali"
    }


@pytest.mark.parametrize("missing", [
    ("stage3_product_purity",), ("stage3_instantaneous_purity",),
    ("stage3_product_purity", "stage3_instantaneous_purity"),
])
def test_partial_constructor_inherits_owned_collection_purity(missing):
    defaults = load_config_bundle().setpoints
    setpoints = copy.deepcopy(defaults)
    for field in missing:
        del setpoints["condensation_train"][field]
    sim = _sim(setpoints)
    for field in missing:
        assert sim.train.collection_route[field] == defaults['condensation_train'][field]


def test_divert_excludes_silica_from_stage_walls_supply_and_sampling():
    model = _model()
    result = model.route(EvaporationFlux({"Na": 1.0, "K": 1.0, "SiO": 1.0}),
                         MeltState(temperature_C=1650))
    assert 3 not in result.condensed_by_stage_species
    active = model.active_pipe_segments
    assert [s.name for s in active] == [
        "stage_0_to_stage_1", "stage_1_to_stage_2", "stage_2_to_stage_4_bypass",
        "stage_4_to_stage_5", "stage_5_to_stage_6", "stage_6_to_stage_7",
    ]
    assert all(s.liner_material != "fused_silica_baffles" for s in active)
    assert "stage_2_to_stage_4_bypass" in {
        s.name for s in model._mixed_temperature_wall_candidate_segments("SiO")}
    assert set(model.wall_species_partial_pressures_pa_by_segment) <= {
        segment.name for segment in active
    }
    assert not any("stage_3" in name for name in result.wall_deposit_by_segment_species)
    for species in ("Na", "K", "SiO"):
        assert (result.condensed_for_species(species)
                + result.wall_deposit_by_species.get(species, 0.0)
                + result.remaining_by_species.get(species, 0.0)
                + result.retained_in_source_by_species.get(species, 0.0)) == pytest.approx(1.0)


def test_open_zero_alkali_sio_window_reaches_stage3(monkeypatch):
    model = _model("through", hard_gate=False)
    evaluated = []
    original = model._condensation_efficiency

    def efficiency(**kwargs):
        evaluated.append((kwargs["species"], kwargs["stage"].stage_number,
                          kwargs["available_kg"]))
        return original(**kwargs)

    monkeypatch.setattr(model, "_condensation_efficiency", efficiency)
    model.route(EvaporationFlux({"SiO": 1.0}), MeltState(temperature_C=1650))
    assert any(sp == "SiO" and stage == 3 and kg > 0 for sp, stage, kg in evaluated)
    assert "stage_2_to_stage_4_bypass" not in {s.name for s in model.active_pipe_segments}


def test_diverted_alkali_sio_numeric_pin():
    """Pin the merged bypass route while the silica cartridge is isolated.

    d-402 segment equilibrium moves 0.03998600 kg SiO from the K trap
    (0.04031619 to 0.00033019 kg) to the warmer Na collector (0.95968381
    to 0.99966981 kg); Na and K remain on the diverted collector/trap route.
    """
    model = _model("divert", hard_gate=False)
    result = model.route(
        EvaporationFlux({"SiO": 1.0, "Na": 0.0007, "K": 0.0001}),
        MeltState(temperature_C=1650, pO2_mbar=1e-5),
    )
    assert 3 not in result.condensed_by_stage_species

    def hexes(bucket):
        return {sp: kg.hex() for sp, kg in bucket.items()}

    assert hexes(result.capture_kg_by_stage_identity[(4, 0)]) == {
        "SiO": "0x1.ffd4b8a80a760p-1",
    }
    assert hexes(result.capture_kg_by_stage_identity[(4, 1)]) == {
        "SiO": "0x1.5a3abfac50000p-12",
        "Na": "0x1.6f0068d952e7bp-11",
        "K": "0x1.a36d94567e17ep-14",
    }
    assert hexes(result.capture_kg_by_stage_identity[(5, 0)]) == {
        "Na": "0x1.7f493af82d14fp-43",
        "K": "0x1.311c0b771993cp-31",
    }
    assert hexes(result.capture_kg_by_stage_identity[(6, 0)]) == {
        "Na": "0x1.72f70896c9c37p-44",
        "K": "0x1.cd403db064ac0p-38",
    }
    # The public map is keyed by stage key. Stage number 4 is the sum of
    # the Na collector and the K trap, the two surfaces that share it.
    stage4 = {}
    for stage_key in (NA_COLLECTOR_STAGE_KEY, K_TRAP_STAGE_KEY):
        for species, kg in result.condensed_by_stage_species.get(stage_key, {}).items():
            stage4[species] = stage4.get(species, 0.0) + kg
    assert hexes(stage4) == {
        "SiO": "0x1.0000000000000p+0",
        "Na": "0x1.6f0068d952e7bp-11",
        "K": "0x1.a36d94567e17ep-14",
    }
    all_captured = {}
    for bucket in result.condensed_by_stage_species.values():
        for species, kg in bucket.items():
            all_captured[species] = all_captured.get(species, 0.0) + kg
    assert hexes(all_captured) == {
        "SiO": "0x1.0000000000000p+0",
        "Na": "0x1.6f0068db8bac7p-11",
        "K": "0x1.a36e2eb1c4112p-14",
    }
    assert hexes(result.remaining_by_species) == {
        "SiO": "0x0.0p+0",
        "Na": "0x1.78dc12b000000p-68",
        "K": "0x1.0d968ba000000p-57",
    }


def test_evaporation_overhead_source_numeric_pin():
    """Pin the existing shared source projection before consolidating it."""
    source = _sim()._project_evaporation_overhead_source_mol_hr(
        {"SiO": 1.0, "Na": 0.0007, "K": 0.0001}, {})
    assert {sp: mol.hex() for sp, mol in source.items()} == {'SiO': '0x1.6af1875a0e72ap+4', 'O2': '0x1.6af1875a0e72bp+3', 'Na': '0x1.f2dd8993f4497p-6', 'K': '0x1.4f3cb1669146ep-9'}


@pytest.mark.parametrize("sio_kg,retained", [
    (1.179680414706, 3.86523814998e-9),
    (5.133267625024, 3.17585413112e-9),
    (5.806568174578, 3.23181618178e-9),
])
def test_stage3_same_hour_forecast_oxygen_does_not_enter_committed_budget(sio_kg, retained):
    model = _model("through", hard_gate=False)
    model.retained_vapor_mol = {"O2": retained}
    melt = MeltState(temperature_C=1750)
    melt.oxygen_reservoir.headspace_ledger_pO2_bar = 1e-8
    result = model.route(EvaporationFlux({"SiO": sio_kg, "Na": 0.0007, "K": 0.0001}), melt)
    reservation = result.reserve_overhead_oxygen(
        retained, species_order=result.wall_route_species_order,
    )
    reactions = result.stage3_reactive_alkali_by_species
    _assert_stage3_single_stream_oxygen_basis(model, result, retained)
    # This real same-hour source projection is evidence only; it is not part
    # of the committed O2 available to this route.
    forecast_o2_mol = _sim()._project_evaporation_overhead_source_mol_hr(
        {"SiO": sio_kg}, {},
    ).get("O2", 0.0)
    assert forecast_o2_mol > retained
    for reaction in reactions.values():
        assert reaction["uptake_mol"] <= reaction["transport_uptake_mol"] + 1e-15
        assert reaction["oxygen_debit_mol"] == pytest.approx(reaction["uptake_mol"] / 4.0)
    assert reservation["available_mol"] == retained
    assert _reservation_remaining_mol(
        reservation, result.wall_route_species_order,
    ) >= 0.0
    reserved_stage3_uptake_mol = sum(
        _reserved_stage3_uptake_mol_by_species(reservation).values()
    )
    assert reserved_stage3_uptake_mol <= 4 * retained + 1e-15


def test_stage3_coproduct_pressure_uses_measured_vapor_carrier_dilution():
    from simulator.accounting.formulas import resolve_species_formula
    from simulator.physical_constants import PA_PER_BAR
    model = _model("through", hard_gate=False)
    rates = {"SiO": 1.0, "Na": 0.0007, "K": 0.0001}
    mol = {sp: kg / resolve_species_formula(sp).molar_mass_kg_per_mol()
           for sp, kg in rates.items()}
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={sp: 0.4 * n / mol["SiO"] for sp, n in mol.items()},
    )
    model.retained_vapor_mol = {"O2": 1e-7}
    melt = MeltState(temperature_C=1650)
    melt.oxygen_reservoir.headspace_ledger_pO2_bar = 1e-8
    result = model.route(EvaporationFlux(rates), melt)
    stream_po2_bar = model.wall_species_partial_pressures_pa["O2"] / PA_PER_BAR
    assert stream_po2_bar > 0.0
    _assert_stage3_single_stream_oxygen_basis(model, result, 1e-7)


def test_stage3_committed_overhead_o2_drives_favourability_from_stream_once():
    from simulator.physical_constants import PA_PER_BAR

    sim = _sim()
    sim.load_batch("lunar_mare_low_ti", mass_kg=1.0)
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas", {"O2": 0.5}, material_origin="reagent",
    )
    sim._refresh_oxygen_reservoir_transport_pO2_for_vapor()
    assert sim.melt.oxygen_reservoir.headspace_ledger_pO2_bar > 0.0

    model = _model("through", hard_gate=False)
    committed_overhead = sim.atom_ledger.physical_mol_by_account("process.overhead_gas")
    assert committed_overhead["O2"] == pytest.approx(0.5)
    model.retained_vapor_mol = dict(committed_overhead)
    result = model.route(
        EvaporationFlux({"SiO": 1.0, "Na": 0.0007, "K": 0.0001}), sim.melt,
    )

    reaction = result.stage3_reactive_alkali_by_species["Na"]
    stream_po2_bar = model.wall_species_partial_pressures_pa["O2"] / PA_PER_BAR
    assert model.retained_vapor_mol["O2"] == pytest.approx(0.5)
    assert stream_po2_bar > 0.0
    _assert_stage3_single_stream_oxygen_basis(model, result, 0.5)
    assert reaction["pO2_bar"] == pytest.approx(stream_po2_bar)
    assert reaction["pO2_source"] == "stream_dalton_o2_partial"
    assert reaction["log_Q_over_K"] is not None


def test_stage3_shared_oxygen_split_is_order_independent(monkeypatch):
    import simulator.evaporation as source_owner
    # Isolate carried-in oxidant competition from the newly evolved stream.
    monkeypatch.setattr(source_owner, "_project_evaporation_overhead_source_mol_hr",
                        lambda *args, **kwargs: {}, raising=False)
    oxygen_mol = 9.3988
    results = []
    for order in (("Na", "K"), ("K", "Na")):
        model = _model("through", hard_gate=False)
        # Premise: 4 M(g) + O2 -> 2 M2O, so combined reactive demand is
        # (Na uptake + K uptake) / 4 mol O2. The upstream SiO booking and the
        # Na/K walk share one batch factor; neither receives a first-come
        # oxygen allocation.
        model.retained_vapor_mol = {"O2": oxygen_mol}
        model.pipe_segments = []
        melt = MeltState(temperature_C=1650)
        melt.oxygen_reservoir.headspace_ledger_pO2_bar = 1e-8
        rates = {"SiO": 1.0, **{sp: {"Na": 0.0007, "K": 0.0001}[sp] for sp in order}}
        result = model.route(EvaporationFlux(rates), melt)
        result.reserve_overhead_oxygen(
            oxygen_mol, species_order=result.wall_route_species_order,
        )
        _assert_stage3_single_stream_oxygen_basis(model, result, oxygen_mol)
        results.append(result)
    uptake_by_order = [
        _reserved_stage3_uptake_mol_by_species(result.overhead_o2_reservation)
        for result in results
    ]
    assert set(uptake_by_order[0]) == {"Na", "K"}
    assert set(uptake_by_order[1]) == {"Na", "K"}
    for species, minimum_material_uptake_mol in (("Na", 1e-2), ("K", 1e-3)):
        first = uptake_by_order[0][species]
        second = uptake_by_order[1][species]
        assert first > minimum_material_uptake_mol
        assert second > minimum_material_uptake_mol
        uptake_abs_tolerance = 1e-12 * max(abs(first), abs(second), 1e-30)
        assert first == pytest.approx(
            second, rel=1e-12, abs=uptake_abs_tolerance,
        )
    for result in results:
        reactions = result.stage3_reactive_alkali_by_species
        reservation = result.overhead_o2_reservation
        assert reservation["f"] < 1.0
        for consumer in reservation["consumers"]:
            assert consumer["reserved_mol"] == (
                consumer["demanded_mol"] * reservation["f"]
            )
        available_o2_mol = reactions["Na"]["available_oxygen_mol"]
        available_abs_tolerance = 1e-12 * max(abs(available_o2_mol), 1e-30)
        assert reactions["K"]["available_oxygen_mol"] == pytest.approx(
            available_o2_mol, rel=1e-12, abs=available_abs_tolerance,
        )
        oxygen_remaining_mol = _reservation_remaining_mol(
            reservation, result.wall_route_species_order,
        )
        oxygen_debit_mol = oxygen_mol - oxygen_remaining_mol
        assert oxygen_remaining_mol >= 0.0
        assert oxygen_debit_mol == pytest.approx(oxygen_mol, rel=1e-12)
        reserved_stage3_uptake = _reserved_stage3_uptake_mol_by_species(
            reservation,
        )
        for species, reaction in reactions.items():
            assert reserved_stage3_uptake[species] < (
                reaction["transport_uptake_mol"]
            )
            transport_abs_tolerance = 1e-12 * max(
                abs(reaction["transport_uptake_mol"]), 1e-30,
            )
            assert reaction["uptake_mol"] <= (
                reaction["transport_uptake_mol"] + transport_abs_tolerance
            )
            reaction_debit_abs_tolerance = 1e-12 * max(
                abs(reaction["oxygen_debit_mol"]), 1e-30,
            )
            assert reaction["oxygen_debit_mol"] == pytest.approx(
                reaction["uptake_mol"] / 4.0,
                rel=1e-12,
                abs=reaction_debit_abs_tolerance,
            )


@pytest.mark.parametrize(
    ("po2_bar", "expected_favoured"),
    [
        (1e-8, True),
        (1.06560249466e-25, False),
    ],
)
def test_stage3_na_gate_matches_liquid_activity_reference(
    monkeypatch, po2_bar, expected_favoured,
):
    import simulator.evaporation as source_owner

    monkeypatch.setattr(source_owner, "_project_evaporation_overhead_source_mol_hr",
                        lambda *args, **kwargs: {})
    model = _model("through", hard_gate=False)
    model.retained_vapor_mol = {"O2": 1.0}
    po2_mbar = po2_bar * 1000.0
    model.configure_operating_conditions(
        overhead_pressure_mbar=1.0,
        species_partial_pressures_mbar={
            "Na": 0.3, "K": 0.3, "SiO": 0.4 - po2_mbar, "O2": po2_mbar,
        },
    )
    melt = MeltState(temperature_C=1650)
    melt.oxygen_reservoir.headspace_ledger_pO2_bar = 1e-8
    result = model.route(EvaporationFlux({"SiO": 1.0, "Na": 0.0007, "K": 0.0001}), melt)
    reaction = result.stage3_reactive_alkali_by_species["Na"]
    _assert_stage3_single_stream_oxygen_basis(model, result, 1.0)

    # Independent expected signs use the liquid Na2O Gibbs basis owned by
    # ellingham_thermo (NIST-JANAF Na-013): the 1e-8 bar case has ln(Q/K)
    # about -38.972, while 1.0656e-25 bar (near the log-pressure midpoint)
    # has ln(Q/K) about +0.252. Keep the signs explicit instead of
    # repeating the production log(Q/K) expression in this test.
    assert reaction["log_Q_over_K"] is not None
    assert reaction["pO2_bar"] > 0.0
    assert reaction["favoured"] is expected_favoured


def test_stage3_k_evaluation_flags_missing_liquid_reference():
    model = _model("through", hard_gate=False)
    result = model.route(EvaporationFlux({"SiO": 1.0, "Na": 0.0007, "K": 0.0001}), MeltState())
    notice = result.stage3_reactive_alkali_by_species["K"]["reference_state_notice"]
    assert notice["status"] == "authority_extrapolated"
    assert notice["message"] == ("reference-state mismatch: pure-liquid KO0.5 activity vs crystalline K2O dG; "
                                 "no K2O fusion data; authority extrapolated")


@pytest.mark.parametrize("order", [("SiO", "Na", "K"), ("Na", "K", "SiO")])
def test_same_hour_zero_retained_oxygen_kernel_capture_closes(order, monkeypatch):
    from simulator.accounting.formulas import resolve_species_formula
    sim = _sim()
    sim.load_batch("lunar_mare_low_ti", mass_kg=1000.0)
    sim.campaign_mgr.overrides["C0"] = {"stage3_route": "through"}
    model = _model("through", hard_gate=False)
    model.train = sim.train
    sim._condensation_model = model
    # A stale ledger pO2 must not supply oxygen to the fresh Dalton stream.
    sim.melt.oxygen_reservoir.headspace_ledger_pO2_bar = 1e-8
    assert not sim.atom_ledger.physical_mol_by_account("process.overhead_gas").get("O2", 0)
    rates = {sp: {"SiO": 1.0, "Na": 0.0007, "K": 0.0001}[sp] for sp in order}
    from dataclasses import replace
    original_route = model.route
    routed_results = []

    def force_commit_order(flux, melt):
        result = replace(original_route(flux, melt), wall_route_species_order=order)
        routed_results.append(result)
        return result

    monkeypatch.setattr(model, "route", force_commit_order)
    first = len(sim.atom_ledger.transitions)
    sim._route_to_condensation(EvaporationFlux(rates))
    result = routed_results[-1]
    _assert_stage3_single_stream_oxygen_basis(model, result, 0.0)
    assert all(reaction["uptake_mol"] == 0.0
               for reaction in result.stage3_reactive_alkali_by_species.values())
    transitions = sim.atom_ledger.transitions[first:]
    for transition in transitions:
        transition.validate_conservation(sim.species_formula_registry)
    stage3 = sim.train.stages[3].collected_kg
    oxide_mol = sum(stage3.get(sp, 0) / resolve_species_formula(sp).molar_mass_kg_per_mol()
                    for sp in ("Na2O", "K2O"))
    assert oxide_mol == 0.0
    # SiO2 -> SiO + 1/2 O2 is the sole gas-side oxygen source here.
    expected_source = 0.5 / resolve_species_formula("SiO").molar_mass_kg_per_mol()
    oxygen_left = sim.atom_ledger.physical_mol_by_account("process.overhead_gas").get("O2", 0)
    assert oxygen_left + 0.5 * oxide_mol == pytest.approx(expected_source, rel=1e-12)


@pytest.mark.parametrize("oxygen_mol", [20.0, 1e-7, 0.0])
def test_admitted_alkali_parcel_requires_reactive_stage3_uptake(oxygen_mol, monkeypatch):
    import simulator.evaporation as source_owner
    monkeypatch.setattr(source_owner, "_project_evaporation_overhead_source_mol_hr",
                        lambda *args, **kwargs: {})

    model = _model("through", hard_gate=False)
    model.retained_vapor_mol = {"O2": oxygen_mol}
    # Isolate the Stage-3 reactive sink from earlier wall reactions spending
    # the same committed oxygen parcel.
    model.pipe_segments = []
    # A zero incoming-sweep command does not make committed overhead O2 vanish.
    melt = MeltState(temperature_C=1650, pO2_mbar=0.0)
    melt.oxygen_reservoir.headspace_ledger_pO2_bar = 1e-8
    result = model.route(
        EvaporationFlux({"SiO": 1.0, "Na": 0.0007, "K": 0.0001}),
        melt,
    )
    reservation = result.reserve_overhead_oxygen(
        oxygen_mol, species_order=result.wall_route_species_order,
    )
    _assert_stage3_single_stream_oxygen_basis(model, result, oxygen_mol)
    assert model.train.collection_route["stage3_route"] == "through"
    assert model.last_stage3_route_diagnostic["capture_purity"] >= 0.98
    uptake_mol = _reserved_stage3_uptake_mol_by_species(reservation)
    if oxygen_mol == 0.0:
        assert sum(uptake_mol.values()) == 0.0
    elif oxygen_mol == 20.0:
        # 1 kg SiO is 22.7 mol; its 0.5 mol O2/mol oxidative leg can use
        # about 11.3 mol, so 20 mol also leaves a committed alkali budget.
        assert all(mol > 0.0 for mol in uptake_mol.values())
        assert sum(
            consumer["reserved_mol"]
            for consumer in reservation["consumers"]
            if consumer["consumer"] == "stage3_reactive_alkali"
        ) <= oxygen_mol
    else:
        # 4 M + O2 -> 2 M2O: one mol O2 can bind four mol alkali atoms.
        assert sum(uptake_mol.values()) <= 4.0 * oxygen_mol


def test_vanishing_stream_oxygen_disables_reaction_despite_stale_headspace_pO2(monkeypatch):
    import simulator.evaporation as source_owner
    monkeypatch.setattr(source_owner, "_project_evaporation_overhead_source_mol_hr",
                        lambda *args, **kwargs: {})
    model = _model("through", hard_gate=False)
    model.retained_vapor_mol = {"O2": 0.0}
    melt = MeltState(temperature_C=1650, pO2_mbar=1e-5)
    # Exercise the zero-stream limit even if the independent ledger field is stale.
    melt.oxygen_reservoir.headspace_ledger_pO2_bar = 1e-203
    result = model.route(
        EvaporationFlux({"SiO": 1.0, "Na": 0.0007, "K": 0.0001}),
        melt,
    )
    _assert_stage3_single_stream_oxygen_basis(model, result, 0.0)
    assert all(not r['favoured'] and r['log_Q_over_K'] is None
               for r in result.stage3_reactive_alkali_by_species.values())
    stage3 = result.condensed_by_stage_species[STAGE_KEY_BY_NUMBER[3]]
    assert stage3.get('Na', 0.0) == 0.0
    assert stage3.get('K', 0.0) == 0.0


@pytest.mark.parametrize('oxygen_mol', [20.0, 1e-7, 0.0])
def test_reactive_stage3_kernel_commit_closes_atoms_and_projects_oxide(oxygen_mol, monkeypatch):
    import simulator.evaporation as source_owner
    monkeypatch.setattr(source_owner, "_project_evaporation_overhead_source_mol_hr",
                        lambda *args, **kwargs: {})
    from simulator.accounting.formulas import resolve_species_formula
    from simulator.condensation import stage_purity_report

    sim = _sim()
    sim.load_batch('lunar_mare_low_ti', mass_kg=1.0)
    sim.campaign_mgr.overrides['C0'] = {'stage3_route': 'through'}
    sim.atom_ledger.load_external_mol('process.overhead_gas', {'O2': oxygen_mol},
                                      material_origin='reagent')
    model = _model('through', hard_gate=False)
    model.train = sim.train
    # Keep this atom-closure case focused on Stage 3's committed O2 debit.
    model.pipe_segments = []
    sim._condensation_model = model
    sim.melt.pO2_mbar = 0.0
    sim.melt.oxygen_reservoir.headspace_ledger_pO2_bar = (
        1e-8 if oxygen_mol else 1e-203
    )
    model = sim.condensation_model
    flux = EvaporationFlux({'SiO': 1.0, 'Na': 0.0007, 'K': 0.0001})
    result = model.route(flux, sim.melt)
    _assert_stage3_single_stream_oxygen_basis(model, result, oxygen_mol)
    bypass = _model('divert', hard_gate=False).route(flux, sim.melt)
    assert sim.train.collection_route['stage3_route'] == 'through'
    registry = sim.species_formula_registry
    sim.atom_ledger.load_external_mol('process.overhead_gas', {
        sp: kg / resolve_species_formula(sp, registry).molar_mass_kg_per_mol()
        for sp, kg in flux.species_kg_hr.items()}, material_origin='reagent')
    first_transition = len(sim.atom_ledger.transitions)
    for sp, rate in flux.species_kg_hr.items():
        metadata = dict(sim.vapor_pressures['metals'].get(sp)
                        or sim.vapor_pressures['oxide_vapors'].get(sp) or {})
        credited = sim._dispatch_condensation_route(
            sp, rate - result.remaining_by_species[sp], metadata, result)
        sim._project_routed_condensate(result, sp, credited, metadata)
    for transition in sim.atom_ledger.transitions[first_transition:]:
        transition.validate_conservation(registry)
        debit_atoms = transition.debit_atom_moles(registry)
        credit_atoms = transition.credit_atom_moles(registry)
        for element in set(debit_atoms) | set(credit_atoms):
            debit_mol = debit_atoms.get(element, 0.0)
            credit_mol = credit_atoms.get(element, 0.0)
            atom_abs_tolerance = 1e-12 * max(
                abs(debit_mol), abs(credit_mol), 1e-30,
            )
            assert debit_mol == pytest.approx(
                credit_mol, rel=1e-12, abs=atom_abs_tolerance,
            )
    if oxygen_mol == 1e-7:
        reservation = result.overhead_o2_reservation
        assert reservation is not None
        assert 0.0 < reservation["f"] < 1.0
        stage3_evidence = model.last_stage3_route_diagnostic[
            "reactive_alkali_silica"
        ]
        operating_wall_bookings = model.operating_history[-1].get(
            "wall_reaction_booking_by_species", {}
        )
        for species, reaction in result.stage3_reactive_alkali_by_species.items():
            transition = next(
                transition for transition in sim.atom_ledger.transitions[first_transition:]
                if transition.name == f"condense_{species}"
            )
            overhead_lot = next(
                lot for lot in transition.debits
                if lot.account == "process.overhead_gas"
            )
            committed_plan = overhead_lot.meta["stage3_reactive_alkali"]
            for key in ("uptake_mol", "oxygen_debit_mol", "oxide_product_mol"):
                assert committed_plan[key] == reaction[key]
            assert stage3_evidence[species] == reaction
            oxide = reaction["oxide_species"]
            committed_oxide_kg = sum(
                lot.species_kg.get(oxide, 0.0)
                for lot in transition.credits
                if lot.account == "process.condensation_train"
            )
            assert reaction["committed_products_kg"] == {
                oxide: committed_oxide_kg,
            }
            supply_flag = next(
                flag for flag in overhead_lot.meta["flags"]
                if flag["code"] == "overhead_o2_supply_limited"
            )
            assert supply_flag["f"] == reservation["f"]
            assert sim._transition_species_mol(
                transition,
                side="debits",
                account="process.overhead_gas",
                species="O2",
            ) == reservation["submitted_o2_debit_mol_by_species"][species]
            if species in result.wall_reaction_booking_by_species:
                booking = result.wall_reaction_booking_by_species[species]
                assert overhead_lot.meta["wall_reaction_booking"] == booking
                assert operating_wall_bookings[species] == booking
    stage3 = sim.train.stages[3].collected_kg
    oxide_mol = sum(stage3.get(oxide, 0.0) / resolve_species_formula(
        oxide, registry).molar_mass_kg_per_mol() for oxide in ('Na2O', 'K2O'))
    # For 4 M + O2 -> 2 M2O, the oxide projection spends one O2 per two
    # formula units. The Stage-3 debit stays within the post-wall committed
    # budget; upstream wall consumption is accounted in its own transitions.
    stage3_oxygen_debit_mol = sum(
        reaction["oxygen_debit_mol"]
        for reaction in result.stage3_reactive_alkali_by_species.values()
    )
    assert stage3_oxygen_debit_mol <= oxygen_mol
    actual_stage3_o2_debit_mol = sum(
        sim._transition_species_mol(
            transition,
            side='debits',
            account='process.overhead_gas',
            species='O2',
        )
        for transition in sim.atom_ledger.transitions[first_transition:]
        if transition.name in {'condense_Na', 'condense_K'}
    )
    assert not stage3.get('Na', 0.0) and not stage3.get('K', 0.0)
    for sp in ('Na', 'K', 'Na2O', 'K2O', 'Si', 'SiO', 'SiO2'):
        projected = sum(stage.collected_kg.get(sp, 0.0) for stage in sim.train.stages)
        backed = sum(
            sim.atom_ledger.kg_by_account(account).get(sp, 0.0)
            for account in STAGE_COLLECTION_BACKING_ACCOUNTS
        )
        mass_abs_tolerance = 1e-10 * max(abs(projected), abs(backed), 1e-30)
        assert projected == pytest.approx(
            backed, rel=1e-12, abs=mass_abs_tolerance,
        )
    if oxygen_mol == 20.0:
        stage3_debit_abs_tolerance = 1e-12 * max(
            abs(actual_stage3_o2_debit_mol), abs(stage3_oxygen_debit_mol), 1e-30,
        )
        assert actual_stage3_o2_debit_mol == pytest.approx(
            stage3_oxygen_debit_mol,
            rel=1e-12,
            abs=stage3_debit_abs_tolerance,
        )
        oxide_debit_abs_tolerance = 1e-12 * max(
            abs(oxide_mol * 0.5), abs(actual_stage3_o2_debit_mol), 1e-30,
        )
        assert oxide_mol * 0.5 == pytest.approx(
            actual_stage3_o2_debit_mol,
            rel=1e-12,
            abs=oxide_debit_abs_tolerance,
        )
        assert oxide_mol > 1e-2
        assert actual_stage3_o2_debit_mol > 1e-3
        stage3_oxide_kg = sum(stage3.get(oxide, 0.0) for oxide in ('Na2O', 'K2O'))
        projected_oxide_impurity_kg = sum(
            sim._last_impurity_delta.get((3, oxide), 0.0)
            for oxide in ('Na2O', 'K2O')
        )
        assert projected_oxide_impurity_kg > 1e-4
        impurity_abs_tolerance = 1e-12 * max(
            abs(projected_oxide_impurity_kg), abs(stage3_oxide_kg), 1e-30,
        )
        assert projected_oxide_impurity_kg == pytest.approx(
            stage3_oxide_kg, rel=1e-12, abs=impurity_abs_tolerance,
        )
        assert stage_purity_report(sim.train)['stage_3_sio_zone']['purity_fraction'] < 1.0
        # Stage number 4 is the Na collector plus the K trap. The through
        # path has already taken alkali at stage 3, so less of it reaches
        # those two surfaces than on the divert route.
        bypass_stage4 = 0.0
        for stage_key in (NA_COLLECTOR_STAGE_KEY, K_TRAP_STAGE_KEY):
            bypass_stage4 += sum(
                bypass.condensed_by_stage_species.get(stage_key, {}).get(sp, 0.0)
                for sp in ('Na', 'K')
            )
        assert sum(
            sim.train.stages[4].collected_kg.get(sp, 0.0) for sp in ('Na', 'K')
        ) < bypass_stage4
    elif oxygen_mol == 0.0:
        assert oxide_mol == 0.0
        assert stage3_oxygen_debit_mol == 0.0
        assert actual_stage3_o2_debit_mol == 0.0
    else:
        stage3_debit_abs_tolerance = 1e-12 * max(
            abs(actual_stage3_o2_debit_mol), abs(stage3_oxygen_debit_mol), 1e-30,
        )
        assert actual_stage3_o2_debit_mol == pytest.approx(
            stage3_oxygen_debit_mol,
            rel=1e-12,
            abs=stage3_debit_abs_tolerance,
        )
        assert 0.0 < actual_stage3_o2_debit_mol <= oxygen_mol
        oxide_debit_abs_tolerance = 1e-12 * max(
            abs(oxide_mol * 0.5), abs(actual_stage3_o2_debit_mol), 1e-30,
        )
        assert oxide_mol * 0.5 == pytest.approx(
            actual_stage3_o2_debit_mol,
            rel=1e-12,
            abs=oxide_debit_abs_tolerance,
        )


@pytest.mark.parametrize("carrier", ["Na", "K", "Na2", "K2O", "NaCl", "Na2O"])
@pytest.mark.parametrize("amount", [1.0, 1e-30])
def test_open_refuses_every_positive_alkali_carrier_with_zero_capture(carrier, amount, monkeypatch):
    model = _model("through")
    monkeypatch.setattr(model, "_route", lambda *args, **kwargs: CondensationRouteResult())
    with pytest.raises(Stage3SilicaExposureRefusal, match="silica_exposed_to_alkali") as caught:
        model.route(EvaporationFlux({carrier: amount}), MeltState())
    finding = caught.value.stage3_route_diagnostic["findings"][0]
    assert carrier in finding["carriers"]
    assert finding["carriers"][carrier]["alkali_atom_mol_s"] > 0


@pytest.mark.parametrize("supply", [{"NaCl": 1e-30}, {"unknown_carrier": 1.0}, {"K": None}])
def test_retained_or_unknown_supply_refuses_even_native_fe_parcel(supply):
    model = _model("through")
    model.retained_vapor_mol = supply
    with pytest.raises(Stage3SilicaExposureRefusal):
        model.route(EvaporationFlux({"Fe": 1.0}), MeltState())
    from simulator.optimize.physics import _coating_runtime_diagnostics
    from types import SimpleNamespace
    diagnostics = _coating_runtime_diagnostics(SimpleNamespace(condensation_model=model))
    assert diagnostics["silica_exposed_to_alkali_findings"]


@pytest.mark.parametrize("missing", ["liner_material", "length_m", "inner_diameter_m", "wall_temperature_C"])
def test_bypass_missing_physical_input_is_typed_refusal(missing):
    model = _model()
    model.stage3_bypass.pop(missing)
    with pytest.raises(DepositionInputRefusal, match="stage3_bypass"):
        model.route(EvaporationFlux({"Na": 1.0}), MeltState(temperature_C=1650))


def test_schedule_override_precedence_reset_and_lazy_train():
    sim = _sim()
    assert sim._condensation_model is None
    sim.load_batch("lunar_mare_low_ti", mass_kg=1.0)
    assert sim.condensation_model.train is sim.train
    assert sim.train.collection_route["stage3_route"] == "divert"
    sim.melt.campaign = CampaignPhase.C2A_STAGED
    sim.campaign_mgr.configure_campaign(sim.melt, sim.melt.campaign)
    sim.melt.campaign_hour = 4
    assert sim.condensation_model.train.collection_route["stage3_route"] == "through"
    assert sim.train.collection_route["substage"] == "sio_window"
    sim.campaign_mgr.overrides["C2A_STAGED"] = {"stage3_route": "divert"}
    assert sim.condensation_model.train.collection_route["stage3_route"] == "divert"
    sim.load_batch("lunar_mare_low_ti", mass_kg=1.0)
    assert sim.condensation_model.train is sim.train
    assert sim.train.collection_route["stage3_route"] == "divert"


def test_campaign_recipe_through_during_alkali_refuses_and_preserves_ledger():
    sim = _sim()
    sim.load_batch("lunar_mare_low_ti", mass_kg=1.0)
    sim.condensation_model.hard_stage3_gate = True
    sim.melt.campaign = CampaignPhase.C2A_STAGED
    sim.campaign_mgr.configure_campaign(sim.melt, sim.melt.campaign)
    sim.campaign_mgr.overrides["C2A_STAGED"] = {"stage3_route": "through"}
    before = copy.deepcopy(sim.atom_ledger.mol_by_account())
    with pytest.raises(Stage3SilicaExposureRefusal):
        sim.condensation_model.route(EvaporationFlux({"Na": 1.0}), sim.melt)
    assert sim.atom_ledger.mol_by_account() == before
    assert sim.train.stages[3].collected_kg == {}


def test_recipe_route_vocabulary_and_invalid_enum():
    schema = RecipeSchema()
    path = tuple("campaigns.C2A_staged.stages.sio_window.stage3_route".split("."))
    assert schema.to_setpoints_patch(RecipePatch({path: "divert"}))["campaigns"]["C2A_staged"]["stages"][1]["stage3_route"] == "divert"
    with pytest.raises(RecipeValidationError):
        RecipePatch({path: "open_silica"}).validated(schema)
    cfg = load_config_bundle().setpoints
    for phase, config in cfg["campaigns"].items():
        if isinstance(config, dict) and "temp_range_C" in config:
            assert config["stage3_route"] in ("divert", "through"), phase


def test_refusal_keeps_finding_after_hour_stops(monkeypatch):
    sim = _sim()
    sim.load_batch("lunar_mare_low_ti", mass_kg=1.0)
    sim.condensation_model.hard_stage3_gate = True
    sim.campaign_mgr.overrides["C0"] = {"stage3_route": "through"}
    before = copy.deepcopy(sim.atom_ledger.mol_by_account())

    def refuse():
        sim.condensation_model.route(EvaporationFlux({"Na": 1e-30}), sim.melt)

    monkeypatch.setattr(sim, "_step_one_hour", refuse)
    with pytest.raises(Stage3SilicaExposureRefusal):
        sim.step()
    assert sim.atom_ledger.mol_by_account() == before
    from simulator.optimize.physics import _coating_runtime_diagnostics
    assert _coating_runtime_diagnostics(sim)["silica_exposed_to_alkali_findings"]
    sim.load_batch("lunar_mare_low_ti", mass_kg=1.0)
    assert not _coating_runtime_diagnostics(sim)["silica_exposed_to_alkali_findings"]


def test_runtime_reads_retained_overhead_on_each_parcel():
    sim = _sim()
    sim.load_batch("lunar_mare_low_ti", mass_kg=1.0)
    sim.condensation_model.hard_stage3_gate = True
    sim.campaign_mgr.overrides["C0"] = {"stage3_route": "through"}
    model = sim.condensation_model
    sim.atom_ledger.load_external_mol("process.overhead_gas", {"K": 1e-9},
                                      material_origin="reagent")
    before = copy.deepcopy(sim.atom_ledger.mol_by_account())
    with pytest.raises(Stage3SilicaExposureRefusal):
        sim.condensation_model.route(EvaporationFlux({"Fe": 1.0}), sim.melt)
    assert sim.condensation_model is model
    assert sim.atom_ledger.mol_by_account() == before


@pytest.mark.parametrize("missing", ["phase_command", "substage_command", "bypass"])
def test_complete_config_file_cannot_omit_route_or_hardware(tmp_path, missing):
    import yaml
    cfg = load_config_bundle().setpoints
    if missing == "phase_command":
        cfg["campaigns"]["C0"].pop("stage3_route")
    elif missing == "substage_command":
        cfg["campaigns"]["C2A_staged"]["stages"][0].pop("stage3_route")
    else:
        cfg["condensation_train"].pop("stage3_bypass")
    path = tmp_path / "setpoints.yaml"
    path.write_text(yaml.safe_dump(cfg))
    with pytest.raises(ValueError, match="stage3"):
        load_config_bundle(setpoints_path=path)


def test_session_override_accepts_literal_route_and_rejects_unknown_enum():
    from simulator.session import SimSession
    sim = _sim()
    sim.load_batch("lunar_mare_low_ti", mass_kg=1.0)
    session = SimSession()
    session._sim = sim
    session.adjust("campaign_override", "through", campaign="C0", field="stage3_route")
    assert sim.train.collection_route["stage3_route"] == "through"
    with pytest.raises(ValueError, match="stage3_route"):
        session.adjust("campaign_override", "thru", campaign="C0", field="stage3_route")
    assert sim.train.collection_route["stage3_route"] == "through"


def test_admission_keeps_prior_committed_vapor_and_prevents_replay(monkeypatch):
    sim = _sim()
    sim.load_batch("lunar_mare_low_ti", mass_kg=1.0)
    sim.condensation_model.hard_stage3_gate = True
    sim.campaign_mgr.overrides["C0"] = {"stage3_route": "through"}
    ledger = sim.atom_ledger
    ledger.load_external_mol("process.metal_phase", {"Na": 1e-6}, material_origin="reagent")
    count_before = len(ledger.transitions)

    def committed_source_then_native_fe():
        ledger.transfer("preexisting_source_vapor", (
            ledger.debit_mol("process.metal_phase", {"Na": 1e-6}),), (
            ledger.credit_mol("process.overhead_gas", {"Na": 1e-6}),))
        sim.condensation_model.route(EvaporationFlux({"Fe": 1.0}), sim.melt)

    monkeypatch.setattr(sim, "_step_one_hour", committed_source_then_native_fe)
    with pytest.raises(Stage3SilicaExposureRefusal):
        sim.step()
    assert len(sim.atom_ledger.transitions) == count_before + 1
    assert sim.atom_ledger.mol_by_account("process.overhead_gas")["Na"] == pytest.approx(1e-6)
    assert sim.train.stages[3].collected_kg == {}
    assert sim._poisoned_hour is not None
    with pytest.raises(RuntimeError, match="poisoned"):
        sim.step()


def test_diverted_sio_bypass_remains_in_wall_and_cold_spot_model():
    model = _model()
    model.stage3_bypass["wall_temperature_C"] = 900.0
    model.route(EvaporationFlux({"SiO": 1.0}), MeltState(temperature_C=1650))
    findings = model.last_cold_spot_diagnostic["findings"]
    assert any(f["segment"] == "stage_2_to_stage_4_bypass" for f in findings)
    assert all("stage_3" not in f["segment"] for f in findings)


@pytest.mark.parametrize("prior_commit", [False, True])
def test_run_executor_preserves_typed_silica_refusal_and_coating_finding(monkeypatch, prior_commit):
    from simulator.run_executor import RunExecutor
    from simulator.session import SimSession
    from simulator.optimize.physics import _coating_runtime_diagnostics
    sim = _sim()
    sim.load_batch("lunar_mare_low_ti", mass_kg=1.0)
    sim.condensation_model.hard_stage3_gate = True
    sim.campaign_mgr.overrides["C0"] = {"stage3_route": "through"}
    session = SimSession()
    session._sim = sim
    ledger = sim.atom_ledger
    ledger.load_external_mol("process.metal_phase", {"Na": 1e-6}, material_origin="reagent")
    before_count = len(ledger.transitions)

    def refuse():
        if prior_commit:
            ledger.transfer("source_before_admission", (
                ledger.debit_mol("process.metal_phase", {"Na": 1e-6}),), (
                ledger.credit_mol("process.overhead_gas", {"Na": 1e-6}),))
        sim.condensation_model.route(EvaporationFlux({"Na": 1e-30}), sim.melt)

    def drive(*args, **kwargs):
        sim.step()
        yield  # Admission always raises before producing a snapshot.

    monkeypatch.setattr(sim, "_step_one_hour", refuse)
    monkeypatch.setattr("simulator.run_executor.drive_session", drive)
    execution = RunExecutor().execute_session(session, hours=1)
    assert execution.status == ("failed" if prior_commit else "refused")
    assert execution.reason == ("poisoned_hour" if prior_commit else "silica_exposed_to_alkali")
    assert isinstance(execution.failure_exception, Stage3SilicaExposureRefusal)
    assert execution.refusal_diagnostic["findings"][0]["type"] == "silica_exposed_to_alkali"
    assert _coating_runtime_diagnostics(execution)["silica_exposed_to_alkali_findings"]
    assert len(execution.simulator.atom_ledger.transitions) == before_count + int(prior_commit)
    if prior_commit:
        assert execution.simulator.atom_ledger.mol_by_account("process.overhead_gas")["Na"] == pytest.approx(1e-6)


def test_existing_numeric_override_boundaries_and_silica_mass_pin():
    """Pin numeric parsing and the existing 2SiO -> Si + SiO2 mass basis."""
    from simulator.session import _finite_float
    from simulator.session_cli import _parse_override_json
    from simulator.runner import _parse_runtime_campaign_overrides_json
    from simulator.condensation import CondensationRouteResult
    assert _finite_float("1.25", "pin") == 1.25
    for parse in (_parse_override_json, _parse_runtime_campaign_overrides_json):
        assert parse('{"C0":{"max_hours":"1.25"}}', flag_name="pin") == {
            "C0": {"max_hours": 1.25}}
    result = CondensationRouteResult(condensed_by_stage_species={3: {"SiO": 1.0}})
    assert result.silica_fume_fraction_of_feedstock(1.0) == pytest.approx(
        0.6814603937936665, rel=1e-12)


@pytest.mark.parametrize("entry", ["session_start", "script_adjust", "script_setpoint", "script_json", "batch_json"])
@pytest.mark.parametrize("route", ["divert", "through"])
def test_route_enum_at_every_runtime_entry(entry, route):
    import json
    from simulator.session import SimSession, SimSessionConfig
    from simulator.session_cli import SessionScriptRunner
    from simulator.runner import _parse_runtime_campaign_overrides_json
    fields = {"C0": {"stage3_route": route, "stage3_product_purity": 0.998,
                     "stage3_instantaneous_purity": 0.98}}
    if entry == "batch_json":
        assert _parse_runtime_campaign_overrides_json(json.dumps(fields), flag_name="pin") == fields
        return
    runner = SessionScriptRunner()
    if entry == "session_start":
        bundle = load_config_bundle()
        runner.session.start(SimSessionConfig(
            feedstock_id="lunar_mare_low_ti", mass_kg=1.0, campaign="C0",
            feedstocks=bundle.feedstocks, setpoints=bundle.setpoints,
            vapor_pressures=bundle.vapor_pressures, backend_name="internal-analytical",
            runtime_campaign_overrides=fields))
    else:
        args = ["--feedstock=lunar_mare_low_ti", "--campaign=C0", "--mass-kg=1", "--backend=internal-analytical"]
        if entry == "script_setpoint":
            args += [f"--setpoint=C0.stage3_route={route}", "--setpoint=C0.stage3_product_purity=0.998",
                     "--setpoint=C0.stage3_instantaneous_purity=0.98"]
        elif entry == "script_json":
            args += ["--runtime-campaign-overrides=" + json.dumps(fields)]
        runner.execute(["start", *args], "test")
        if entry == "script_adjust":
            runner.execute(["adjust", "campaign_override", "C0", "stage3_route", route], "test")
            runner.execute(["adjust", "campaign_override", "C0", "stage3_product_purity", "0.998"], "test")
            runner.execute(["adjust", "campaign_override", "C0", "stage3_instantaneous_purity", "0.98"], "test")
    selected = runner.session._sim.condensation_model.train.collection_route
    assert selected["stage3_route"] == route
    assert selected["stage3_product_purity"] == 0.998
    assert selected["stage3_instantaneous_purity"] == 0.98


@pytest.mark.parametrize("value", [None, "bad"])
def test_complete_file_requires_valid_mre_route(tmp_path, value):
    import yaml
    cfg = load_config_bundle().setpoints
    if value is None:
        cfg["campaigns"]["mre_baseline"].pop("stage3_route")
    else:
        cfg["campaigns"]["mre_baseline"]["stage3_route"] = value
    path = tmp_path / "setpoints.yaml"
    path.write_text(yaml.safe_dump(cfg))
    with pytest.raises(ValueError, match="mre_baseline.stage3_route"):
        load_config_bundle(setpoints_path=path)


def test_known_nonalkali_retained_roundoff_is_not_alkali_exposure():
    model = _model("through")
    model.retained_vapor_mol = {"Al": 3.2311742677852644e-27, "Mg": -8.470329472543003e-22}
    model.route(EvaporationFlux({"SiO": 1.0}), MeltState(temperature_C=1650))
    assert model.last_stage3_route_diagnostic["unavailable"] == []
    assert model.last_stage3_route_diagnostic["alkali_oxide_kg_hr"] == 0.0


@pytest.mark.parametrize("purity, factor, capture, admitted", [
    (0.999, 0.5, 1.0, True), (0.999, 2.0, 1.0, False),
    (1.0, 0.5, 1.0, False), (0.999, 0.5, 0.0, False),
])
def test_live_capture_purity_bound_and_limits(monkeypatch, purity, factor, capture, admitted):
    from simulator.accounting import resolve_species_formula
    from simulator.condensation import CondensationRouteResult
    model = _model("through")
    model.train.collection_route["stage3_product_purity"] = purity
    projection = CondensationRouteResult(
        condensed_by_stage_species={STAGE_KEY_BY_NUMBER[3]: {"SiO": capture}},
    )
    monkeypatch.setattr(model, "_route", lambda *args, **kwargs: projection)
    # Set an oxide-equivalent dose independently via the production formula resolver.
    na = resolve_species_formula("Na", {}).molar_mass_kg_per_mol()
    oxide = resolve_species_formula("Na2O", {}).molar_mass_kg_per_mol()
    oxide_dose = projection.silica_capture_kg(3) * 0.001 * factor if capture else 1e-30
    flux = EvaporationFlux({"SiO": 1.0, "Na": oxide_dose * 2 * na / oxide})
    if admitted:
        assert model.route(flux, MeltState()) is projection
    else:
        with pytest.raises(Stage3SilicaExposureRefusal):
            model.route(flux, MeltState())
    diag = model.last_stage3_route_diagnostic
    assert diag["alkali_oxide_kg_hr"] == pytest.approx(oxide_dose)
    assert diag["silica_capture_kg_hr"] == projection.silica_capture_kg(3)
    assert diag["stage3_product_purity"] == purity
    assert model.train.stages[3].collected_kg == {}


@pytest.mark.parametrize("field", ["stage3_product_purity", "stage3_instantaneous_purity"])
@pytest.mark.parametrize("value", [None, 0, -1, 1.001, float("nan"), True])
def test_purity_config_recipe_and_runtime_reject_invalid(field, value, tmp_path):
    import yaml
    from simulator.campaigns import parse_campaign_override_value
    path = ("condensation_train", field)
    with pytest.raises(RecipeValidationError):
        RecipePatch({path: value}).validated(RecipeSchema())
    with pytest.raises(ValueError):
        parse_campaign_override_value(field, value)
    cfg = load_config_bundle().setpoints
    cfg["condensation_train"][field] = value
    with pytest.raises(ValueError, match=field):
        _sim(cfg)
    file = tmp_path / "setpoints.yaml"
    file.write_text(yaml.safe_dump(cfg))
    with pytest.raises(ValueError, match=f"{field}|rejects NaN"):
        load_config_bundle(setpoints_path=file)


@pytest.mark.parametrize("field, default, value", [
    # d-287 explicitly revises the product default from 0.999 to 0.98.
    ("stage3_product_purity", 0.98, 0.998),
    ("stage3_instantaneous_purity", 0.99, 0.98),
])
def test_recipe_purity_reaches_same_train_after_lazy_init_and_reset(field, default, value):
    bundle = load_config_bundle()
    assert bundle.setpoints["condensation_train"][field] == default
    path = ("condensation_train", field)
    patch = RecipeSchema().to_setpoints_patch(RecipePatch({path: value}))
    cfg = copy.deepcopy(bundle.setpoints)
    cfg["condensation_train"].update(patch["condensation_train"])
    sim = _sim(cfg)
    assert sim._condensation_model is None
    assert sim.condensation_model.train is sim.train
    assert sim.train.collection_route[field] == value
    sim.load_batch("lunar_mare_low_ti", mass_kg=1.0)
    assert sim.condensation_model.train is sim.train
    assert sim.train.collection_route[field] == value


@pytest.mark.parametrize("dose_factor", [0.5, 2.0])
def test_retained_alkali_is_charged_to_live_purity_budget(monkeypatch, dose_factor):
    from simulator.accounting import resolve_species_formula
    model = _model("through")
    # Exercise the supported 0.999 runtime override (d-287); the default is 0.98.
    model.train.collection_route["stage3_product_purity"] = 0.999
    projection = CondensationRouteResult(
        condensed_by_stage_species={STAGE_KEY_BY_NUMBER[3]: {"SiO": 1.0}},
    )
    monkeypatch.setattr(model, "_route", lambda *args, **kwargs: projection)
    oxide = resolve_species_formula("K2O", {}).molar_mass_kg_per_mol()
    # One hour of retained K, converted on the production formula basis.
    allowance = projection.silica_capture_kg(3) * (1 - 0.999) / 0.999
    model.retained_vapor_mol = {"K": 2 * dose_factor * allowance / oxide}
    if dose_factor > 1:
        with pytest.raises(Stage3SilicaExposureRefusal):
            model.route(EvaporationFlux({"SiO": 1.0}), MeltState())
    else:
        assert model.route(EvaporationFlux({"SiO": 1.0}), MeltState()) is projection
    assert model.last_stage3_route_diagnostic["alkali_oxide_kg_hr"] == pytest.approx(dose_factor * allowance)


def test_interim_gate_uses_product_grade_before_chunk4_burst_ceiling(monkeypatch):
    model = _model("through")
    model.train.collection_route.update({
        "stage3_product_purity": 0.999, "stage3_instantaneous_purity": 0.99})
    projection = CondensationRouteResult(
        condensed_by_stage_species={STAGE_KEY_BY_NUMBER[3]: {"SiO": 1.0}},
    )
    monkeypatch.setattr(model, "_route", lambda *args, **kwargs: projection)
    # A 99.5% silica/oxide mixture lies between the two owner specifications.
    # Na2O is already the oxide mass basis, so no carrier conversion is needed.
    oxide_dose = projection.silica_capture_kg(3) * (1 - 0.995) / 0.995
    with pytest.raises(Stage3SilicaExposureRefusal) as caught:
        model.route(EvaporationFlux({"SiO": 1.0, "Na2O": oxide_dose}), MeltState())
    diag = caught.value.stage3_route_diagnostic
    assert diag["capture_purity"] == pytest.approx(0.995)
    assert diag["stage3_product_purity"] == 0.999
    assert diag["stage3_instantaneous_purity"] == 0.99
    assert diag["effective_instantaneous_purity"] == 0.999


def test_refused_opening_routes_same_parcel_as_divert_and_isolates_whole_hour():
    sim = _sim()
    sim.load_batch("lunar_mare_low_ti", mass_kg=1.0)
    sim.campaign_mgr.overrides["C0"] = {"stage3_route": "through"}
    model = _model("through", hard_gate=False)
    model.train = sim.train
    sim._condensation_model = model
    flux = EvaporationFlux({"Na": 1.0, "SiO": 1.0})
    result = sim.condensation_model.route(flux, sim.melt)
    reference = model.route(flux, sim.melt)
    assert result.condensed_by_stage_species == reference.condensed_by_stage_species
    assert result.wall_deposit_by_segment_species == reference.wall_deposit_by_segment_species
    assert result.remaining_by_species == reference.remaining_by_species
    assert 3 not in result.condensed_by_stage_species
    # Re-accessing the lazy model reapplies the campaign command. It must
    # not reopen the cartridge for a later, even alkali-free parcel this hour.
    assert sim.condensation_model.train.collection_route["stage3_route"] == "divert"
    sim.condensation_model.route(EvaporationFlux({"SiO": 1.0}), sim.melt)
    events = [d for d in model.cold_spot_history
              if d.get("event") == "stage3_opening_refused"]
    assert len(events) == 1
    assert events[0]["hour"] == 0
    sim.melt.hour += 1
    assert sim.condensation_model.train.collection_route["stage3_route"] == "through"
    sim.load_batch("lunar_mare_low_ti", mass_kg=1.0)
    assert not [d for d in model.cold_spot_history
                if d.get("event") == "stage3_opening_refused"]


def test_default_lunar_staged_continues_after_refused_window():
    """Pin refusal and continuation; the full 120 h trajectory is measurement evidence (divert-ror's 1000 kg run), not a test."""
    import json
    from simulator.run_executor import RunExecutor
    from simulator.session import SimSession, SimSessionConfig
    from simulator.condensation import stage_purity_report
    from simulator.optimize.physics import _coating_runtime_diagnostics, PhysicsConstraintSet
    bundle = load_config_bundle()
    session = SimSession()
    session.start(SimSessionConfig(
        feedstock_id="lunar_mare_low_ti", mass_kg=1.0, campaign="C2A_staged",
        feedstocks=bundle.feedstocks, setpoints=bundle.setpoints,
        vapor_pressures=bundle.vapor_pressures, backend_name="internal-analytical"))
    execution = RunExecutor().execute_session(session, hours=12)
    assert execution.status in {"ok", "partial"}, execution.error_message
    assert execution.failure_exception is None
    assert execution.simulator.melt.hour > 6
    assert len(execution.snapshots) == execution.simulator.melt.hour
    events = [e for e in execution.shadow_trace
              if e.get("event") == "stage3_opening_refused"]
    # The default schedule requests SiO collection at elapsed hours 4, 5, 6.
    assert [e["hour"] for e in events] == [4, 5, 6]
    assert [e["campaign_hour"] for e in events] == [4, 5, 6]
    for event in events:
        assert event["campaign"] == "C2A_STAGED"
        assert event["substage"] == "sio_window"
        assert event["alkali_oxide_kg_hr"] > event["allowed_alkali_oxide_kg_hr"]
        assert event["silica_capture_kg_hr"] >= 0.0
        assert event["stage3_product_purity"] == 0.98  # d-287 product default
        assert event["reason"] == "alkali_purity_exceeded"
        assert event["resolved_stage3_route"] == "divert"
    product = stage_purity_report(execution.simulator.train)["stage_3_sio_zone"]
    assert product["total_kg"] == 0.0
    assert product["purity_fraction"] is None
    # The event survives JSON artifacts and alone makes the requested window
    # infeasible even when there is no actual silica contact or wall deposit.
    artifact = json.loads(json.dumps({"shadow_trace": execution.shadow_trace}))
    diagnostics = _coating_runtime_diagnostics(artifact)
    assert len(diagnostics["silica_exposed_to_alkali_findings"]) == 3
    margin = PhysicsConstraintSet(active_gates=("coating",)).coating_from_fouling_report({
        "campaigns_to_resinter_total": float("inf"),
        "authoritative_for_resinter": True,
        "output_status": "authoritative", "status_reason": "",
        "feedstock_charge_mass_kg": 1.0,
        "coating_constraint_mode": "upstream_deposit_fraction",
        "wall_deposit_kg_per_campaign": 0.0,
        "sticking_alpha_authority": {"authoritative_for_deposit_mass": True},
        **artifact,
    })
    assert not margin.feasible
    assert margin.status != "unavailable"
    assert any(r["reason"] == "silica_exposed_to_alkali"
               and r["finding"]["event"] == "stage3_opening_refused"
               for r in margin.status_payload["coating_violation_reasons"])


def test_default_lunar_post_c4_hot_continuation_admits_or_records_refusal():
    sim = _sim()
    sim.load_batch("lunar_mare_low_ti")
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    # Warm-start at the C4 outlet; the full default trajectory is measured
    # separately. Use the production successor so its scoped continuation
    # overrides participate, without replaying the preceding campaigns here.
    sim.melt.temperature_C = sim.setpoints["campaigns"]["C4"]["temp_range_C"][-1]
    successor = sim.campaign_mgr.get_next_campaign(CampaignPhase.C4, sim.record)
    assert successor == CampaignPhase.C2A
    sim.start_campaign(successor)
    for _ in range(3):
        hour = sim.melt.hour
        assert sim.condensation_model.train.collection_route["stage3_route"] == "through"
        sim.step()
        events = [e for e in sim._condensation_model.cold_spot_history
                  if e.get("event") == "stage3_opening_refused" and e["hour"] == hour]
        route = sim.train.collection_route
        assert (route["stage3_route"] == "through"
                or (route.get("opening_refused_hour") == hour and events))
        for event in events:
            assert event["campaign"] == "C2A"
            assert event["resolved_stage3_route"] == "divert"
            assert event["reason"] == "alkali_purity_exceeded"


def test_retained_alkali_roundoff_projects_to_zero_before_admission():
    sim = _sim()
    sim.load_batch("lunar_mare_low_ti", mass_kg=1.0)
    sim.campaign_mgr.overrides["C0"] = {"stage3_route": "through"}
    sim.atom_ledger._balances.setdefault("process.overhead_gas", {})["Na"] = -1.1e-16
    model = _model("through", hard_gate=False)
    model.train = sim.train
    sim._condensation_model = model
    model = sim.condensation_model
    assert model.retained_vapor_mol["Na"] == 0.0
    model.route(EvaporationFlux({"Na": 1.0, "SiO": 1.0}), sim.melt)
    diagnostic = model.last_stage3_route_diagnostic
    assert diagnostic["event"] == "stage3_opening_refused"
    assert diagnostic["unavailable"] == []
    assert diagnostic["retained_supply_projection"]["roundoff_projected_mol"][
        "Na"]["signed_mol"] == -1.1e-16
    assert sim.atom_ledger.mol_by_account("process.overhead_gas")["Na"] == -1.1e-16


def test_negative_retained_na_still_refuses_without_terminal_purity_gate():
    model = _model("through", hard_gate=False)
    model.retained_vapor_mol = {"Na": -1.0}
    with pytest.raises(Stage3SilicaExposureRefusal) as caught:
        model.route(EvaporationFlux({"SiO": 1.0}), MeltState())
    assert caught.value.stage3_route_diagnostic["unavailable"] == [{
        "species": "Na", "source": "retained_mol",
        "detail": "Na must be finite and non-negative"}]


def test_refused_proposal_does_not_record_hypothetical_silica_surfaces():
    through = _model("through", hard_gate=False)
    diverted = _model("through", hard_gate=False)
    # Both have the same configured input history; only their actual parcel
    # route differs before admission. Configuration records the prior command.
    diverted.train.collection_route["stage3_route"] = "divert"
    flux = EvaporationFlux({"Na": 1.0, "SiO": 1.0})
    melt = MeltState(temperature_C=1650)
    through.route(flux, melt)
    diverted.route(flux, melt)
    assert through.last_sticking_alpha_provenance_notice == diverted.last_sticking_alpha_provenance_notice
    actual_history = [d for d in through.cold_spot_history
                      if d.get("event") != "stage3_opening_refused"]
    assert actual_history == diverted.cold_spot_history
    assert through.operating_history == diverted.operating_history
