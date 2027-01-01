"""One fO2 per row, shared by every engine (d-180).

The general ladder is the seeding order from d-160/d-163:

1. printed fO2, followed by explicitly admitted source-derived pressure (tier 5);
2. printed Fe3+/ΣFe through the Kress91 inverse;
3. the experiment's controlled atmosphere or buffer, including the
   effusion oxygen-mass-balance closure; unsupported FeO(l) metal-saturation
   activity targets are refused under d-305;
4. for melt activity, phase-composition, and valence-ratio quantities,
   ambient air on a non-vacuum study, stated and flagged; vacuum and Knudsen
   studies never use the ambient rung and retain their existing
   vacuum/intrinsic decision;
5. the melt's intrinsic fO2, flagged borrowed, for other quantities.

Knudsen vapour rows keep printed fO2 and explicit atmosphere/buffer routes
first, then use a measured same-cell oxygen condition, then congruent effusion
before composition-only redox estimates. If its melt composition or
temperature is missing, the row does not resolve.

Tiers 1, 2, 4 and 5 share one numeric fO2. Tier 3 can be a numeric measured
same-cell pressure, or an effusion closure whose shared input is not a number.

Tiers 1 and the atmosphere part of tier 3 reuse ``oxygen_condition`` routes.
The Kress inverse lives in ``simulator.fe_redox``. The effusion closure is
the existing oxygen-balance solver; this module only names the route.
Tier 4 is the stated ambient-air default for melt activity, phase
composition, and valence ratio. Other quantities retain
``intrinsic_melt_fO2``, the ledger diagnostic in this tree (the d-160
feedstock seeder is not on this commit). A
row that resolves nothing returns None; callers refuse every engine the same
way.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal

import simulator.battery.waypoints as _waypoints

from simulator.battery.enums import (
    AmountBasis,
    Authority,
    FO2Channel,
    Fo2Mode,
    MELT_ACTIVITY_QUANTITIES,
    MethodToken,
    Phase,
    PHASE_COMPOSITION_QUANTITIES,
    ReferenceStateConvention,
    NoticeKind,
    Quantity,
    ValueKind,
)
from simulator.battery.composition import composition_wt_pct
from simulator.battery.identity import Identity, quantity_token
from simulator.battery.redox_fields import (
    FE3_FE2_RATIO_PRINTED_FIELDS,
    FERRIC_FRACTION_FIELDS,
)
from simulator.battery.oxygen_balance import _cell_oxygen_class
from simulator.battery.oxygen_identity import (
    _atmosphere_kind,
    valence_printed_atmosphere_labels,
)
from simulator.battery.records import (
    Composition,
    Experiment,
    FO2Control,
    Located,
    Locator,
    Notice,
    Observation,
    SweepGas,
    Value,
    nominal_pressure_pa,
)
from simulator.battery.source_declarations import (
    SOURCE_DECLARATIONS,
    declared_static_co_partial_pressure,
    declared_static_oxygen_partial_pressure,
)
from simulator.state_types import State
from simulator.source_ids import RYS_SOURCE_ID
from simulator.battery.waypoints import (
    Waypoint,
    WaypointAuthority,
    WaypointResult,
    oxygen_condition,
)
from simulator.oxygen_buffers import log10_fo2_c_co_bar, stated_co_regime_notice
from simulator.physical_constants import ATM_PA_DECIMAL, BAR_PA_DECIMAL, PA_PER_BAR

_TIER1_DIRECT_ROUTES = frozenset({
    "oxygen_partial_pressure_to_log_fO2",
    "oxygen_sweep_partial_pressure",
    "oxygen_sweep_component_partial_pressure",
})
_TIER3_ATMOSPHERE_ROUTES = (
    "observation_gas_composition",
    "observation_gas_couple_equilibrium",
    "graphite_c_co_buffer",
    "buffer_relation",
)
_VACUUM_ROUTE = "vacuum_total_pressure_upper_bound"
_EFFUSION_ROUTE = "effusion_oxygen_balance"
_BLANK_CARRIER = frozenset({"", "none", "n/a", "na", "absent", "unknown", "null"})
_TEMPERATURE_UNSET = object()
_AMBIENT_DEFAULT_QUANTITIES = (
    MELT_ACTIVITY_QUANTITIES
    | PHASE_COMPOSITION_QUANTITIES
    | frozenset({Quantity.VALENCE_RATIO})
)

# Keep the existing ladder import path while waypoints owns the decision.
is_vacuum_study = _waypoints._is_vacuum_study


def _source_rule(source_id: str | None, key: str):
    """The declaration. Pressure values stay on the typed getters."""
    return SOURCE_DECLARATIONS.get(source_id or "", {}).get(key)


def _locator_from_rule(rule) -> Locator | None:
    if rule is None or not rule.locator:
        return None
    return Locator(**dict(rule.locator))


def _declared_static_co_pressure(
    experiment: Experiment | None,
    observation: Observation | None,
    quantity: Quantity | None,
) -> Located[Decimal] | None:
    if not (
        experiment is not None
        and experiment.method.is_value
        and experiment.method.value is MethodToken.STATIC_EQUILIBRIUM
        and observation is not None
        and quantity is Quantity.EQUILIBRIUM_PHASE_COMPOSITION
    ):
        return None
    pressure_Pa = declared_static_co_partial_pressure(observation.source_id)
    if pressure_Pa is None:
        return None
    rule = _source_rule(observation.source_id, "static_co_partial_pressure_Pa")
    return Located(State.of(pressure_Pa), locator=_locator_from_rule(rule))


def _declared_static_oxygen_pressure(
    experiment: Experiment | None,
    observation: Observation | None,
    quantity: Quantity | None,
) -> tuple[Located[Decimal], str] | None:
    if not (
        experiment is not None
        and experiment.method.is_value
        and experiment.method.value is MethodToken.STATIC_EQUILIBRIUM
        and observation is not None
        and quantity in PHASE_COMPOSITION_QUANTITIES
    ):
        return None
    declared = declared_static_oxygen_partial_pressure(observation.source_id)
    if declared is None:
        return None
    pressure_Pa, reason = declared
    rule = _source_rule(
        observation.source_id, "static_oxygen_partial_pressure_Pa"
    )
    return (
        Located(State.of(pressure_Pa), locator=_locator_from_rule(rule)),
        reason,
    )


def _source_static_atmosphere_kind(
    experiment: Experiment | None,
    observation: Observation | None,
    quantity: Quantity | None,
) -> str | None:
    """Name a printed static atmosphere condition that blocks ambient-air fO2."""

    if not (
        experiment is not None
        and experiment.method.is_value
        and experiment.method.value is MethodToken.STATIC_EQUILIBRIUM
        and observation is not None
        and quantity in PHASE_COMPOSITION_QUANTITIES
    ):
        return "not_static_phase_row"
    if _declared_static_co_pressure(experiment, observation, quantity) is not None:
        return "source_declared_buffer_pressure"
    if _declared_static_oxygen_pressure(experiment, observation, quantity) is not None:
        return "source_declared_oxygen_pressure"
    identity = _identity(observation)
    if identity is not None and has_printed_fo2(observation, identity):
        return "printed_oxygen_pressure"
    pressure_defaulted = (observation.provenance or {}).get(
        "_score_static_total_pressure_default"
    ) is True
    if (
        identity is not None
        and not pressure_defaulted
        and identity.total_pressure_Pa is not None
        and identity.total_pressure_Pa.is_value
    ):
        return "printed_total_pressure"
    point_pressure = (observation.point_conditions or {}).get("total_pressure_Pa")
    if (
        point_pressure is not None
        and point_pressure.inference is None
        and point_pressure.state.is_value
    ):
        return "printed_total_pressure"
    pressure_environment = experiment.pressure_environment
    environment_pressure = pressure_environment.total_pressure_Pa
    if environment_pressure.state.is_value and environment_pressure.inference is None:
        return "printed_total_pressure"
    condition_pressure = any(
        "pressure" in name.casefold()
        and located.state.is_value
        and located.inference is None
        for name, located in experiment.conditions.items()
    )
    if condition_pressure:
        return "printed_total_pressure"
    sweep = pressure_environment.sweep_gas
    if sweep.state.is_value and sweep.inference is None:
        return "printed_sweep_gas"
    control = experiment.fO2_control
    if control is not None and (
        (
            control.oxygen_partial_pressure_Pa is not None
            and control.oxygen_partial_pressure_Pa.state.is_value
            and control.oxygen_partial_pressure_Pa.inference is None
        )
        or (
            control.buffer is not None
            and control.buffer.state.is_value
            and control.buffer.inference is None
        )
        or (
            control.gas_ratio is not None
            and control.gas_ratio.value.state.is_value
            and control.gas_ratio.value.inference is None
        )
    ):
        return "printed_oxygen_control"
    if experiment.ambient_pressure_evidence is not None:
        return "printed_ambient_pressure_evidence"
    if pressure_environment.pressure_profile is not None:
        return "printed_pressure_profile"
    if pressure_environment.pumping:
        return "printed_pumping_condition"
    if pressure_environment.gauge:
        return "printed_pressure_gauge"
    point_pressure = (observation.point_conditions or {}).get("total_pressure_Pa")
    vacuum_texts = [
        pressure_environment.total_pressure_Pa.state.reason,
        (
            pressure_environment.total_pressure_Pa.locator.note
            if pressure_environment.total_pressure_Pa.locator is not None
            else None
        ),
        (
            pressure_environment.cell_internal_pressure_note.state.value
            if pressure_environment.cell_internal_pressure_note is not None
            and pressure_environment.cell_internal_pressure_note.state.is_value
            else None
        ),
        (
            pressure_environment.cell_internal_pressure_note.locator.note
            if pressure_environment.cell_internal_pressure_note is not None
            and pressure_environment.cell_internal_pressure_note.locator is not None
            else None
        ),
        sweep.state.reason,
        sweep.locator.note if sweep.locator is not None else None,
        experiment.locator.note if experiment.locator is not None else None,
        point_pressure.state.reason if point_pressure is not None else None,
        (
            point_pressure.locator.note
            if point_pressure is not None and point_pressure.locator is not None
            else None
        ),
        observation.locator.note if observation.locator is not None else None,
    ]
    if any(
        isinstance(text, str)
        and ("vacuum" in text.casefold() or "in vacuo" in text.casefold())
        for text in vacuum_texts
    ):
        return "printed_vacuum"
    return None


@dataclass(frozen=True)
class ResolvedFo2:
    log10_fO2_bar: float
    tier: int
    route: str
    borrowed: bool
    # Set when the printed source is a pascal value. Callers command
    # float(Pa)/1e5 rather than 10**log so that printed row stays bit-identical.
    po2_bar: float | None = None
    # Tier-3 effusion. The shared input is the closure condition. ``log10``
    # is NaN and ``po2_bar`` is None; callers must not command 10**log.
    # ``cell_material`` is the modelled reservoir (W or Mo), or None.
    closure: bool = False
    cell_material: str | None = None
    # Physics-95 rung is separate from the existing generic ``tier`` taxonomy.
    physics_rung: int | None = None
    # Owner regime text copied onto the scorer notice. None for routes
    # that do not carry one. Not a second fO2 calculation.
    notice: str | None = None
    defaulted: bool = False


_PHYSICS_RUNG_LABELS = {
    1: "printed_fO2_or_buffer",
    2: "measured_same_cell_oxygen",
    3: "congruent_effusion_balance",
    4: "refusal",
}


def fo2_tier_notice(quantity: Quantity, resolved: ResolvedFo2) -> Notice:
    reason = f"fo2_tier={resolved.tier}"
    if resolved.physics_rung is not None:
        reason += (
            f"; physics_rung={resolved.physics_rung}:"
            f"{_PHYSICS_RUNG_LABELS[resolved.physics_rung]}"
        )
    # Regime text sits before route= so score.py's route=(.+) capture
    # stays equal to ResolvedFo2.route.
    if resolved.notice:
        reason += f"; {resolved.notice}"
    reason += f"; route={resolved.route}"
    if resolved.borrowed:
        reason += "; borrowed"
    if resolved.route.endswith("rys_pO2_calculated_from_pNa_not_independent"):
        reason += "; source-calculated pO2 from observed pNa omitted as a circular condition"
        kind = NoticeKind.INPUT_OMITTED
    elif resolved.route.endswith("rys_pO2_provenance_unknown"):
        reason += "; row-level pO2 provenance unknown; treated as non-independent"
        kind = NoticeKind.PRESSURE_PROVENANCE_UNKNOWN
    elif resolved.route == "source_derived_oxygen":
        kind = NoticeKind.OUT_OF_CERTIFIED_BAND
    elif resolved.defaulted:
        kind = NoticeKind.FALLBACK
    elif resolved.route == "source_declared_oxygen_pressure_interval":
        kind = NoticeKind.APPROXIMATE_PRESSURE
    else:
        kind = (
            NoticeKind.OUT_OF_CERTIFIED_BAND
            if resolved.borrowed
            else NoticeKind.SOURCE_DISAGREEMENT
        )
    band = (
        "pO2=10^-8 to 10^-9 atm; midpoint=10^-8.5 atm; input +/-0.5 dex"
        if resolved.route == "source_declared_oxygen_pressure_interval"
        else f"borrowed fO2: {resolved.route}"
        if resolved.borrowed
        else None
    )
    authority = (
        Authority.EXTRAPOLATED
        if resolved.defaulted or resolved.route == "source_derived_oxygen"
        else Authority.BRIDGE if resolved.borrowed else None
    )
    source = destination = None
    if kind is NoticeKind.FALLBACK:
        source = "unavailable oxygen pressure"
        destination = (
            "ambient air oxygen pressure"
            if resolved.route == "ambient_air_default"
            else "printed vacuum total-pressure ceiling"
        )
    return Notice(
        kind=kind,
        source=source,
        destination=destination,
        affected_quantities=(quantity,),
        reason=reason,
        origin="fo2_ladder",
        band=band,
        authority=authority,
        fo2_mode=Fo2Mode.SHARED_LADDER,
    )


def fo2_refusal_notice(quantity: Quantity) -> Notice:
    return Notice(
        kind=NoticeKind.INPUT_OMITTED,
        affected_quantities=(quantity,),
        reason=f"physics_rung=4:{_PHYSICS_RUNG_LABELS[4]}",
        origin="fo2_ladder",
    )


def engine_intrinsic_fo2_notice(quantity: Quantity) -> Notice:
    """Record an engine's own redox calculation with no supplied fO2."""

    return Notice(
        kind=NoticeKind.INPUT_OMITTED,
        affected_quantities=(quantity,),
        reason="engine intrinsic redox; no fO2 supplied",
        origin="fo2_ladder",
        fo2_mode=Fo2Mode.ENGINE_INTRINSIC,
    )


def derived_fo2_condition(observation: Observation) -> bool:
    """True when the row's oxygen is derived rather than printed.

    A pure pressure-unit conversion stays printed (d-216, source_oxygen).
    """

    from simulator.battery.source_oxygen import (
        oxygen_pressure_point,
        pressure_has_only_unit_conversion,
    )

    point = oxygen_pressure_point(observation)
    if point is not None:
        if point.inference is not None and not pressure_has_only_unit_conversion(point):
            return True
        note = point.locator.note if point.locator is not None else None
        if note is not None and "derived condition" in note.casefold():
            return True
    return any(
        notice.kind is NoticeKind.PRESSURE_PROVENANCE_UNKNOWN
        and isinstance(notice.reason, str)
        and notice.reason.startswith("fO2_Pa is a DERIVED condition")
        for notice in observation.notices
    )


def has_printed_fo2(observation: Observation, identity: Identity) -> bool:
    from simulator.battery.source_oxygen import printed_source_pressure

    if _rys_oxygen_measurement_status(observation, None) not in {
        None,
        "measured_independent",
    }:
        return False
    if derived_fo2_condition(observation):
        return False
    fo2 = identity.fO2_Pa
    if fo2 is not None and fo2.is_value and fo2.value is not None:
        return True
    return printed_source_pressure(observation) is not None


def valence_pressure_defaults(
    identity: Identity, observation: Observation, experiment: Experiment | None, bench: object | None,
) -> tuple[bool, ResolvedFo2 | None]:
    """Return eligibility for 1 atm total and, only for printed air, oxygen."""
    # Even a printed interval that cannot command a point precludes a default.
    pressures = (
        identity.total_pressure_Pa,
        (observation.point_conditions or {}).get("total_pressure_Pa"),
        experiment.pressure_environment.total_pressure_Pa if experiment else None,
    )
    if any(getattr(p, "state", p).is_value for p in pressures if p is not None):
        return False, None
    labels = valence_printed_atmosphere_labels(observation.point_conditions)
    log = (observation.point_conditions or {}).get("fO2_log")
    oxygen = has_printed_fo2(observation, identity) or (
        isinstance(log, Located) and log.state.is_value and log.inference is None
    )
    if not (labels or oxygen) or is_vacuum_study(experiment, bench, observation):
        return False, None
    # Pressure stated inside a gas label also outranks an ambient assumption.
    container = experiment.sample.container if experiment is not None else None
    evidence = labels
    if container is not None and container.state.is_value:
        evidence += (container.state.value,)
    if any(
        re.search(r"\b(?:sealed|ampou?le|vacuum)\b|\d\s*(?:atm|[mk]?bar|[kmg]?pa|torr)\b", text, re.I)
        for text in evidence
    ):
        return False, None
    if oxygen or derived_fo2_condition(observation) or not all(
        (kind := _atmosphere_kind(label)) and kind[0] == "air" for label in labels
    ):
        return True, None
    return True, _ambient_air_default()


def resolve_row_fo2(
    experiment: Experiment | None,
    bench: object | None,
    observation: Observation | None,
    *,
    composition: Composition | None = None,
    composition_moles: Mapping[str, object] | None = None,
    composition_wt: Mapping[str, float] | None = None,
    temperature_K: float | None | object = _TEMPERATURE_UNSET,
    oxygen: WaypointResult | None = None,
    source_oxygen_bar: float | None = None,
    quantity: Quantity | None = None,
) -> ResolvedFo2 | None:
    """Resolve one fO2 for this row. None when every tier fails.

    An explicit ``temperature_K=None`` means the caller already knows the
    row has no positive point temperature. The identity temperature is used
    only when the caller does not pass one.

    ``quantity`` selects both the effusion closure and the melt-activity /
    phase-composition / valence-ratio ambient-air default. A non-vapour
    quantity never takes the vapour closure.
    """

    identity = _identity(observation)
    provenance = (observation.provenance or {}) if observation else {}
    if provenance.get("oxygen_inferred_from_predicted_quantity"):
        return None
    if temperature_K is _TEMPERATURE_UNSET:
        temperature = _temperature_K(identity, None)
    elif isinstance(temperature_K, (int, float)):
        temperature = _temperature_K(None, float(temperature_K))
    else:
        temperature = None
    redox_label = (
        quantity in (Quantity.FE3_FE2_RATIO, Quantity.VALENCE_RATIO)
        and observation is not None
        and bool(valence_printed_atmosphere_labels(observation.point_conditions))
    )
    if oxygen is None and experiment is not None and (bench is not None or redox_label):
        oxygen = oxygen_condition(experiment, bench, observation)
    routes = _oxygen_routes(experiment, bench, observation, oxygen)
    static_co_pressure = _declared_static_co_pressure(
        experiment, observation, quantity
    )
    static_oxygen_pressure = _declared_static_oxygen_pressure(
        experiment, observation, quantity
    )
    if static_co_pressure is not None:
        assert experiment is not None
        # The paper says the mixed C-CO/Si-SiO2 potential is C-CO-dominated,
        # with a_C=1 and P_CO=1 atm (published p. 518, PDF p. 5). Put that
        # source condition into the existing oxygen_condition owner at score
        # time; neither the extract nor its observation is changed.
        locator = static_co_pressure.locator
        buffer_experiment = replace(
            experiment,
            fO2_control=FO2Control(
                channel=State.of(FO2Channel.BUFFER),
                buffer=Located(State.of("C-CO"), locator=locator),
            ),
            pressure_environment=replace(
                experiment.pressure_environment,
                sweep_gas=Located(
                    State.of(
                        SweepGas(
                            species="CO",
                            flow_sccm=State.unknown("flow is not printed"),
                        partial_pressure_Pa=static_co_pressure.state,
                        )
                    ),
                    locator=locator,
                ),
            ),
        )
        # oxygen_condition's C-CO route uses the printed CO partial pressure
        # directly; this source has no Bench record, and no bench quantity is
        # an input to that route.
        routes = (*oxygen_condition(buffer_experiment, bench, observation).routes, *routes)
    knudsen_vapour = _vapour_quantity(quantity) and _is_knudsen(experiment)
    rys_row_oxygen_unverified = (
        _rys_oxygen_measurement_status(observation, quantity)
        not in {None, "measured_independent"}
    )
    for route in routes:
        if (
            rys_row_oxygen_unverified
            and route.route in {
                "observation_fO2_log",
                "observation_fO2_Pa_to_log_fO2",
            }
        ):
            continue
        if _is_tier1(route, observation):
            log = _log_point(route.value)
            if log is not None:
                return ResolvedFo2(
                    log, 1, route.route, False,
                    physics_rung=1 if knudsen_vapour else None,
                )
    printed = (
        None
        if rys_row_oxygen_unverified
        else _printed_identity_bar(observation, identity)
    )
    if printed is not None:
        bar, log = printed
        return ResolvedFo2(
            log, 1, "identity_fO2_Pa", False, po2_bar=bar,
            physics_rung=1 if knudsen_vapour else None,
        )
    reason = provenance.get("derived_oxygen")
    if reason and observation is not None and not rys_row_oxygen_unverified:
        from simulator.battery.source_oxygen import oxygen_pressure_point

        point = oxygen_pressure_point(observation)
        if point is not None and derived_fo2_condition(observation):
            value = point.state.value
            bar = _pascal_point_to_bar(value if isinstance(value, Value) else Value.point_of(value))
            if bar is not None:
                if provenance.get("oxygen_caveat"):
                    reason += " " + provenance["oxygen_caveat"]
                return ResolvedFo2(
                    math.log10(bar), 5, "source_derived_oxygen", False,
                    po2_bar=bar, notice=reason,
                )
    if static_oxygen_pressure is not None:
        located_pressure, source_reason = static_oxygen_pressure
        assert located_pressure.state.is_value
        pressure_value = Value.point_of(located_pressure.state.value)
        oxygen_control = FO2Control(
            channel=State.of(FO2Channel.COMMANDED),
            oxygen_partial_pressure_Pa=Located(
                State.of(pressure_value), locator=located_pressure.locator
            ),
        )
        oxygen_experiment = replace(experiment, fO2_control=oxygen_control)
        source_route = next(
            (
                route
                for route in oxygen_condition(
                    oxygen_experiment, bench, observation
                ).routes
                if route.route == "oxygen_partial_pressure_to_log_fO2"
            ),
            None,
        )
        pressure_bar = _pascal_point_to_bar(pressure_value)
        log = None if source_route is None else _log_point(source_route.value)
        if log is not None and pressure_bar is not None:
            return ResolvedFo2(
                log,
                3,
                "source_declared_oxygen_pressure_interval",
                True,
                po2_bar=pressure_bar,
                notice=(
                    f"{source_reason}; geometric-midpoint engine input; "
                    "input range +/-0.5 dex"
                ),
            )
    if _source_static_atmosphere_kind(experiment, observation, quantity) is None:
        air = _atmosphere_kind("air at 1 atm")
        if air is not None:
            _label, oxygen_mole_fraction, total_pressure_bar = air
            assert total_pressure_bar is not None
            oxygen_pressure = ATM_PA_DECIMAL * oxygen_mole_fraction
            oxygen_control = FO2Control(
                channel=State.of(FO2Channel.COMMANDED),
                oxygen_partial_pressure_Pa=Located(
                    State.of(Value.point_of(oxygen_pressure))
                ),
            )
            ambient_experiment = replace(experiment, fO2_control=oxygen_control)
            ambient_route = next(
                (
                    route
                    for route in oxygen_condition(
                        ambient_experiment, bench, observation
                    ).routes
                    if route.route == "oxygen_partial_pressure_to_log_fO2"
                ),
                None,
            )
            oxygen_value = Value.point_of(oxygen_pressure)
            pressure_bar = _pascal_point_to_bar(oxygen_value)
            log = None if ambient_route is None else _log_point(ambient_route.value)
            if log is not None and pressure_bar is not None:
                return ResolvedFo2(
                    log,
                    3,
                    "ambient_air_fO2_default",
                    True,
                    po2_bar=pressure_bar,
                    notice=(
                        "DP-010 stated default: dry ambient air at 1 atm; "
                        "no source atmosphere, vacuum, pO2, or total pressure "
                        "condition is printed"
                    ),
                )
    weights = _weight_percent(composition, composition_moles, composition_wt, identity)
    # On a Knudsen vapour row, an unprinted ferric ratio or melt redox estimate
    # does not replace the cell's explicit oxygen control or effusion balance.
    # A measured iron split cannot supply oxygen for its own prediction
    # or mask an independent buffer on a printed gas-ratio run.
    if not knudsen_vapour and not redox_label:
        tier2 = _tier2(observation, weights, temperature, experiment, bench, identity)
        if tier2 is not None:
            return tier2
    for route in routes:
        if route.route in _TIER3_ATMOSPHERE_ROUTES:
            log = _log_point(route.value)
            if log is not None:
                route_notice = route.notice
                if (
                    static_co_pressure is not None
                    and route.route == "graphite_c_co_buffer"
                ):
                    rule = _source_rule(
                        None if observation is None else observation.source_id,
                        "static_co_partial_pressure_Pa",
                    )
                    source_flag = None if rule is None else rule.notice
                    route_notice = "; ".join(
                        item for item in (source_flag, route_notice) if item
                    )
                return ResolvedFo2(
                    log, 3, route.route, False,
                    physics_rung=1 if knudsen_vapour else None,
                    notice=route_notice,
                )
    atmosphere = _gas_ratio_fo2(experiment, temperature, quantity)
    if atmosphere is not None:
        if knudsen_vapour:
            return ResolvedFo2(
                atmosphere.log10_fO2_bar,
                atmosphere.tier,
                atmosphere.route,
                atmosphere.borrowed,
                po2_bar=atmosphere.po2_bar,
                closure=atmosphere.closure,
                cell_material=atmosphere.cell_material,
                physics_rung=1,
            )
        return atmosphere
    if knudsen_vapour and source_oxygen_bar is not None:
        try:
            bar = float(source_oxygen_bar)
        except (TypeError, ValueError, ArithmeticError):
            bar = math.nan
        if math.isfinite(bar) and bar > 0.0:
            return ResolvedFo2(
                math.log10(bar),
                3,
                "source_linked_oxygen_condition",
                False,
                po2_bar=bar,
                physics_rung=2,
            )
    if (
        observation is not None
        and observation.source_id == "rego-1985-na2o-sio2-transpiration"
        and identity is not None
        and getattr(identity.species, "formula", None) == "Na"
        and quantity is Quantity.P_PARTIAL
        and temperature is not None
        and math.isfinite(temperature)
        and temperature > 0.0
    ):
        total_pressure = identity.total_pressure_Pa
        if (
            total_pressure is not None
            and total_pressure.is_value
            and total_pressure.value is not None
        ):
            pressure_pa = nominal_pressure_pa(total_pressure)
            p_co_bar = (
                math.nan if pressure_pa is None else float(pressure_pa) / PA_PER_BAR
            )
            if math.isfinite(p_co_bar) and p_co_bar > 0.0:
                # Rego reports graphite under a CO-only cover, so the stated
                # CO pressure is the row's total pressure. Its observed pNa is
                # the target and does not enter this source condition.
                # Same owner as graphite_c_co_buffer; this fallback runs only
                # when that waypoint was not built. It uses the row's total
                # pressure, so the regime is the total-P branch.
                return ResolvedFo2(
                    log10_fo2_c_co_bar(temperature, p_co_bar),
                    3,
                    "rego_c_co_two_species_approximation",
                    False,
                    physics_rung=1,
                    notice=stated_co_regime_notice(used_total_pressure=True),
                )
    if knudsen_vapour and (temperature is None or not weights):
        return None
    closure = _effusion_closure(
        experiment,
        bench,
        observation,
        temperature_K=temperature,
        quantity=quantity,
        weights=weights,
    )
    if closure is not None:
        provenance = _rys_pO2_provenance(observation, quantity)
        if provenance is not None:
            return replace(closure, route=f"{closure.route}; {provenance}")
        return closure
    if metal_saturation_activity_refusal(experiment, observation, quantity) is not None:
        return None
    vacuum_route = vacuum_pressure_route(
        experiment, bench, observation, oxygen=oxygen
    )
    if vacuum_route is not None:
        log = _log_point(vacuum_route.value)
        row_pressure_sources = ()
        if observation is not None:
            row_pressure_sources = (
                (
                    f"observation[{observation.observation_id}]"
                    ".point_conditions.total_pressure_Pa",
                    (observation.point_conditions or {}).get(
                        "total_pressure_Pa"
                    ),
                ),
            )
        vacuum_pressure_sources = (
            (
                "observation.identity.total_pressure_Pa",
                None if identity is None else identity.total_pressure_Pa,
            ),
            *row_pressure_sources,
            (
                "experiment.pressure_environment.total_pressure_Pa",
                None
                if experiment is None
                else experiment.pressure_environment.total_pressure_Pa,
            ),
        )
        vacuum_ceiling_pa = next(
            (
                ceiling
                for source, candidate in vacuum_pressure_sources
                if source in vacuum_route.inputs
                and (
                    pressure_value := _waypoints._printed_pressure_value(candidate)
                ) is not None
                and (
                    ceiling := _waypoints._printed_total_pressure_upper_bound_pa(
                        pressure_value
                    )
                ) is not None
            ),
            None,
        )
        vacuum_notice_prefix = (
            "stated_default_fo2: defaulted_fields=fO2_Pa; "
            "original_reason=printed total-pressure ceiling used as "
            "the fO2 call point; the ceiling is a bound, not a "
            "measurement of pO2; authority=extrapolated; "
        )
        if log is not None and vacuum_ceiling_pa is not None:
            po2_bar = vacuum_ceiling_pa / BAR_PA_DECIMAL
            return ResolvedFo2(
                log,
                3,
                vacuum_route.route,
                False,
                po2_bar=float(po2_bar),
                notice=(
                    f"{vacuum_notice_prefix}default=printed total-pressure ceiling="
                    f"{vacuum_ceiling_pa} Pa; pO2={vacuum_ceiling_pa} Pa"
                ),
                defaulted=True,
            )
        if log is not None:
            return ResolvedFo2(
                log,
                3,
                vacuum_route.route,
                False,
                notice=(
                    f"{vacuum_notice_prefix}"
                    f"default={vacuum_route.notice or 'printed vacuum bound'}"
                ),
                defaulted=True,
            )
    if quantity in _AMBIENT_DEFAULT_QUANTITIES:
        if not _waypoints._is_vacuum_study(
            experiment, bench, observation, oxygen=oxygen
        ):
            _, selected_pressure, _ = _waypoints._prediction_pressure_selection(
                identity, observation, experiment, bench
            )
            total_pressure_pa = (
                None
                if selected_pressure is None
                else (
                    selected_pressure.point
                    if selected_pressure.kind is ValueKind.POINT
                    else selected_pressure.bound_value
                )
            )
            return _ambient_air_default(
                total_pressure_pa,
                total_pressure_is_upper_bound=(
                    selected_pressure is not None
                    and selected_pressure.kind is ValueKind.BOUND
                ),
            )
    if _knudsen_blocks_intrinsic(experiment, observation, quantity):
        return None
    return _tier4(weights, temperature)


def _metal_saturation_declared(experiment: Experiment | None) -> bool:
    if experiment is None or experiment.sample.form is None:
        return False
    form = experiment.sample.form.state
    if not form.is_value or not isinstance(form.value, str):
        return False
    folded = form.value.casefold()
    return any(
        marker in folded
        for marker in ("liquid iron", "solid iron", "liquid fe", "solid fe")
    )


def metal_saturation_activity_refusal(
    experiment: Experiment | None,
    observation: Observation | None,
    quantity: Quantity | None = None,
) -> Notice | None:
    """Typed d-305 refusal for an FeO(l) activity that would seed its own fO2."""

    if not _metal_saturation_declared(experiment):
        return None
    identity = _identity(observation)
    resolved_quantity = quantity or (
        None if identity is None else quantity_token(identity)
    )
    if (
        observation is None
        or identity is None
        or resolved_quantity is not Quantity.ACTIVITY
        or identity.species.formula.strip().casefold() != "feo"
        or identity.species.phase is None
        or not identity.species.phase.is_value
        or identity.species.phase.value is not Phase.L
    ):
        return None
    reference_state = identity.reference_state
    if (
        reference_state is None
        or not reference_state.is_value
        or reference_state.value.convention
        is not ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER
        or reference_state.value.endmember.formula.strip().casefold() != "feo"
        or reference_state.value.endmember.phase is None
        or not reference_state.value.endmember.phase.is_value
        or reference_state.value.endmember.phase.value is not Phase.L
    ):
        return None
    return Notice(
        kind=NoticeKind.INPUT_OMITTED,
        affected_quantities=(Quantity.ACTIVITY,),
        reason=(
            "d-305: metal-saturation FeO(l) activity target cannot supply its "
            "own fO2; fO2 and a_FeO must be solved jointly from bulk composition"
        ),
        origin="fo2_ladder",
    )


def _rys_oxygen_measurement_status(
    observation: Observation | None, quantity: Quantity | None,
) -> str | None:
    identity = _identity(observation)
    if (
        observation is None
        or observation.source_id != RYS_SOURCE_ID
        or identity is None
        or getattr(identity.species, "formula", None) != "Na"
        or (quantity or quantity_token(identity)) is not Quantity.P_PARTIAL
    ):
        return None
    status = (observation.provenance or {}).get(
        "oxygen_measurement_status", "unknown"
    )
    return status if isinstance(status, str) else "unknown"


def _rys_pO2_provenance(
    observation: Observation | None, quantity: Quantity | None,
) -> str | None:
    status = _rys_oxygen_measurement_status(observation, quantity)
    if status is None:
        return None
    if (
        status == "calculated_from_pNa"
        or derived_fo2_condition(observation)
    ):
        return "rys_pO2_calculated_from_pNa_not_independent"
    return "rys_pO2_provenance_unknown"


def _identity(observation: Observation | None) -> Identity | None:
    if observation is None or not isinstance(observation.identity, Identity):
        return None
    return observation.identity


def _temperature_K(identity: Identity | None, explicit: float | None) -> float | None:
    if explicit is not None:
        try:
            number = float(explicit)
        except (TypeError, ValueError):
            return None
        if math.isfinite(number) and number > 0.0:
            return number
        return None
    if identity is None or identity.temperature_K is None:
        return None
    state = identity.temperature_K
    if not state.is_value or state.value is None:
        return None
    try:
        number = float(state.value)
    except (TypeError, ValueError):
        return None
    if math.isfinite(number) and number > 0.0:
        return number
    return None


def _oxygen_routes(
    experiment: Experiment | None,
    bench: object | None,
    observation: Observation | None,
    oxygen: WaypointResult | None,
) -> tuple[Waypoint, ...]:
    if oxygen is None and experiment is not None and bench is not None:
        oxygen = oxygen_condition(experiment, bench, observation)
    if oxygen is None:
        return ()
    return oxygen.routes


def vacuum_pressure_route(
    experiment: Experiment | None,
    bench: object | None,
    observation: Observation | None,
    *,
    oxygen: WaypointResult | None = None,
) -> Waypoint | None:
    """Return the vacuum pressure rung selected from the oxygen evidence."""

    return next(
        (
            route
            for route in _oxygen_routes(experiment, bench, observation, oxygen)
            if route.route == _VACUUM_ROUTE
        ),
        None,
    )


def _ambient_air_default(
    total_pressure_pa: Decimal | None = None,
    *,
    total_pressure_is_upper_bound: bool = False,
) -> ResolvedFo2 | None:
    atmosphere = _atmosphere_kind("air at 1 atm")
    if atmosphere is None:
        return None
    _name, oxygen_fraction, atmospheric_pressure_bar = atmosphere
    if atmospheric_pressure_bar is None:
        return None
    if total_pressure_pa is None:
        total_pressure_pa = atmospheric_pressure_bar * BAR_PA_DECIMAL
    if not total_pressure_pa.is_finite() or total_pressure_pa <= 0:
        return None
    # Dalton's law gives pO2 = xO2 * Ptotal; with xO2 below one this keeps
    # the oxygen partial pressure at or below the printed total pressure.
    # Convert Pa to bar with P_bar = P_Pa / (100000 Pa/bar).
    po2_pa = oxygen_fraction * total_pressure_pa
    if po2_pa > total_pressure_pa:
        return None
    po2_bar = po2_pa / BAR_PA_DECIMAL
    if not po2_bar.is_finite() or po2_bar <= 0:
        return None
    if total_pressure_is_upper_bound:
        default_text = (
            "ambient air at printed total-pressure upper bound="
            f"{total_pressure_pa} Pa; bound, not a measurement"
        )
    elif total_pressure_pa == atmospheric_pressure_bar * BAR_PA_DECIMAL:
        default_text = "ambient air at 1 atm"
    else:
        default_text = f"ambient air at printed total pressure={total_pressure_pa} Pa"
    return ResolvedFo2(
        float(po2_bar.log10()),
        4,
        "ambient_air_default",
        False,
        po2_bar=float(po2_bar),
        notice=(
            "stated_default_fo2: defaulted_fields=fO2_Pa; "
            "original_reason=no printed or admissible fO2 condition on a "
            "non-vacuum study; authority=extrapolated; "
            f"default={default_text} (pO2={po2_pa} Pa)"
        ),
        defaulted=True,
    )


def _is_tier1(route: Waypoint, observation: Observation | None) -> bool:
    if route.route == "observation_fO2_log":
        return route.authority is WaypointAuthority.PRINTED
    if route.route == "observation_fO2_Pa_to_log_fO2":
        if observation is None or derived_fo2_condition(observation):
            return False
        from simulator.battery.source_oxygen import (
            oxygen_pressure_point,
            pressure_has_only_unit_conversion,
        )

        point = oxygen_pressure_point(observation)
        return point is not None and pressure_has_only_unit_conversion(point)
    return route.route in _TIER1_DIRECT_ROUTES


def _log_point(value: object) -> float | None:
    if not isinstance(value, Value) or value.kind is not ValueKind.POINT:
        return None
    if value.point is None:
        return None
    try:
        number = float(value.point)
    except (TypeError, ValueError, ArithmeticError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _printed_identity_bar(
    observation: Observation | None, identity: Identity | None
) -> tuple[float, float] | None:
    if observation is None or identity is None:
        return None
    if not has_printed_fo2(observation, identity):
        return None
    state = identity.fO2_Pa
    if state is None or not state.is_value or state.value is None:
        return None
    try:
        bar = float(state.value) / PA_PER_BAR
    except (TypeError, ValueError, ArithmeticError):
        return None
    if not math.isfinite(bar) or bar <= 0.0:
        return None
    return bar, math.log10(bar)


def _weight_percent(
    composition: Composition | None,
    composition_moles: Mapping[str, object] | None,
    composition_wt: Mapping[str, float] | None,
    identity: Identity | None,
) -> dict[str, float] | None:
    if composition_wt:
        return {
            str(name): float(amount)
            for name, amount in composition_wt.items()
            if _positive_finite(amount)
        } or None
    comp = composition
    if comp is None and composition_moles:
        comp = Composition(
            "oxides",
            tuple(
                (str(name), Decimal(str(amount)))
                for name, amount in composition_moles.items()
            ),
            AmountBasis.MOLE_FRACTION,
        )
    if comp is None and identity is not None and identity.composition is not None:
        state = identity.composition
        if state.is_value and isinstance(state.value, Composition):
            comp = state.value
    if comp is None:
        return None
    from simulator.melt_backend.alphamelts import MELTS_OXIDE_ALIASES
    from simulator.melt_backend.base import is_printed_total_iron_alias
    from simulator.accounting.exceptions import (
        UnparseableCompositionComponent,
        UnknownSpeciesError,
    )

    # Total-iron aliases are a missing-fO2 refusal, not an unparseable
    # component. Validate their non-alias siblings first so an unparseable
    # composition component still receives its typed refusal. No partial
    # weights: a mass would let tier 4 fill.
    aliases = {
        str(name)
        for name, amount in comp.components
        if _positive_finite(amount)
        and is_printed_total_iron_alias(str(name), MELTS_OXIDE_ALIASES)
    }
    if aliases:
        siblings = tuple(
            (name, amount)
            for name, amount in comp.components
            if _positive_finite(amount) and str(name) not in aliases
        )
        if siblings:
            try:
                composition_wt_pct(Composition(comp.basis, siblings, comp.amount_basis))
            except UnparseableCompositionComponent:
                raise
            except (UnknownSpeciesError, ValueError, TypeError, ArithmeticError):
                pass
        return None

    try:
        return composition_wt_pct(comp)
    except UnparseableCompositionComponent:
        raise
    except (UnknownSpeciesError, ValueError, TypeError, ArithmeticError):
        return None


def _positive_finite(value: object) -> bool:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and number > 0.0


def _printed_number(observation: Observation | None, key: str) -> float | None:
    if observation is None:
        return None
    located = (observation.point_conditions or {}).get(key)
    if located is None or located.inference is not None or not located.state.is_value:
        return None
    raw = located.state.value
    if isinstance(raw, Value):
        if raw.kind is not ValueKind.POINT or raw.point is None:
            return None
        raw = raw.point
    try:
        number = float(raw)
    except (TypeError, ValueError, ArithmeticError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _tier2(
    observation: Observation | None,
    weights: dict[str, float] | None,
    temperature_K: float | None,
    experiment: Experiment | None,
    bench: object | None,
    identity: Identity | None,
) -> ResolvedFo2 | None:
    if temperature_K is None:
        return None
    fraction, source = _printed_ferric_fraction(observation, weights)
    if fraction is None:
        return None
    pressure_bar, pressure_route = _kress_pressure_bar(
        experiment, bench, observation, identity
    )
    mol_fractions: Mapping[str, float] = {}
    if weights:
        from simulator.fe_redox import (
            Kress91InvalidControls,
            melt_mol_fractions_for_kress91,
        )

        try:
            mol_fractions = melt_mol_fractions_for_kress91(weights)
        except Kress91InvalidControls:
            mol_fractions = {}
    from simulator.fe_redox import (
        Kress91InvalidControls,
        kress91_log10_fO2_from_fe3_over_sigma_fe,
    )

    try:
        log = kress91_log10_fO2_from_fe3_over_sigma_fe(
            fe3_over_sigma_fe=fraction,
            mol_fractions=mol_fractions,
            T_K=temperature_K,
            pressure_bar=pressure_bar,
        )
    except Kress91InvalidControls:
        return None
    if not math.isfinite(log):
        return None
    return ResolvedFo2(
        log,
        2,
        f"kress_inverse:{source};pressure={pressure_route}",
        False,
    )


def _printed_ferric_fraction(
    observation: Observation | None,
    weights: dict[str, float] | None,
) -> tuple[float | None, str]:
    for key in FERRIC_FRACTION_FIELDS:
        number = _printed_number(observation, key)
        if number is not None and 0.0 < number < 1.0:
            return number, key
    for key in FE3_FE2_RATIO_PRINTED_FIELDS:
        ratio = _printed_number(observation, key)
        if ratio is not None and ratio > 0.0:
            fraction = ratio / (1.0 + ratio)
            if 0.0 < fraction < 1.0:
                return fraction, key
    if not weights:
        return None, ""
    from simulator.feedstock_composition import iron_oxide_values

    try:
        feo, fe2o3 = iron_oxide_values(weights)
    except ValueError:
        return None, ""
    if feo <= 0.0 or fe2o3 <= 0.0:
        return None, ""
    from simulator.battery.migrate import fe3_fe2_ratio_from_oxide_wt_pct

    ratio = fe3_fe2_ratio_from_oxide_wt_pct(Decimal(str(fe2o3)), Decimal(str(feo)))
    if ratio is None or ratio <= 0:
        return None, ""
    fraction = float(ratio / (Decimal(1) + ratio))
    if not 0.0 < fraction < 1.0:
        return None, ""
    return fraction, "FeO+Fe2O3"


def _kress_pressure_bar(
    experiment: Experiment | None,
    bench: object | None,
    observation: Observation | None,
    identity: Identity | None,
) -> tuple[float, str]:
    if identity is not None and identity.total_pressure_Pa is not None:
        state = identity.total_pressure_Pa
        if state.is_value and state.value is not None:
            pascal = nominal_pressure_pa(state)
            if pascal is not None and pascal.is_finite() and pascal > 0:
                return float(pascal) / PA_PER_BAR, "identity.total_pressure_Pa"
    if experiment is not None and bench is not None:
        from simulator.battery.waypoints import (
            _prediction_pressure_waypoint,
            pressure_boundary,
        )

        boundary = _prediction_pressure_waypoint(
            pressure_boundary(experiment, bench, observation),
            experiment.method,
        )
        if boundary is not None:
            log_bar = _pascal_point_to_bar(boundary.value)
            if log_bar is not None:
                return log_bar, boundary.route
    return 1.0, "kress_reference_1_bar"


def _pascal_point_to_bar(value: object) -> float | None:
    if not isinstance(value, Value) or value.kind is not ValueKind.POINT:
        return None
    if value.point is None or value.point <= 0:
        return None
    try:
        bar = float(value.point) / PA_PER_BAR
    except (TypeError, ValueError, ArithmeticError):
        return None
    if not math.isfinite(bar) or bar <= 0.0:
        return None
    return bar


def _gas_couple_log_fo2(
    species: dict[str, float], temperature_K: float, quantity: Quantity | None,
) -> tuple[float, str] | None:
    """Shared numeric owner for experiment controls and printed run ratios."""
    from simulator.chemistry.offgas_fo2 import OffgasFO2Unavailable, _couple_log10_fO2, imposed_fo2

    try:
        if quantity in (Quantity.FE3_FE2_RATIO, Quantity.VALENCE_RATIO) and species.keys() == {"H2", "H2O"}:
            from simulator.battery.identity import log10K_from_delta_fG_kJ_mol
            from simulator.reference_data.janaf import _formation_gibbs_energy_kj_per_mol_at

            # H2 + 1/2 O2 = H2O(g) at ideal gas equilibrium. Total pressure
            # cancels in dimensionless r = pH2O/pH2. K = r/sqrt(pO2/p°),
            # so pO2/bar = (r/K)^2 for p° = 1 bar. JANAF ΔfG°(water)
            # in kJ/mol references H2 and O2. At 1873 K r=1 gives
            # -7.970 dex vs Holzheid IW -8.214.
            gibbs = _formation_gibbs_energy_kj_per_mol_at("H-064", temperature_K)
            log_k = log10K_from_delta_fG_kJ_mol(gibbs, temperature_K)
            log = _couple_log10_fO2(species["H2O"] / species["H2"], float(log_k))
            owner = "_couple_log10_fO2; JANAF H-064"
        else:
            log = imposed_fo2(species, temperature_K).log10_fO2
            owner = "imposed_fo2"
    except (OffgasFO2Unavailable, ValueError, ArithmeticError):
        return None
    return (log, owner) if log is not None and math.isfinite(log) else None


def _gas_ratio_fo2(
    experiment: Experiment | None, temperature_K: float | None, quantity: Quantity | None,
) -> ResolvedFo2 | None:
    if experiment is None or temperature_K is None or experiment.fO2_control is None:
        return None
    ratio = experiment.fO2_control.gas_ratio
    if ratio is None or not ratio.value.state.is_value:
        return None
    raw = ratio.value.state.value
    if isinstance(raw, Value):
        if raw.kind is not ValueKind.POINT or raw.point is None:
            return None
        raw = raw.point
    try:
        number = float(raw)
    except (TypeError, ValueError, ArithmeticError):
        return None
    if not math.isfinite(number) or number <= 0.0:
        return None
    result = _gas_couple_log_fo2(
        {ratio.numerator_species: number, ratio.denominator_species: 1.0}, temperature_K, quantity,
    )
    if result is None:
        return None
    log, owner = result
    return ResolvedFo2(
        log, 3, "experiment_gas_ratio", False,
        notice=owner if owner != "imposed_fo2" else None,
    )


def _is_knudsen(experiment: Experiment | None) -> bool:
    return bool(
        experiment is not None
        and experiment.method.is_value
        and experiment.method.value is MethodToken.KNUDSEN_EFFUSION
    )


def _vapour_quantity(quantity: Quantity | None) -> bool:
    if quantity is None:
        return False
    from simulator.battery.validate import _VAPOUR_EQUILIBRIUM

    return quantity in _VAPOUR_EQUILIBRIUM


def _named_carrier(species: str | None) -> bool:
    if species is None:
        return False
    return species.strip().casefold() not in _BLANK_CARRIER


def _has_carrier_gas(experiment: Experiment | None) -> bool:
    """True when the experiment states a real sweep or carrier gas."""

    if experiment is None:
        return False
    located = experiment.pressure_environment.sweep_gas
    state = getattr(located, "state", None)
    if state is None or not state.is_value or state.value is None:
        return False
    gas = state.value
    if _named_carrier(getattr(gas, "species", None)):
        return True
    for component in getattr(gas, "components", None) or ():
        if _named_carrier(getattr(component, "species", None)):
            return True
    for alternative in getattr(gas, "alternatives", None) or ():
        if _named_carrier(getattr(alternative, "species", None)):
            return True
    return False


def _formula_has_oxygen(formula: str) -> bool:
    elements = []
    token = ""
    for character in formula:
        if character.isupper():
            if token:
                elements.append(token)
            token = character
        elif character.islower() and token:
            token += character
        elif token and not character.isalpha():
            elements.append(token)
            token = ""
    if token:
        elements.append(token)
    return "O" in elements and any(element != "O" for element in elements)


def _oxide_or_melt(weights: dict[str, float] | None) -> bool:
    if not weights:
        return False
    return all(_formula_has_oxygen(name) for name in weights)


def _effusion_closure(
    experiment: Experiment | None,
    bench: object | None,
    observation: Observation | None,
    *,
    temperature_K: float | None,
    quantity: Quantity | None,
    weights: dict[str, float] | None,
) -> ResolvedFo2 | None:
    """Tier-3 oxygen mass balance, after atmosphere routes and before vacuum.

    Knudsen vapor rows close when melt composition and temperature are known.
    A uniform W/Mo reservoir adds modelled wall-oxide channels; an unmodelled
    wall uses melt-only closure and is flagged by the scorer. Any other
    congruent vaporisation of a pure oxide or an oxide melt, with no carrier
    gas, closes for a partial or reference pressure. p_sat outside Knudsen
    effusion stays not an oxygen input.
    """

    if not _vapour_quantity(quantity) or experiment is None or observation is None:
        return None
    identity = _identity(observation)
    if identity is not None and has_printed_fo2(observation, identity):
        return None
    if _has_carrier_gas(experiment):
        return None
    if _is_knudsen(experiment):
        if temperature_K is None or not weights:
            return None
        materials = None if bench is None else getattr(bench, "cell_materials", None)
        _material_class, material = _cell_oxygen_class(materials)
        return ResolvedFo2(
            float("nan"),
            3,
            _EFFUSION_ROUTE,
            False,
            closure=True,
            cell_material=material,
            physics_rung=3,
        )
    if quantity is Quantity.P_SAT or not _oxide_or_melt(weights):
        return None
    return ResolvedFo2(
        float("nan"),
        3,
        _EFFUSION_ROUTE,
        False,
        closure=True,
        cell_material=None,
        physics_rung=3,
    )


def _knudsen_blocks_intrinsic(
    experiment: Experiment | None,
    observation: Observation | None,
    quantity: Quantity | None,
) -> bool:
    """A Knudsen row that did not close does not borrow the melt's intrinsic fO2."""

    if not _vapour_quantity(quantity) or not _is_knudsen(experiment):
        return False
    if observation is None:
        return True
    identity = _identity(observation)
    if identity is not None and has_printed_fo2(observation, identity):
        return False
    return True


def _tier4(
    weights: dict[str, float] | None, temperature_K: float | None
) -> ResolvedFo2 | None:
    if temperature_K is None or not weights:
        return None
    from simulator.fe_redox import intrinsic_melt_fO2

    log = float(intrinsic_melt_fO2(weights, temperature_K))
    if not math.isfinite(log):
        return None
    return ResolvedFo2(log, 4, "intrinsic_melt_fO2", True)
