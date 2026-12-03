"""Mutation checks for b-1342 reservation regressions."""

from dataclasses import replace
import math

import pytest

from engines.builtin import condensation_route as route_module
from simulator.condensation import (
    CondensationRouteResult,
    _wall_reaction_booking_aggregates,
)
from tests.chemistry.test_b1342_live_ledger_probe import (
    _commit_competing_carriers,
    _competing_carrier_case,
)
from tests.chemistry.test_b1342_review_probe import (
    OVERHEAD,
    PROVIDER,
    _rounded_o2_request,
    _two_wall_result,
    request_for,
)
from tests.chemistry.test_wall_reaction_ledger import formula_registry


def test_per_carrier_mutation_breaks_the_common_extent(
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim, demands, vapor_mol, route = _competing_carrier_case(
        vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    transitions = _commit_competing_carriers(
        sim, demands, vapor_mol, route, per_carrier=True,
    )

    def overhead_o2(transition):
        return next(
            lot for lot in transition.debits if lot.account == OVERHEAD
        ).species_moles_for()["O2"]

    with pytest.raises(AssertionError):
        assert overhead_o2(transitions["condense_Na"]) == 0.05
    with pytest.raises(AssertionError):
        assert overhead_o2(transitions["condense_K"]) == 0.15


def test_flat_fsum_check_before_write_rejects_sequential_overdraw_mutation(
    monkeypatch, formula_registry,
):
    original_dispatch = PROVIDER.dispatch
    request, available, _demand = _rounded_o2_request(formula_registry)

    def flat_fsum_check_before_write(self, routed_request):
        result = original_dispatch(self, routed_request)
        if routed_request is request and result.transition is not None:
            controls = routed_request.control_inputs
            reactive = float(
                controls["stage3_reactive_alkali"]["oxygen_debit_mol"]
            )
            baffle = float(
                controls["wall_reaction_booking"]["baffle_oxygen_debit_mol"]
            )
            wall = float(
                controls["wall_reaction_booking"]["wall_oxygen_debit_mol"]
            )
            demands = (reactive, baffle, wall)
            factor = min(1.0, available / math.fsum(demands))
            flat_checked = math.fsum(amount * factor for amount in demands)
            baffle_debit = baffle * factor
            wall_debit = wall * factor
            booking_debit = baffle_debit
            if wall_debit > 0.0:
                booking_debit += wall_debit
            submitted = reactive * factor
            if booking_debit > 0.0:
                submitted += booking_debit
            assert flat_checked <= available < submitted
            if submitted > available:
                # The candidate fails before proposal writeback, matching the
                # production submit-order guard rather than returning an
                # overdrawn proposal for a later check to reject.
                return replace(
                    result,
                    status="refused",
                    transition=None,
                    diagnostic={
                        **dict(result.diagnostic),
                        "reason": "overhead_o2_submit_order_exceeds_available",
                    },
                )
            proposal = result.transition
            debits = {
                account: dict(species_mol)
                for account, species_mol in proposal.debits.items()
            }
            debits[OVERHEAD]["O2"] = submitted
            result = replace(
                result,
                transition=replace(proposal, debits=debits),
            )
        return result

    monkeypatch.setattr(PROVIDER, "dispatch", flat_fsum_check_before_write)
    result = PROVIDER().dispatch(request)
    with pytest.raises(AssertionError):
        assert result.status == "ok" and result.transition is not None
    assert result.transition is None


def test_unscaled_stage3_plan_lot_mutation_is_killed_by_committed_debit_check(
    monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    from tests.chemistry.conftest import _build_sim
    from simulator.accounting.formulas import resolve_species_formula

    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    available = 0.25
    sim.atom_ledger.load_external_mol(
        OVERHEAD, {"Na": 2.0, "O2": available}, material_origin="reagent",
    )
    na_molar_mass = resolve_species_formula(
        "Na", sim.species_formula_registry,
    ).molar_mass_kg_per_mol()
    unscaled_plan = {
        "uptake_mol": 2.0,
        "oxygen_debit_mol": 0.5,
        "oxide_product_mol": 1.0,
        "oxide_species": "Na2O",
    }
    route = CondensationRouteResult(
        stage3_reactive_alkali_by_species={"Na": dict(unscaled_plan)},
    )
    original_dispatch = PROVIDER.dispatch

    def restore_unscaled_plan_on_diagnostic(self, request):
        result = original_dispatch(self, request)
        if request.control_inputs.get("species") == "Na" and result.transition is not None:
            diagnostic = dict(result.diagnostic)
            diagnostic["stage3_reactive_alkali"] = dict(unscaled_plan)
            return replace(result, diagnostic=diagnostic)
        return result

    monkeypatch.setattr(PROVIDER, "dispatch", restore_unscaled_plan_on_diagnostic)
    sim._dispatch_condensation_route("Na", 2.0 * na_molar_mass, {}, route)

    transition = sim.atom_ledger.transitions[-1]
    overhead_lot = next(
        lot for lot in transition.debits if lot.account == OVERHEAD
    )
    committed_o2_debit = overhead_lot.species_moles_for()["O2"]
    committed_plan = overhead_lot.meta["stage3_reactive_alkali"]
    assert 0.0 < committed_o2_debit < unscaled_plan["oxygen_debit_mol"]
    assert committed_plan["uptake_mol"] == unscaled_plan["uptake_mol"]
    assert committed_plan["oxygen_debit_mol"] == unscaled_plan["oxygen_debit_mol"]
    with pytest.raises(AssertionError):
        assert committed_plan["oxygen_debit_mol"] == pytest.approx(
            committed_o2_debit, rel=1e-12, abs=1e-30,
        )


def test_rollback_o2_only_mutation_leaves_an_unbalanced_survivor(
    monkeypatch, formula_registry,
):
    original_remove = PROVIDER._remove_rolled_back_wall_reactions

    def rollback_drops_all_wall_oxygen_only(booking, rolled_back_accounts):
        actual = original_remove(booking, rolled_back_accounts)
        legs = [dict(leg) for leg in actual.get("reaction_legs") or ()]
        for leg in legs:
            if str(leg.get("surface") or "") == "wall":
                leg["oxygen_debit_mol"] = 0.0
        actual["reaction_legs"] = legs
        actual.update(_wall_reaction_booking_aggregates(legs))
        return actual

    monkeypatch.setattr(
        PROVIDER,
        "_remove_rolled_back_wall_reactions",
        staticmethod(rollback_drops_all_wall_oxygen_only),
    )
    result, large, _other_wall = _two_wall_result(formula_registry)
    assert result.status == "ok", result.diagnostic
    with pytest.raises(AssertionError):
        assert result.transition.debits[OVERHEAD].get("O2", 0.0) == large / 4.0
    with pytest.raises(AssertionError):
        assert result.transition.atom_balance_proof["O"] == 0.0


def test_zero_supply_refusal_mutation_breaks_predict_and_flag(
    monkeypatch, formula_registry,
):
    original_reserve = CondensationRouteResult.reserve_overhead_oxygen

    def refuse_zero_supply(self, available_mol, *, species_order=()):
        reservation = original_reserve(
            self, available_mol, species_order=species_order,
        )
        if available_mol == 0.0 and reservation["demanded_mol"] > 0.0:
            reservation = {
                **reservation,
                "status": "invalid",
                "reason": "insufficient_overhead_o2_supply",
            }
            object.__setattr__(self, "overhead_o2_reservation", reservation)
        return reservation

    monkeypatch.setattr(
        CondensationRouteResult,
        "reserve_overhead_oxygen",
        refuse_zero_supply,
    )
    request = request_for(
        formula_registry,
        "Na",
        2.0,
        0.0,
        stage3_reactive_alkali={
            "uptake_mol": 2.0,
            "oxygen_debit_mol": 0.5,
            "oxide_product_mol": 1.0,
            "oxide_species": "Na2O",
        },
    )
    result = route_module.BuiltinCondensationRouteProvider().dispatch(request)
    with pytest.raises(AssertionError):
        assert result.status == "ok"
