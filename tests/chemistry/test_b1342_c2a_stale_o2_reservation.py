import math
from types import SimpleNamespace

import pytest

from engines.builtin.condensation_route import BuiltinCondensationRouteProvider
from simulator.accounting.formulas import resolve_species_formula
from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
from simulator.chemistry.kernel.dto import ProviderAccountView
from simulator.condensation import (
    CondensationRouteResult,
    draw_overhead_oxygen,
)
from simulator.evaporation import EvaporationFluxRefusal
from simulator.state import CampaignPhase, EvaporationFlux
from tests.chemistry.conftest import _build_sim
from tests.chemistry.test_wall_reaction_ledger import (
    _book,
    _transition_flags,
    _transition_o2_mol,
)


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
        return SimpleNamespace(status="ok", transition=None, diagnostic={})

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
        return SimpleNamespace(status="ok", transition=None, diagnostic={})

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


def test_overhead_o2_reservation_is_independent_of_consumer_order():
    reactions = {
        "Na": {"oxygen_debit_mol": 0.5},
        "K": {"oxygen_debit_mol": 0.5},
    }
    forward = CondensationRouteResult(
        stage3_reactive_alkali_by_species=dict(reactions),
    ).reserve_overhead_oxygen(
        0.25,
        species_order=("Na", "K"),
    )
    reverse = CondensationRouteResult(
        stage3_reactive_alkali_by_species=dict(reversed(tuple(reactions.items()))),
    ).reserve_overhead_oxygen(
        0.25,
        species_order=("K", "Na"),
    )

    assert forward["f"] == reverse["f"]
    assert forward["submitted_o2_debit_mol_by_species"] == (
        reverse["submitted_o2_debit_mol_by_species"]
    )
    forward_rows = {
        (row["consumer"], row["species"]): row["reserved_mol"]
        for row in forward["consumers"]
    }
    reverse_rows = {
        (row["consumer"], row["species"]): row["reserved_mol"]
        for row in reverse["consumers"]
    }
    assert forward_rows == reverse_rows


def test_overhead_o2_draw_has_bounded_ulp_corrections():
    calls = 0

    def still_over_limit(_factor):
        nonlocal calls
        calls += 1
        # Model an irreconcilable writer projection: it stays above A even
        # after the common extent steps down. The owner must refuse in 64 tries.
        return {"leg": math.nextafter(1.0, math.inf)}

    draw = draw_overhead_oxygen(
        {"leg": 1.0},
        1.0,
        reconstruct=still_over_limit,
    )

    assert draw.status == "refused"
    assert draw.reason == "overhead_o2_draw_ulps_exceeded"
    assert calls == 65  # first evaluation plus at most 64 corrections


def test_overhead_o2_zero_balance_flags_reconstructed_positive_leg():
    draw = draw_overhead_oxygen(
        {"source_net": 0.0},
        0.0,
        reconstruct=lambda factor: {
            "source_debit": factor,
            "same_transition_credit": -factor,
        },
        reconstruct_submitted=lambda _factor: {"source_net": 0.0},
    )

    assert draw.status == "ok"
    assert draw.factor == 0.0
    assert math.fsum(draw.committed_mol_by_key.values()) == 0.0
    assert draw.residual_mol == 0.0
    assert draw.flag is not None
    assert draw.flag["code"] == "overhead_o2_supply_limited"
    assert draw.flag["available_mol"] == 0.0
    assert draw.flag["demanded_mol"] > 0.0

    reservation = CondensationRouteResult(
        stage3_reactive_alkali_by_species={
            "Na": {"oxygen_debit_mol": 1.0},
        },
    ).reserve_overhead_oxygen(0.0, species_order=("Na",))
    assert reservation["status"] == "ok"
    assert reservation["f"] == 0.0
    assert reservation["o2_supply_flag"]["code"] == (
        "overhead_o2_supply_limited"
    )
    assert reservation["consumers"][0]["reserved_mol"] == 0.0


def test_typed_condensation_refusal_is_not_returned_as_zero(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )

    def refuse_dispatch(_intent, *, control_inputs):
        return SimpleNamespace(
            status="refused",
            transition=None,
            diagnostic={"reason": "typed_condensation_refusal"},
        )

    monkeypatch.setattr(sim, "_dispatch_only", refuse_dispatch)

    with pytest.raises(EvaporationFluxRefusal, match="typed_condensation_refusal"):
        sim._dispatch_condensation_route(
            "Na2", 1.0e-9, {}, CondensationRouteResult(),
        )


def test_refused_o2_draw_reason_and_flag_reach_dispatch_diagnostic(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    route = CondensationRouteResult()
    refusal = {
        "status": "refused",
        "reason": "overhead_o2_draw_ulps_exceeded",
        "flag": {
            "code": "overhead_o2_draw_refused",
            "reason": "overhead_o2_draw_ulps_exceeded",
        },
    }

    def refuse_reservation(_result, _available_mol, **_kwargs):
        return refusal

    monkeypatch.setattr(
        CondensationRouteResult,
        "reserve_overhead_oxygen",
        refuse_reservation,
    )

    with pytest.raises(EvaporationFluxRefusal) as exc_info:
        sim._dispatch_condensation_route("Na2", 1.0e-9, {}, route)

    assert exc_info.value.reason == "overhead_o2_draw_ulps_exceeded"
    assert exc_info.value.diagnostic["flag"]["code"] == (
        "overhead_o2_draw_refused"
    )


def test_last_route_consumer_refreshes_one_ulp_o2_overrun(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    na_demand_mol = 0.5
    k_demand_mol = 0.5
    live_available_mol = 0.25
    stale_available_mol = math.nextafter(live_available_mol, math.inf)
    na_factor = stale_available_mol / math.fsum((na_demand_mol, k_demand_mol))
    stale_total = math.fsum((na_demand_mol * na_factor,
                             k_demand_mol * na_factor))
    assert stale_total == stale_available_mol
    assert stale_total == math.nextafter(live_available_mol, math.inf)

    molar_mass_by_species = {
        species: resolve_species_formula(
            species, sim.species_formula_registry,
        ).molar_mass_kg_per_mol()
        for species in ("Na", "K")
    }
    reactions = {
        "Na": {
            "uptake_mol": 4.0 * na_demand_mol,
            "oxygen_debit_mol": na_demand_mol,
            "oxide_product_mol": 2.0 * na_demand_mol,
            "oxide_species": "Na2O",
        },
        "K": {
            "uptake_mol": 4.0 * k_demand_mol,
            "oxygen_debit_mol": k_demand_mol,
            "oxide_product_mol": 2.0 * k_demand_mol,
            "oxide_species": "K2O",
        },
    }
    route = CondensationRouteResult(
        wall_route_species_order=("Na", "K"),
        stage3_reactive_alkali_by_species=reactions,
    )
    stale_reservation = route.reserve_overhead_oxygen(
        stale_available_mol,
        species_order=("Na", "K"),
    )
    assert stale_reservation["status"] == "ok"
    assert math.fsum(
        stale_reservation["submitted_o2_debit_mol_by_species"].values()
    ) == stale_available_mol
    stale_factor = stale_reservation["f"]

    sim.atom_ledger.load_external_mol(
        OVERHEAD,
        {
            "O2": live_available_mol,
            "Na": reactions["Na"]["uptake_mol"],
            "K": reactions["K"]["uptake_mol"],
        },
        source="one-ULP last-consumer route regression",
        material_origin="reagent",
    )
    sim.atom_ledger.mark_amalgamated_pool(OVERHEAD, ("O",))
    original_reserve = CondensationRouteResult.reserve_overhead_oxygen

    def keep_stale_first_route(result, available_mol, **kwargs):
        if kwargs.get("species_order") == ("Na",):
            return stale_reservation
        return original_reserve(result, available_mol, **kwargs)

    monkeypatch.setattr(
        CondensationRouteResult,
        "reserve_overhead_oxygen",
        keep_stale_first_route,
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
    transition_start = len(sim.atom_ledger.transitions)
    for species in ("Na", "K"):
        sim._dispatch_condensation_route(
            species,
            reactions[species]["uptake_mol"]
            * molar_mass_by_species[species],
            {},
            route,
        )

    transitions = sim.atom_ledger.transitions[transition_start:]
    by_name = {transition.name: transition for transition in transitions}
    outcome = dispatch_outcomes["K"]
    diagnostic = outcome.diagnostic
    reaction = diagnostic.get("stage3_reactive_alkali") or {}
    stage3_summary = (
        reaction.get("uptake_mol"),
        reaction.get("oxygen_debit_mol"),
        reaction.get("oxide_product_mol"),
        reaction.get("materialization_status"),
    )
    assert "condense_K" in by_name, (
        f"status={outcome.status}; "
        f"transition={getattr(outcome.transition, 'name', None)}; "
        f"reason={diagnostic.get('reason')}; "
        f"reason_skipped={diagnostic.get('reason_skipped')}; "
        f"retained_holdup_kg={diagnostic.get('retained_holdup_kg')}; "
        f"stage3={stage3_summary!r}; "
        f"flags={diagnostic.get('flags')}; "
        f"reservation_f={route.overhead_o2_reservation.get('f')}; "
        f"submitted={route.overhead_o2_reservation.get('submitted_o2_debit_mol_by_species')}; "
        f"live_o2={sim.atom_ledger.mol_by_account(OVERHEAD).get('O2', 0.0)}"
    )
    na_draw_mol = _transition_o2_mol(by_name["condense_Na"], "debits")
    k_draw_mol = _transition_o2_mol(by_name["condense_K"], "debits")
    assert na_draw_mol > 0.0
    assert k_draw_mol > 0.0
    assert math.fsum((na_draw_mol, k_draw_mol)) <= live_available_mol
    assert sim.atom_ledger.mol_by_account(OVERHEAD).get("O2", 0.0) >= 0.0
    assert any(
        flag.get("code") == "overhead_o2_supply_limited"
        for flag in _transition_flags(by_name["condense_K"])
    )
    assert route.overhead_o2_reservation["f"] < stale_factor


def test_same_tick_credit_commits_before_reserved_oxidative_draw(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    assert sim.atom_ledger.mol_by_account(OVERHEAD).get("O2", 0.0) == 0.0

    sio_data = (
        sim.vapor_pressures.get("metals", {}).get("SiO")
        or sim.vapor_pressures.get("oxide_vapors", {}).get("SiO")
        or {}
    )
    cr3_data = (
        sim.vapor_pressures.get("metals", {}).get("CrO3")
        or sim.vapor_pressures.get("oxide_vapors", {}).get("CrO3")
        or {}
    )
    sio_stoich = sim._evaporation_stoich("SiO", sio_data)
    cr3_stoich = sim._evaporation_stoich("CrO3", cr3_data)
    assert sio_stoich["O2_per_product_kg"] > 0.0
    assert cr3_stoich["O2_per_product_kg"] < 0.0

    cr3_rate_kg_hr = 1.0e-8
    sio_rate_kg_hr = (
        cr3_rate_kg_hr
        * abs(cr3_stoich["O2_per_product_kg"])
        / (2.0 * sio_stoich["O2_per_product_kg"])
    )
    route = CondensationRouteResult(
        # C0 h12 tried this draw before the same-tick source credit.
        wall_route_species_order=("CrO3", "SiO"),
        remaining_by_species={
            "CrO3": cr3_rate_kg_hr,
            "SiO": sio_rate_kg_hr,
        },
    )
    monkeypatch.setattr(
        sim.condensation_model,
        "route",
        lambda _flux, _melt: route,
    )
    flux = EvaporationFlux(species_kg_hr={
        "CrO3": cr3_rate_kg_hr,
        "SiO": sio_rate_kg_hr,
    })
    flux.update_totals()

    transition_start = len(sim.atom_ledger.transitions)
    sim._route_to_condensation(flux)

    reservation = route.overhead_o2_reservation
    o2_molar_mass = resolve_species_formula(
        "O2", sim.species_formula_registry,
    ).molar_mass_kg_per_mol()
    expected_draw_mol = (
        cr3_rate_kg_hr
        * abs(cr3_stoich["O2_per_product_kg"])
        / o2_molar_mass
    )
    expected_credit_mol = expected_draw_mol * 0.5
    assert math.isclose(
        reservation["pre_batch_available_mol"], expected_credit_mol,
        rel_tol=1e-12, abs_tol=1e-24,
    )
    assert math.isclose(
        reservation["available_mol"], expected_credit_mol,
        rel_tol=1e-12, abs_tol=1e-24,
    )
    assert math.isclose(
        reservation["demanded_mol"], expected_draw_mol,
        rel_tol=1e-12, abs_tol=1e-24,
    )
    assert math.isclose(reservation["f"], 0.5, rel_tol=1e-12)
    assert reservation["unscaled_o2_credit_mol_by_species"] == {}
    assert reservation["scaled_species"] == ("CrO3",)

    transitions = sim.atom_ledger.transitions[transition_start:]
    o2_transition_names = [
        transition.name for transition in transitions
        if transition.name in {"evaporate_SiO", "evaporate_CrO3"}
    ]
    assert o2_transition_names == ["evaporate_SiO", "evaporate_CrO3"]
    si_o_credit = next(
        transition for transition in transitions
        if transition.name == "evaporate_SiO"
    )
    cr_o3_draw = next(
        transition for transition in transitions
        if transition.name == "evaporate_CrO3"
    )
    assert math.isclose(
        sim._transition_species_mol(
            si_o_credit, side="credits", account=OVERHEAD, species="O2",
        ),
        expected_credit_mol,
        rel_tol=1e-12,
        abs_tol=1e-24,
    )
    assert math.isclose(
        sim._transition_species_mol(
            cr_o3_draw, side="debits", account=OVERHEAD, species="O2",
        ),
        expected_draw_mol * reservation["f"],
        rel_tol=1e-12,
        abs_tol=1e-24,
    )
    supply_flag = "overhead_o2_supply_limited"
    assert all(
        flag.get("code") != supply_flag
        for lot in (*si_o_credit.debits, *si_o_credit.credits)
        for flag in lot.meta.get("flags", ())
    )
    assert any(
        flag.get("code") == supply_flag
        for lot in (*cr_o3_draw.debits, *cr_o3_draw.credits)
        for flag in lot.meta.get("flags", ())
    )


def test_scaled_chain_credit_offsets_draw_without_increasing_available_o2():
    route = CondensationRouteResult()

    reservation = route.reserve_overhead_oxygen(
        0.0,
        species_order=("CrO3",),
        evaporation_o2_debit_mol_by_species={"CrO3": 3.0},
        evaporation_o2_credit_mol_by_species={"CrO3": 1.0},
    )

    assert reservation["available_mol"] == 0.0
    assert reservation["demanded_mol"] == 2.0
    assert reservation["f"] == 0.0
    assert reservation["unscaled_o2_credit_mol_by_species"] == {}
    assert reservation["scaled_species"] == ("CrO3",)


def test_later_self_condensation_credit_cannot_fund_earlier_evaporation_draw():
    route = CondensationRouteResult()

    reservation = route.reserve_overhead_oxygen(
        0.0,
        species_order=("CrO3",),
        evaporation_o2_debit_mol_by_species={"CrO3": 3.0},
        condensation_o2_credit_mol_by_species={"CrO3": 3.0},
    )

    assert reservation["available_mol"] == 0.0
    assert reservation["condensation_o2_credit_mol_by_species"] == {
        "CrO3": 3.0,
    }
    assert reservation["unscaled_o2_credit_mol_by_species"] == {}
    assert reservation["net_demanded_mol_by_species"] == {"CrO3": 3.0}
    assert reservation["demanded_mol"] == 3.0
    assert reservation["f"] == 0.0
    assert reservation["scaled_species"] == ("CrO3",)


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
    initial_k_draw = initial["submitted_o2_debit_mol_by_species"]["K"]
    initial_factor = initial["f"]
    stale_refresh = route.reserve_overhead_oxygen(
        0.5 * demand_mol,
        species_order=("Na2",),
    )
    stale_refresh_notice = dict(
        stale_refresh.get("reservation_refreshed_unlisted_consumer") or {}
    )
    # Let D be the production Na2 booking's O2 debit in mol. The first
    # refreshed allocation spends the remaining 0.5D; the next O2 consumer
    # still needs an explicit reservation at the new zero balance.
    later = route.reserve_overhead_oxygen(
        0.0,
        species_order=("K",),
    )

    assert initial_k_draw > 0.0
    assert stale_refresh["submitted_o2_debit_mol_by_species"]["Na2"] <= (
        0.5 * demand_mol
    )
    assert "reservation_refreshed_unlisted_consumer" not in stale_refresh_notice
    assert stale_refresh["f"] < initial_factor
    assert stale_refresh["o2_supply_flag"]["code"] == (
        "overhead_o2_supply_limited"
    )
    assert later["status"] == "ok"
    assert later["available_mol"] == 0.0
    assert "K" in later["submitted_o2_debit_mol_by_species"]
    assert later["submitted_o2_debit_mol_by_species"]["K"] == 0.0
    assert "reservation_refreshed_unlisted_consumer" not in later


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
