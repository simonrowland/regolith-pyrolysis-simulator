"""Run-only capture for invalid overhead-O2 reservations.

Load with ``-p probe_runs.b1342_o2_balance_capture``. This plugin observes
reservation calls and ledger state without changing their results.
"""

from __future__ import annotations

import copy
import inspect
import json
import math
from collections import defaultdict
from collections.abc import Mapping
from typing import Any

from simulator.condensation import CondensationRouteResult
from simulator.evaporation import EvaporationFluxRefusal, EvaporationMixin


_PREFIX = "B1342_O2_CAPTURE "
_OVERHEAD = "process.overhead_gas"
_original_reserve = None
_original_dispatch = None
_nodeid = ""
_active_dispatch: dict[str, Any] | None = None
_reservations: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
_flushed: set[tuple[Any, ...]] = set()


def _json_safe(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return "NaN" if math.isnan(value) else "+Infinity" if value > 0 else "-Infinity"
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (tuple, list, set, frozenset)):
        return [_json_safe(item) for item in value]
    return value


def _emit(record: Mapping[str, Any]) -> None:
    try:
        print(
            _PREFIX + json.dumps(_json_safe(dict(record)), sort_keys=True, allow_nan=False),
            flush=True,
        )
    except Exception:
        return


def _simulator_and_caller() -> tuple[Any | None, str | None]:
    if _active_dispatch is not None:
        return _active_dispatch["simulator"], "_dispatch_condensation_route"
    frame = inspect.currentframe()
    try:
        frame = frame.f_back if frame is not None else None
        while frame is not None:
            candidate = frame.f_locals.get("self")
            if hasattr(candidate, "atom_ledger") and hasattr(candidate, "melt"):
                return candidate, frame.f_code.co_name
            frame = frame.f_back
    finally:
        del frame
    return None, None


def _context(simulator: Any | None, caller: str | None) -> dict[str, Any]:
    melt = getattr(simulator, "melt", None)
    campaign = getattr(melt, "campaign", None)
    return {
        "test_nodeid": _nodeid,
        "campaign": str(getattr(campaign, "name", "") or ""),
        "hour": getattr(melt, "hour", None),
        "campaign_hour": getattr(melt, "campaign_hour", None),
        "caller": caller,
        "species": _active_dispatch.get("species") if _active_dispatch else None,
    }


def _hour_key(simulator: Any | None, context: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        id(simulator), context["test_nodeid"], context["campaign"],
        context["hour"], context["campaign_hour"],
    )


def _demand_snapshot(
    route: CondensationRouteResult,
    kwargs: Mapping[str, Any],
) -> tuple[dict[str, float], dict[str, float], float]:
    raw_order = kwargs.get("species_order")
    if raw_order is None or isinstance(raw_order, (tuple, list)):
        carriers = tuple(raw_order or ())
    else:
        carriers = ()
    if not carriers:
        carriers = tuple(
            route.wall_route_species_order
            or sorted(
                set(route.stage3_reactive_alkali_by_species)
                | set(route.wall_reaction_booking_by_species)
                | set(kwargs.get("evaporation_o2_debit_mol_by_species") or {})
            )
        )

    evaporation = {
        str(species): float(demand)
        for species, demand in (
            kwargs.get("evaporation_o2_debit_mol_by_species") or {}
        ).items()
    }
    credits = {
        str(species): float(credit)
        for species, credit in (
            kwargs.get("evaporation_o2_credit_mol_by_species") or {}
        ).items()
    }
    route_demand = route._submitted_condensation_o2_debits(
        carriers, set(carriers), 1.0,
    )
    gross = {
        species: math.fsum((
            float(route_demand.get(species, 0.0)),
            float(evaporation.get(species, 0.0)),
        ))
        for species in carriers
    }
    net = {
        species: max(
            0.0,
            demand - (credits.get(species, 0.0) if evaporation.get(species, 0.0) > 0.0 else 0.0),
        )
        for species, demand in gross.items()
    }
    return gross, net, math.fsum(net.values())


def _previous_reservation(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    return {
        "status": value.get("status"),
        "A_mol": value.get("available_mol"),
        "f": value.get("f"),
        "residual_mol": value.get("o2_draw_residual_mol", value.get("residual_mol")),
        "committed_evaporation_species": value.get("committed_evaporation_species"),
        "committed_condensation_species": value.get("committed_condensation_species"),
        "consumers": [
            {
                key: row[key]
                for key in (
                    "consumer", "species", "surface", "demanded_mol",
                    "reserved_mol", "booking_leg_index",
                )
                if key in row
            }
            for row in (value.get("consumers") or ())
            if isinstance(row, Mapping)
        ],
    }


def _ledger_snapshot(simulator: Any | None) -> tuple[Any, list[dict[str, Any]]]:
    ledger = getattr(simulator, "atom_ledger", None)
    if ledger is None:
        return None, []
    try:
        fresh_o2 = float(ledger.mol_by_account(_OVERHEAD).get("O2", 0.0) or 0.0)
    except Exception as exc:
        fresh_o2 = f"read_error:{type(exc).__name__}:{exc}"
    transitions = []
    try:
        for transition in reversed(ledger.transitions):
            mol = {
                side: math.fsum(
                    float(lot.species_moles_for().get("O2", 0.0) or 0.0)
                    for lot in getattr(transition, side)
                    if lot.account == _OVERHEAD
                )
                for side in ("debits", "credits")
            }
            if mol["debits"] or mol["credits"]:
                transitions.append({
                    "name": transition.name,
                    "debit_o2_mol": mol["debits"],
                    "credit_o2_mol": mol["credits"],
                })
                if len(transitions) == 5:
                    break
    except Exception as exc:
        transitions.append({"read_error": f"{type(exc).__name__}:{exc}"})
    return fresh_o2, list(reversed(transitions))


def _reserve_wrapper(
    route: CondensationRouteResult,
    available_mol: float,
    *args: Any,
    **kwargs: Any,
) -> dict[str, Any]:
    previous_ref = route.overhead_o2_reservation
    try:
        previous = copy.deepcopy(previous_ref)
    except Exception:
        previous = previous_ref
    try:
        available_input = float(available_mol)
    except (TypeError, ValueError, OverflowError):
        available_input = repr(available_mol)
    try:
        gross, net, computed_demand = _demand_snapshot(route, kwargs)
    except Exception:
        gross, net, computed_demand = {}, {}, None
    try:
        simulator, caller = _simulator_and_caller()
        context = _context(simulator, caller)
    except Exception:
        simulator, context = None, {"test_nodeid": _nodeid}

    result = _original_reserve(route, available_mol, *args, **kwargs)
    try:
        fresh_o2, transitions = _ledger_snapshot(simulator)
        result_consumers = result.get("consumers", ())
        result_gross = result.get("gross_demanded_mol")
        result_net = result.get("net_demanded_mol_by_species")
        event = {
            "record_type": "reservation_runup",
            **context,
            "available_input_mol": available_input,
            "available_mol": result.get("available_mol", available_input),
            "pre_batch_available_mol": result.get(
                "pre_batch_available_mol", available_input,
            ),
            "demanded_mol": result.get("demanded_mol", computed_demand),
            "gross_demand_by_species": gross,
            "gross_demanded_mol": result_gross,
            "net_demand_by_species": result_net or net,
            "consumers": result_consumers or (previous or {}).get("consumers", ()),
            "previous_reservation": _previous_reservation(previous),
            "result_status": result.get("status"),
            "reason": result.get("reason"),
            "fresh_ledger_overhead_o2_mol": fresh_o2,
            "last_5_overhead_o2_transitions": transitions,
        }
        key = _hour_key(simulator, context)
        _reservations[key].append(event)

        if result.get("status") == "invalid":
            returned = result.get("available_mol", available_input)
            try:
                returned = float(returned)
            except (TypeError, ValueError):
                returned = math.nan
            try:
                input_value = float(available_input)
            except (TypeError, ValueError):
                input_value = math.nan
            if result is previous_ref:
                branch = "existing_non_ok_reservation_return"
            elif not math.isfinite(input_value) or input_value < 0.0:
                branch = "initial_balance_validation"
            elif not math.isfinite(returned):
                branch = "available_after_unscaled_credits_validation"
            elif result.get("reason") == "invalid_overhead_o2_demand":
                branch = "computed_demand_validation"
            else:
                branch = f"invalid_return:{result.get('reason')}"

            if key not in _flushed:
                for reservation in _reservations[key]:
                    _emit(reservation)
                _flushed.add(key)
            _emit({
                "record_type": "invalid_return",
                **context,
                "branch": branch,
                "reason": result.get("reason"),
                "available_input_mol": available_input,
                "available_mol": result.get("available_mol", available_input),
                "pre_batch_available_mol": result.get(
                    "pre_batch_available_mol", available_input,
                ),
                "demanded_mol": result.get("demanded_mol", computed_demand),
                "gross_demand_by_species": gross,
                "net_demand_by_species": result_net or net,
                "previous_reservation": _previous_reservation(previous),
                "fresh_ledger_overhead_o2_mol": fresh_o2,
                "last_5_overhead_o2_transitions": transitions,
            })
    except Exception as exc:
        _emit({
            "record_type": "capture_diagnostic_error",
            "test_nodeid": _nodeid,
            "error": f"{type(exc).__name__}:{exc}",
        })
    return result


def _dispatch_wrapper(
    simulator: EvaporationMixin,
    species: str,
    condensed_kg: float,
    sp_data: dict[str, Any],
    route: CondensationRouteResult,
) -> float:
    global _active_dispatch
    previous_dispatch = _active_dispatch
    _active_dispatch = {"simulator": simulator, "species": str(species)}
    try:
        return _original_dispatch(
            simulator, species, condensed_kg, sp_data, route,
        )
    except EvaporationFluxRefusal as exc:
        if exc.reason == "invalid_overhead_o2_balance":
            try:
                fresh_o2, transitions = _ledger_snapshot(simulator)
                _emit({
                    "record_type": "caller_failure",
                    **_context(simulator, "_dispatch_condensation_route"),
                    "reason": exc.reason,
                    "diagnostic": exc.diagnostic,
                    "fresh_ledger_overhead_o2_mol": fresh_o2,
                    "last_5_overhead_o2_transitions": transitions,
                })
            except Exception:
                pass
        raise
    finally:
        _active_dispatch = previous_dispatch


def pytest_configure(config: Any) -> None:
    del config
    global _original_reserve, _original_dispatch
    _original_reserve = CondensationRouteResult._reserve_overhead_oxygen
    _original_dispatch = EvaporationMixin._dispatch_condensation_route
    CondensationRouteResult._reserve_overhead_oxygen = _reserve_wrapper
    EvaporationMixin._dispatch_condensation_route = _dispatch_wrapper


def pytest_runtest_setup(item: Any) -> None:
    global _nodeid
    _nodeid = item.nodeid
    _reservations.clear()
    _flushed.clear()


def pytest_unconfigure(config: Any) -> None:
    del config
    if _original_reserve is not None:
        CondensationRouteResult._reserve_overhead_oxygen = _original_reserve
    if _original_dispatch is not None:
        EvaporationMixin._dispatch_condensation_route = _original_dispatch
