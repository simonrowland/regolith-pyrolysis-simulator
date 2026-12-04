from types import SimpleNamespace

from engines.builtin.condensation_route import BuiltinCondensationRouteProvider
from simulator.accounting.formulas import resolve_species_formula
from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
from simulator.chemistry.kernel.dto import ProviderAccountView
from simulator.condensation import CondensationRouteResult
from simulator.state import CampaignPhase
from tests.chemistry.conftest import _build_sim
from tests.chemistry.test_wall_reaction_ledger import _book


OVERHEAD = "process.overhead_gas"


def _sodium_dimer_booking(registry):
    booking, kept_kg, _oxygen_left, molar_mass = _book(
        registry,
        "Na2",
        pO2_Pa=50.0,
        p_local_pa=1e6,
        captured_mol=8.895006489135e-9,
        oxygen_mol=1.0,
    )
    assert booking is not None
    return booking, kept_kg, kept_kg / molar_mass


def test_o2_consuming_dispatch_carries_exact_ledger_reservation(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    booking, na2_kg, _na2_mol = _sodium_dimer_booking(
        sim.species_formula_registry,
    )
    demand_mol = booking["baffle_oxygen_debit_mol"]
    sim.atom_ledger.load_external_mol(
        OVERHEAD,
        {"Na2": na2_kg / resolve_species_formula(
            "Na2", sim.species_formula_registry,
        ).molar_mass_kg_per_mol(), "O2": 2.0 * demand_mol},
        source="route reservation assertion regression",
        material_origin="reagent",
    )
    route = CondensationRouteResult(
        wall_reaction_booking_by_species={"Na2": booking},
    )
    captured = []

    def capture_dispatch(intent, *, control_inputs):
        if intent is ChemistryIntent.CONDENSATION_ROUTE:
            reservation = control_inputs["overhead_o2_reservation"]
            live_o2_mol = sim.atom_ledger.mol_by_account(OVERHEAD).get(
                "O2", 0.0,
            )
            assert reservation["status"] == "ok"
            assert reservation["available_mol"] == live_o2_mol
            assert reservation[
                "submitted_o2_debit_mol_by_species"]["Na2"] <= live_o2_mol
            captured.append(reservation)
        return SimpleNamespace(transition=None, diagnostic={})

    monkeypatch.setattr(sim, "_dispatch_only", capture_dispatch)
    sim._dispatch_condensation_route("Na2", na2_kg, {}, route)
    assert len(captured) == 1


def test_mre_o2_consuming_caller_passes_exact_reservation(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    booking, na2_kg, na2_mol = _sodium_dimer_booking(
        sim.species_formula_registry,
    )
    demand_mol = booking["baffle_oxygen_debit_mol"]
    available_o2_mol = 0.75 * demand_mol
    sim.atom_ledger.load_external_mol(
        OVERHEAD,
        {"Na2": na2_mol, "O2": available_o2_mol},
        source="MRE condensation reservation assertion regression",
        material_origin="reagent",
    )
    route = CondensationRouteResult(
        wall_route_species_order=("Na2",),
        wall_reaction_booking_by_species={"Na2": booking},
    )
    monkeypatch.setattr(
        sim.condensation_model,
        "route",
        lambda _flux, _melt: route,
    )
    captured = []

    def capture_dispatch(intent, *, control_inputs):
        if intent is ChemistryIntent.CONDENSATION_ROUTE:
            reservation = control_inputs["overhead_o2_reservation"]
            assert reservation["status"] == "ok"
            assert reservation["available_mol"] == available_o2_mol
            assert reservation[
                "submitted_o2_debit_mol_by_species"]["Na2"] <= (
                    available_o2_mol
                )
            captured.append(reservation)
        return SimpleNamespace(transition=None, diagnostic={})

    monkeypatch.setattr(sim, "_dispatch_only", capture_dispatch)
    sim._route_mre_gas_products_to_condensation({"Na2": na2_kg})

    assert len(captured) == 1


def test_provider_refuses_reservation_larger_than_live_o2(
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    booking, na2_kg, na2_mol = _sodium_dimer_booking(
        sim.species_formula_registry,
    )
    demand_mol = booking["baffle_oxygen_debit_mol"]
    route = CondensationRouteResult(
        wall_reaction_booking_by_species={"Na2": booking},
    )
    stale_reservation = route.reserve_overhead_oxygen(
        2.0 * demand_mol,
        species_order=("Na2",),
    )
    live_o2_mol = 0.75 * demand_mol
    request = IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={
                OVERHEAD: {"Na2": na2_mol, "O2": live_o2_mol},
                "process.condensation_train": {},
                "process.condensation_retained_holdup": {},
                "process.wall_deposit": {},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1226.85,
        pressure_bar=1e-6,
        control_inputs={
            "species": "Na2",
            "condensed_kg": na2_kg,
            "sp_data": {},
            "wall_reaction_booking": booking,
            "overhead_o2_reservation": stale_reservation,
        },
    )

    result = BuiltinCondensationRouteProvider().dispatch(request)

    assert result.status == "refused"
    assert result.diagnostic["reason"] == (
        "submitted_overhead_o2_exceeds_reservation"
    )
    assert result.transition is None


def test_later_o2_consumer_gets_its_own_reservation_after_refresh(
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    booking, _na2_kg, _na2_mol = _sodium_dimer_booking(
        sim.species_formula_registry,
    )
    demand_mol = booking["baffle_oxygen_debit_mol"]
    route = CondensationRouteResult(
        wall_route_species_order=("Na2", "K"),
        wall_reaction_booking_by_species={"Na2": booking},
        stage3_reactive_alkali_by_species={
            "K": {
                "uptake_mol": 1.0,
                "oxygen_debit_mol": 2.0 * demand_mol,
                "oxide_product_mol": 1.0,
                "oxide_species": "K2O",
            },
        },
    )

    initial = route.reserve_overhead_oxygen(
        4.0 * demand_mol,
        species_order=("Na2", "K"),
    )
    stale_refresh = route.reserve_overhead_oxygen(
        0.5 * demand_mol,
        species_order=("Na2",),
    )
    # Let D be the production Na2 booking's O2 debit in mol. The first
    # refreshed allocation spends the remaining 0.5D; the next O2 consumer
    # still needs an explicit reservation at the new zero balance.
    later = route.reserve_overhead_oxygen(
        0.0,
        species_order=("K",),
    )

    assert initial["submitted_o2_debit_mol_by_species"]["K"] > 0.0
    assert stale_refresh["submitted_o2_debit_mol_by_species"]["Na2"] <= (
        0.5 * demand_mol
    )
    assert stale_refresh[
        "reservation_refreshed_unlisted_consumer"
    ] == {
        "code": "reservation_refreshed_unlisted_consumer",
        "transition": "condense_Na2",
    }
    assert later["status"] == "ok"
    assert later["available_mol"] == 0.0
    assert "K" in later["submitted_o2_debit_mol_by_species"]
    assert later["submitted_o2_debit_mol_by_species"]["K"] == 0.0
    assert later[
        "reservation_refreshed_unlisted_consumer"
    ]["transition"] == "condense_K"


def test_organic_tar_wall_caller_routes_through_shared_dispatch(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "ci_carbonaceous_chondrite",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 800.0
    sim.condensation_model.wall_temperature_C = 300.0
    # Organic tar shares atom pools with other gas origins. The fixture
    # declares every atom in the production tar formula well-mixed before the
    # real wall caller makes a partial withdrawal; kernel proposal validation
    # remains active.
    tar_formula = resolve_species_formula(
        "organic_tar", sim.species_formula_registry,
    )
    sim.atom_ledger.mark_amalgamated_pool(
        OVERHEAD, tuple(tar_formula.elements),
    )
    initial_tar_mol = sim.atom_ledger.mol_by_account(OVERHEAD).get(
        "organic_tar", 0.0,
    )
    assert initial_tar_mol > 0.0
    assert "organic_tar" in sim.species_formula_registry
    tar_at_production_call = []
    original_apply = sim._apply_organic_tar_wall_deposit

    def capture_production_call():
        tar_at_production_call.append(
            sim.atom_ledger.mol_by_account(OVERHEAD).get("organic_tar", 0.0)
        )
        original_apply()

    monkeypatch.setattr(
        sim, "_apply_organic_tar_wall_deposit", capture_production_call,
    )
    transition_start = len(sim.atom_ledger.transitions)
    # Drive the production wall caller directly with the live Stage-0 tar
    # product. A full hour can heat the configured wall back above the tar
    # dew point before this caller is reached.
    sim._apply_organic_tar_wall_deposit()

    assert len(tar_at_production_call) == 1

    transition = next(
        item for item in reversed(
            sim.atom_ledger.transitions[transition_start:]
        )
        if item.name == "condense_organic_tar"
    )
    overhead_debit = next(
        lot for lot in transition.debits if lot.account == OVERHEAD
    ).species_moles_for(sim.atom_ledger.registry)
    assert 0.0 < overhead_debit["organic_tar"] <= tar_at_production_call[0]
    assert not any(
        lot.account == OVERHEAD
        and "O2" in lot.species_moles_for(sim.atom_ledger.registry)
        for lot in transition.debits
    )
