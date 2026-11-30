"""Evidence-preserving bench waypoints and per-consumer readiness."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import StrEnum
from collections.abc import Iterator, Mapping

from simulator.accounting.formulas import resolve_species_formula
from simulator.battery.decimal_tokens import decimal_token
from simulator.battery.enums import (
    AmountBasis,
    FO2Channel,
    MethodToken,
    Quantity,
    ValueKind,
)
from simulator.battery.composition_roles import is_initial_charge_composition
from simulator.battery.composition import (
    excluded_component_notice_reason,
    partition_engine_components,
)
from simulator.battery.migrate import (
    _COMPOSITION_COMPONENTS,
    _COMPOSITION_COMPONENTS_REQUIRING_ENGINE_LISTING,
    _COMPOSITION_COMPONENTS_RETAINED_BY_DEFAULT,
    _MASS_PERCENT_MAXIMUM_DROPPED_UNKNOWN,
    _MASS_PERCENT_MAXIMUM_KEPT_SUM,
    _MASS_PERCENT_RENORMALIZE_ABOVE,
    _experiment_pressure_is_chamber_background,
    _is_engine_oxide_component,
    _knudsen_effusion_chamber_background_not_for_identity,
    _mass_percent_kept_total,
    _printed_mass_percent_map_refusal,
    _printed_composition_map as _migration_printed_composition_map,
    _unrecognized_printed_chemical_components,
    invalid_run_composition,
)
from simulator.battery.records import (
    Bench,
    Composition,
    Derivation,
    Experiment,
    Located,
    Locator,
    Observation,
    StandardState,
    State,
    ThermalSchedule,
    Value,
    as_decimal,
    nominal_pressure_pa,
)
from simulator.lab_schedule import LAB_SCHEDULE_PRESSURE_FLOOR_MBAR
from simulator.physical_constants import (
    BAR_PA_DECIMAL,
    GAS_CONSTANT_DECIMAL,
    STANDARD_ATMOSPHERE_PA,
)
from simulator.transport_constants import COLLISION_DIAMETERS_M, FREE_MOLECULAR_KNUDSEN_MIN
from simulator.source_ids import SOSSI_SOURCE_ID


VACUUM_PRESSURE_UPPER_BOUND_ROUTE = "vacuum_total_pressure_upper_bound"


class WaypointAuthority(StrEnum):
    PRINTED = "printed"
    DERIVED = "derived"
    EXTRAPOLATED = "extrapolated"
    ASSUMED = "assumed"


class WaypointFlag(StrEnum):
    GEOMETRIC_ONLY = "geometric_only"
    ASSUMPTION = "assumption"


class GapReason(StrEnum):
    MISSING_EVIDENCE = "missing_evidence"
    CONSUMER_INPUT_NOT_SUPPLIED = "consumer_input_not_supplied"
    UNSUPPORTED_PRINT_FORM = "unsupported_print_form"
    # A printed interval is a real fact, but a point consumer cannot run on a
    # range: the typed refusal says "interval printed, engine needs a point"
    # instead of hiding the form behind the generic unsupported kind.
    INTERVAL_NEEDS_POINT = "interval_needs_point"
    BELOW_PRESSURE_FLOOR = "below_pressure_floor"
    OUTSIDE_PRESSURE_REGIME = "outside_pressure_regime"
    SINGLE_SPECIES_CHARGE = "single_species_charge"
    # The row names a reference the engine does not report. Both conventions
    # are on the gap. Nothing is converted from one to the other.
    REFERENCE_STATE_MISMATCH = "reference_state_mismatch"
    # Pure-substance engine-reference tabulation. The generator declares
    # derivation.pure_substance_reference; identity.composition is
    # not_applicable. engine_point reproduces a melt composition at a bench
    # point; that consumer does not apply. Scored by the pure-phase consumer.
    PURE_SUBSTANCE_REFERENCE = "pure_substance_reference"
    # Permanent typed absence: several apparatuses are cited and the no-select
    # ruling forbids picking one, so no acquisition can ever close this gap.
    UNATTRIBUTABLE_BY_CONSTRUCTION = "unattributable_by_construction"
    # The work is in the store but has no observation a point consumer can
    # score. Context rows are not observations, and absence is not a zero.
    NO_SCOREABLE_OBSERVATIONS = "no_scoreable_observations"


def is_invalid_row_composition_gap(
    waypoint: str, reason: GapReason, missing: tuple[str, ...]
) -> bool:
    return (
        waypoint == "normalized_composition"
        and reason is GapReason.UNSUPPORTED_PRINT_FORM
        and any(
            path.startswith("observation[")
            and path.endswith(".point_conditions.composition")
            for path in missing
        )
    )


class UnknownCompositionRelationError(ValueError):
    """A composition derivation relation lacks an explicit provenance mapping."""


class ReadinessStatus(StrEnum):
    READY = "ready"
    PARTIAL = "partial"
    GAP = "gap"
    NOT_APPLICABLE = "not_applicable"


@dataclass(frozen=True)
class Waypoint:
    name: str
    value: Value | Mapping[str, object] | tuple[object, ...]
    route: str
    authority: WaypointAuthority
    inputs: tuple[str, ...]
    flags: tuple[WaypointFlag, ...] = ()
    notice: str | None = None
    # Structured conversion on a derived route. Notice text is not the record.
    inference: Derivation | None = None


@dataclass(frozen=True)
class WaypointAbsence:
    name: str
    reason: GapReason
    missing: tuple[str, ...]


@dataclass(frozen=True)
class WaypointResult:
    name: str
    selected: Waypoint | None
    routes: tuple[Waypoint, ...]
    absence: WaypointAbsence | None = None


@dataclass(frozen=True)
class PredictionPressure:
    """Pressure selected by a scoring owner and passed to oxygen inversion."""

    value: State
    route: str


@dataclass(frozen=True)
class SpeciesWaypoints(Mapping[str, WaypointResult]):
    by_species: Mapping[str, WaypointResult]
    absence: WaypointAbsence | None = None
    # Printed composition keys carrying a numeric wt% that no route could
    # charge (e.g. unknown molar mass). Consumers must refuse the reduced
    # charge set rather than score it as complete.
    dropped: tuple[str, ...] = ()

    def __getitem__(self, key: str) -> WaypointResult:
        return self.by_species[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.by_species)

    def __len__(self) -> int:
        return len(self.by_species)


@dataclass(frozen=True)
class ReadinessGap:
    waypoint: str
    reason: GapReason
    missing: tuple[str, ...] = ()


@dataclass(frozen=True)
class KnudsenInput:
    value: Value
    locators: tuple[Locator, ...]


@dataclass(frozen=True)
class KnudsenConsistencyNotice:
    knudsen_number: Value
    threshold: Decimal
    inputs: Mapping[str, KnudsenInput]
    collision_species: str
    kind: str = "knudsen_regime_inconsistency"


@dataclass(frozen=True)
class ConsumerReadiness:
    consumer: str
    status: ReadinessStatus
    gaps: tuple[ReadinessGap, ...]
    engine: str | None = None
    notices: tuple[KnudsenConsistencyNotice, ...] = ()
    flags: tuple[Mapping[str, object], ...] = ()


_AUTHORITY_RANK = {
    WaypointAuthority.PRINTED: 3,
    WaypointAuthority.DERIVED: 2,
    WaypointAuthority.EXTRAPOLATED: 1,
    WaypointAuthority.ASSUMED: 1,
}
_PI = Decimal("3.141592653589793238462643383279502884197")
_R = GAS_CONSTANT_DECIMAL
# This is a battery-readiness classification for the evidence band. Runtime
# lab schedules below it are still executed and carry an extrapolation notice.
RPS_PRESSURE_FLOOR_PA = as_decimal(LAB_SCHEDULE_PRESSURE_FLOOR_MBAR) * Decimal("100")
ENGINE_POINT_CONSUMERS = (
    "internal-analytical",
    "alphamelts",
    "thermoengine",
    "vaporock",
    "magemin",
    "cached-real",
    "openimcc",
)
# Engines whose equilibrate result carries per-species activities. This list
# does not imply gamma support; coefficients stay on their separate result map.
MELT_ACTIVITY_ENGINES = (
    "alphamelts",
    "thermoengine",
    "openimcc",
    "internal-analytical",
    "magemin",
)
# Activity and activity coefficient only. Interaction parameters stay on
# engine_point; they are not this observable.
MELT_ACTIVITY_OBSERVABLES = frozenset({Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT})


def _result(
    name: str,
    routes: list[Waypoint],
    missing: tuple[str, ...] = (),
    *,
    present: Mapping[str, bool] | None = None,
) -> WaypointResult:
    # Callers pass routes best-first. The evidence ladder (was the source
    # printed or inferred, and how direct is the derivation) is known only
    # where the routes are built; selecting here by route-name prefix or a
    # second authority sort would discard that ladder.
    selected = routes[0] if routes else None
    # `present` is an OR-set evaluated for this context. A resolved member is
    # not missing. A bare tuple is already the evaluated absence (dynamic
    # refusal sites pass it through unchanged).
    if present is not None:
        evaluated = tuple(label for label, is_present in present.items() if not is_present)
        # A presence map can mark every member located while no route accepts
        # any of them. An empty missing list would claim nothing is absent;
        # name the whole set instead.
        if not evaluated and selected is None:
            evaluated = tuple(present)
        missing = evaluated
    absence = None if selected else WaypointAbsence(name, GapReason.MISSING_EVIDENCE, missing)
    return WaypointResult(name, selected, tuple(routes), absence)


def _located_present(located: Located | None) -> bool:
    return located is not None and located.state.is_value


def _value(located: Located[Value] | None) -> Value | None:
    if located is None or not located.state.is_value:
        return None
    value = located.state.value
    return value if isinstance(value, Value) else None


def _condition_value(experiment: Experiment, name: str) -> Value | None:
    located = experiment.conditions.get(name)
    if located is None or not located.state.is_value:
        return None
    raw = located.state.value
    return raw if isinstance(raw, Value) else Value.point_of(raw)


def _point_condition(
    experiment: Experiment, observation: Observation | None, key: str, name: str
) -> Waypoint | None:
    if observation is None:
        return None
    if observation.experiment_id != experiment.experiment_id:
        raise ValueError("Observation belongs to a different experiment")
    located = (observation.point_conditions or {}).get(key)
    if located is None or not located.state.is_value:
        return None
    raw = located.state.value
    if not isinstance(raw, (Value, Decimal, int, float, str)):
        return None
    try:
        value = raw if isinstance(raw, Value) else Value.point_of(raw)
    except (ValueError, TypeError, ArithmeticError):
        return None
    return Waypoint(
        name, value, f"observation_{key}", WaypointAuthority.DERIVED if located.inference else WaypointAuthority.PRINTED,
        (f"observation[{observation.observation_id}].point_conditions.{key}",),
    )


def _positive_range(value: Value) -> tuple[Decimal | None, Decimal | None]:
    if value.kind is ValueKind.POINT and value.point is not None and value.point >= 0:
        return value.point, value.point
    if value.kind is ValueKind.INTERVAL:
        if value.interval_low is not None and value.interval_low >= 0:
            return value.interval_low, value.interval_high
    if value.kind is ValueKind.BOUND and value.bound_value is not None:
        if value.bound_operator in {"<", "<=", "≤"}:
            return Decimal(0), value.bound_value
        if value.bound_operator in {">", ">=", "≥"}:
            return value.bound_value, None
    return None, None


def _range_value(low: Decimal | None, high: Decimal | None, approximate: bool = False) -> Value | None:
    if low is not None and high is not None:
        if low == high:
            return Value(ValueKind.POINT, point=low, approximate=approximate)
        return Value(ValueKind.INTERVAL, interval_low=low, interval_high=high, approximate=approximate)
    if low is not None:
        return Value(ValueKind.BOUND, bound_operator=">=", bound_value=low, approximate=approximate)
    if high is not None:
        return Value(ValueKind.BOUND, bound_operator="<=", bound_value=high, approximate=approximate)
    return None


def _multiply(*values: Value) -> Value | None:
    ranges = [_positive_range(item) for item in values]
    if any(low is None and high is None for low, high in ranges):
        return None
    low = Decimal(1)
    high: Decimal | None = Decimal(1)
    for item_low, item_high in ranges:
        if item_low is None:
            low = None  # type: ignore[assignment]
        elif low is not None:
            low *= item_low
        if item_high is None:
            high = None
        elif high is not None:
            high *= item_high
    return _range_value(low, high, any(item.approximate for item in values))


def _divide(numerator: Value, denominator: Value) -> Value | None:
    n_low, n_high = _positive_range(numerator)
    d_low, d_high = _positive_range(denominator)
    if d_low is not None and d_low <= 0:
        d_low = None
    low = None if n_low is None or d_high in (None, Decimal(0)) else n_low / d_high
    high = None if n_high is None or d_low in (None, Decimal(0)) else n_high / d_low
    return _range_value(low, high, numerator.approximate or denominator.approximate)


def _molar_mass_kg_mol(species: str) -> Decimal | None:
    try:
        return as_decimal(resolve_species_formula(species).molar_mass_kg_per_mol())
    except (KeyError, TypeError, ValueError):
        return None


def _printed_composition_map(raw: object) -> Mapping[str, object] | None:
    if not isinstance(raw, Mapping):
        return None
    basis = raw.get("amount_basis")
    if isinstance(basis, AmountBasis):
        basis = basis.value
    if str(basis or "") != AmountBasis.MASS_PERCENT.value:
        return raw
    components = raw.get("components")
    if isinstance(components, Mapping):
        pairs = [(str(key), value) for key, value in components.items()]
    elif isinstance(components, (list, tuple)):
        pairs = [
            (str(item[0]), item[1])
            for item in components
            if isinstance(item, (list, tuple)) and len(item) == 2
        ]
        if len(pairs) != len(components):
            return None
    else:
        return None
    if len({name for name, _value in pairs}) != len(pairs):
        return None
    if any(not _is_engine_oxide_component(name) for name, _value in pairs):
        return None
    try:
        amounts = [as_decimal(value) for _, value in pairs]
    except (ValueError, TypeError, ArithmeticError):
        return None
    if any(not n.is_finite() or n < 0 for n in amounts) or sum(amounts) <= 0:
        return None
    return dict(pairs)


def _oxide_wt_derivation(located: Located) -> bool:
    """True when this composition was converted from an oxide wt% print.

    A printed mineral mole fraction (Mg2SiO4) has no such inference and is
    already the charge. H2O, Cl, Ag2O, I2O, Re, and CO2 arrive only through
    this conversion.
    """

    relation = located.inference.relation if located.inference is not None else ""
    return (
        relation == "measured_oxide_wt_pct_and_trace_ppm_to_oxide_mole_fraction"
        or relation.endswith("wt_pct_to_mole_fraction")
    )


def _melts_oxide_split(
    components: Mapping[str, object],
) -> tuple[tuple[tuple[str, Decimal], ...], tuple[tuple[str, Decimal], ...]]:
    """Split a stored map into the MELTS oxide table and the named exclusions.

    ``retain_components`` is the whole historical table, so an oxide the
    MELTS flag marks false stays. A formula the table does not list is
    excluded with its amount. This does not rescale.
    """

    return partition_engine_components(
        components,
        engine_components=tuple(
            name for name, spec in _COMPOSITION_COMPONENTS.items() if spec[2]
        ),
        retain_components=_COMPOSITION_COMPONENTS_RETAINED_BY_DEFAULT,
    )


def charge_moles_by_species(
    experiment: Experiment, bench: Bench, observation: Observation | None = None
) -> SpeciesWaypoints:
    if observation is not None:
        if observation.experiment_id != experiment.experiment_id:
            raise ValueError("Observation belongs to a different experiment")
        conditions = observation.point_conditions or {}
        fields = {
            field: conditions[key]
            for field, key in (
                ("mass_kg", "mass_kg"),
                ("printed_composition", "printed_composition"),
            )
            if key in conditions
        }
        row_composition = conditions.get("composition")
        # An invalid run map's raw wt% echo is not a charge print. Printed
        # blanks and VALUE point compositions retain their existing behavior.
        if (
            isinstance(row_composition, Located)
            and row_composition.state.is_unknown
            and invalid_run_composition(row_composition.state)
        ):
            fields.pop("printed_composition", None)
        elif isinstance(row_composition, Located):
            if row_composition.state.is_value:
                if not isinstance(row_composition.state.value, Composition):
                    return SpeciesWaypoints({}, WaypointAbsence(
                        "charge_moles_by_species",
                        GapReason.UNSUPPORTED_PRINT_FORM,
                        (f"observation[{observation.observation_id}].point_conditions.composition",),
                    ))
            fields["initial_composition"] = row_composition
        if fields:
            scoped = replace(experiment, sample=replace(experiment.sample, **fields))
            result = charge_moles_by_species(scoped, bench)
            def scoped_waypoint(item: Waypoint) -> Waypoint:
                inputs = tuple(
                    path.replace("experiment.sample." + field,
                                 f"observation[{observation.observation_id}].point_conditions." +
                                 ("composition" if field == "initial_composition" else field))
                    if (field := path.removeprefix("experiment.sample.")) in fields else path
                    for path in item.inputs
                )
                return replace(item, route="observation_" + item.route, inputs=inputs)
            return SpeciesWaypoints({
                species: replace(value, selected=scoped_waypoint(value.selected) if value.selected else None,
                                 routes=tuple(scoped_waypoint(item) for item in value.routes))
                for species, value in result.items()
            }, result.absence, result.dropped)
    del bench
    routes: dict[str, list[Waypoint]] = {}
    # Evidence ladder per species, parallel to routes: an inferred source never
    # outranks a printed one, and a direct printed molar inventory outranks the
    # wt% and mole-fraction derivations (which need external molar masses).
    ranks: dict[str, list[tuple[bool, int]]] = {}

    def ranked(species: str, waypoint: Waypoint, inferred: bool, directness: int) -> None:
        routes.setdefault(species, []).append(waypoint)
        ranks.setdefault(species, []).append((not inferred, directness))

    dropped: list[str] = []
    mass = _value(experiment.sample.mass_kg)
    composition = experiment.sample.initial_composition
    printed = experiment.sample.printed_composition
    initial_composition_refused = (
        composition.state.reason
        if composition is not None
        and composition.state.is_unknown
        and composition.state.reason is not None
        and composition.state.reason.startswith(
            "mass-percent composition is not usable:"
        )
        else None
    )
    unsupported_printed_composition = False
    refused_printed_components: tuple[str, ...] = ()
    sibling_printed_mass_percent_refused = False
    if (
        composition is not None
        and composition.state.is_value
        and composition.inference is not None
        and composition.inference.relation == "wt_pct_to_mole_fraction"
        and printed is not None
        and printed.state.is_value
    ):
        is_mass_percent, refusal = _printed_mass_percent_map_refusal(
            printed.state.value, {}, reject_dropped_components=True
        )
        sibling_printed_mass_percent_refused = (
            is_mass_percent and refusal is not None
        )
    derived_initial_refusal = (
        _derived_mass_percent_refusal(
            composition,
            {},
            sibling_printed_mass_percent_refused=(
                sibling_printed_mass_percent_refused
            ),
        )
        if composition is not None and composition.state.is_value
        else None
    )
    if (
        composition is not None
        and composition.state.is_value
        and derived_initial_refusal is None
    ):
        comp = composition.state.value
        if comp.amount_basis is AmountBasis.MOL_INVENTORY:
            for species, moles in comp.components:
                ranked(
                    species,
                    Waypoint(
                        f"charge_moles_by_species.{species}",
                        Value.point_of(moles),
                        "printed_molar_inventory",
                        # An inferred inventory is a derivation, never a print.
                        WaypointAuthority.DERIVED if composition.inference else WaypointAuthority.PRINTED,
                        ("experiment.sample.initial_composition",),
                    ),
                    bool(composition.inference),
                    2,
                )
        elif mass is not None and comp.amount_basis is AmountBasis.MOLE_FRACTION:
            pairs = list(comp.components)
            excluded_names: set[str] = set()
            if _oxide_wt_derivation(composition):
                # Cl is passed only when the oxide table lists it (t-1609).
                # The stored map keeps the formula; this charge does not.
                _, _excluded = _melts_oxide_split(
                    {species: fraction for species, fraction in pairs}
                )
                excluded_names = {name for name, _amount in _excluded}
                dropped.extend(name for name, _amount in _excluded)
            masses = [
                (species, _molar_mass_kg_mol(species), fraction)
                for species, fraction in pairs
            ]
            if all(item[1] is not None for item in masses):
                # Mean molar mass uses every stored component, including a
                # formula this charge will not emit. Dropping it from the
                # sum would assign its mass to the oxides.
                mean_molar_mass = sum(
                    fraction * molar_mass  # type: ignore[operator]
                    for _, molar_mass, fraction in masses
                )
                total_moles = _divide(mass, Value.point_of(mean_molar_mass))
                if total_moles is not None:
                    for species, _, fraction in masses:
                        if species in excluded_names:
                            continue
                        value = _multiply(total_moles, Value.point_of(fraction))
                        if value is not None:
                            # Premise: x_i=n_i/n_tot and m=n_tot*Σ(x_i*M_i).
                            # Algebra: n_i=x_i*m/Σ(x_j*M_j). Units: kg/(kg/mol)=mol.
                            # Sanity: 100 mg Mg2SiO4 / 0.140693 kg/mol = 7.108e-4 mol.
                            ranked(
                                species,
                                Waypoint(
                                    f"charge_moles_by_species.{species}",
                                    value,
                                    "mass_times_mole_fraction",
                                    WaypointAuthority.DERIVED,
                                    ("experiment.sample.mass_kg", "experiment.sample.initial_composition"),
                                ),
                                bool(composition.inference),
                                0,
                            )
    if (
        mass is not None
        and printed is not None
        and printed.state.is_value
    ):
        source_map = printed.state.value
        is_mass_percent, refusal = _printed_mass_percent_map_refusal(
            source_map, {}, reject_dropped_components=True
        )
        raw = _printed_composition_map(source_map)
        unsupported_component_refusal = (
            refusal is not None
            and "partial analysis contains unsupported component(s)" in refusal
        )
        ambiguous_iron_refusal = (
            refusal is not None
            and "ambiguous total iron components" in refusal
        )
        if is_mass_percent and refusal is not None:
            unsupported_printed_composition = (
                unsupported_component_refusal or ambiguous_iron_refusal
            )
            diagnostic_map = _migration_printed_composition_map(source_map)
            if unsupported_component_refusal and diagnostic_map is not None:
                refused = _unrecognized_printed_chemical_components(
                    diagnostic_map,
                    {"printed_composition": source_map},
                    declared_component_map=diagnostic_map,
                )
                dropped.extend(refused)
                refused_printed_components = tuple(sorted(refused))
            raw = None
        if isinstance(raw, Mapping):
            numeric = {}
            for key, item in raw.items():
                if isinstance(item, Mapping):
                    continue
                try:
                    numeric[str(key)] = as_decimal(item)
                except (ValueError, TypeError, ArithmeticError):
                    # A printed composition may be a categorical Value payload
                    # (e.g. {kind: categorical, categorical: 'Fe-Mn or Fe-Sn'});
                    # non-numeric leaves carry no wt% and route nothing.
                    continue
            charge_scale: Decimal | None = None
            if is_mass_percent:
                # Shared d-336 item 1 kept S aligns charge and migration admission.
                kept_total = _mass_percent_kept_total(
                    numeric,
                    closure_context={"printed_composition": source_map},
                )
                if (
                    _MASS_PERCENT_RENORMALIZE_ABOVE
                    < kept_total
                    <= _MASS_PERCENT_MAXIMUM_KEPT_SUM
                ):
                    charge_scale = Decimal("100") / kept_total
            for species, wt_pct in numeric.items():
                molar_mass = _molar_mass_kg_mol(species)
                if molar_mass is None:
                    # The print names a species no route can charge; the
                    # reduced set must not be scored as the whole charge.
                    dropped.append(species)
                    continue
                charged_wt_pct = (
                    wt_pct if charge_scale is None else wt_pct * charge_scale
                )
                species_mass = _multiply(
                    mass, Value.point_of(charged_wt_pct / Decimal(100))
                )
                value = (
                    None
                    if species_mass is None
                    else _divide(species_mass, Value.point_of(molar_mass))
                )
                if value is not None:
                    # n_i=m*w_i/(100*M_i); renormalize with w_i'=100*w_i/S.
                    # At S=104, w_i' applies the factor 100/104=0.9615.
                    # Units: kg/(kg/mol)=mol.
                    # Sanity: 100 mg pure Mg2SiO4 gives 7.108e-4 mol.
                    ranked(
                        species,
                        Waypoint(
                            f"charge_moles_by_species.{species}",
                            value,
                            "mass_times_printed_wt_percent",
                            WaypointAuthority.DERIVED,
                            ("experiment.sample.mass_kg", "experiment.sample.printed_composition"),
                        ),
                        bool(printed.inference),
                        1,
                    )
    results = {
        species: _result(
            f"charge_moles_by_species.{species}",
            [route for _, route in sorted(
                zip(ranks[species], candidates), key=lambda pair: pair[0], reverse=True)],
            ("experiment.sample.mass_kg", "experiment.sample.initial_composition"),
        )
        for species, candidates in routes.items()
    }
    absence = None
    if not results:
        charge_inputs = {
            "experiment.sample.mass_kg": _located_present(experiment.sample.mass_kg),
            "experiment.sample.initial_composition": _located_present(
                experiment.sample.initial_composition
            ),
        }
        absence = _result(
            "charge_moles_by_species",
            [],
            tuple(charge_inputs),
            present=charge_inputs,
        ).absence
        if unsupported_printed_composition:
            missing = tuple(
                f"experiment.sample.printed_composition.{name}"
                for name in refused_printed_components
            ) or ("experiment.sample.printed_composition",)
            absence = WaypointAbsence(
                "charge_moles_by_species", GapReason.UNSUPPORTED_PRINT_FORM, missing
            )
        elif initial_composition_refused is not None:
            absence = WaypointAbsence(
                "charge_moles_by_species",
                GapReason.UNSUPPORTED_PRINT_FORM,
                ("experiment.sample.initial_composition",),
            )
    return SpeciesWaypoints(results, absence, tuple(sorted(set(dropped) - set(results))))


class _EnginePrintRefused(Exception):
    """Printed map is a composition the engine must not flatten."""

    def __init__(self, reason: object, components: tuple[str, ...] = ()) -> None:
        super().__init__(reason)
        self.components = components


_TOTAL_IRON_AS_FEO = "total_iron_as_FeO"
_FEOT_FLAG = "total iron reported as FeO; Fe3+/Fe2+ not printed"
_TRACE_NON_OXIDE_LIMIT_WT_PCT = Decimal("1.0")


def _amount_basis_token(raw: object) -> str | None:
    if not isinstance(raw, Mapping):
        return None
    basis = raw.get("amount_basis")
    if isinstance(basis, AmountBasis):
        basis = basis.value
    if basis is None or basis == "":
        return None
    return str(basis)


def _typed_component_pairs(raw: Mapping[str, object]) -> list[tuple[str, object]] | None:
    components = raw.get("components")
    if isinstance(components, Mapping):
        return [(str(key), value) for key, value in components.items()]
    if isinstance(components, (list, tuple)):
        pairs: list[tuple[str, object]] = []
        for item in components:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                return None
            pairs.append((str(item[0]), item[1]))
        return pairs
    return None


def _printed_component_pairs(raw: object) -> list[tuple[str, object]] | None:
    """Mass-percent components, or a bare numeric map. None if neither.

    A ``components`` list does not imply weight percent. mole_fraction and
    any other typed basis stay out of the wt% route.
    """

    if not isinstance(raw, Mapping):
        return None
    basis = _amount_basis_token(raw)
    if basis == AmountBasis.MASS_PERCENT.value:
        return _typed_component_pairs(raw)
    if basis is not None or "components" in raw:
        return None
    if any(key in raw for key in ("state", "kind", "amount_basis")):
        return None
    pairs: list[tuple[str, object]] = []
    for key, value in raw.items():
        if isinstance(value, Mapping):
            return None
        try:
            amount = as_decimal(value)
        except (ValueError, TypeError, ArithmeticError):
            return None
        if isinstance(amount, bool) or not amount.is_finite():
            return None
        pairs.append((str(key), value))
    return pairs or None


def _structured_wt_percent_parameters(
    located: Located[Composition],
) -> tuple[tuple[str, object], ...]:
    if located.inference is None:
        return ()
    return tuple(
        (str(name), value)
        for name, value in located.inference.parameters
        if str(name).startswith("original_")
        and str(name).endswith("_wt_pct")
    )


def _derived_mass_percent_refusal(
    located: Located[Composition],
    point: Mapping[str, object],
    *,
    sibling_printed_mass_percent_refused: bool = False,
) -> str | None:
    parameters = _structured_wt_percent_parameters(located)
    if (
        located.inference is None
        or located.inference.relation != "wt_pct_to_mole_fraction"
    ):
        return None
    if not parameters:
        return (
            "sibling printed mass-percent composition was refused"
            if sibling_printed_mass_percent_refused
            else None
        )
    declared: dict[str, object] = {}
    for name, parameter in parameters:
        component = name[len("original_") : -len("_wt_pct")]
        if isinstance(parameter, Located):
            value = parameter.state.value if parameter.state.is_value else None
        else:
            value = parameter
        declared[component] = value
    _is_mass_percent, refusal = _printed_mass_percent_map_refusal(
        declared, point, reject_dropped_components=True
    )
    return refusal


def _parse_component_amounts(
    pairs: list[tuple[str, object]],
) -> list[tuple[str, Decimal]] | None:
    if len({name for name, _value in pairs}) != len(pairs):
        return None
    parsed: list[tuple[str, Decimal]] = []
    for name, value in pairs:
        try:
            amount = as_decimal(value)
        except (ValueError, TypeError, ArithmeticError):
            return None
        if isinstance(amount, bool) or not amount.is_finite() or amount < 0:
            return None
        parsed.append((name, amount))
    return parsed


def _feot_derivation(amount: Decimal, locator: Locator | None) -> Derivation:
    """Typed total-iron convention. The printed map still says FeOT."""

    return Derivation(
        relation=_TOTAL_IRON_AS_FEO,
        inputs=("FeOT",),
        parameters=(("FeOT", Located(State.of(amount), locator=locator)),),
        output_unit="wt_pct",
    )


def _engine_mole_fraction(
    raw: Mapping[str, object],
) -> tuple[dict[str, Decimal], set[str]] | None:
    """Printed mole amounts. No wt% threshold and no molar-mass conversion.

    A non-oxide above zero is above trace in mole terms: the 1 wt% omission
    allowance is a mass limit and does not apply. Zero non-oxides are absent,
    not a melt component.
    """

    pairs = _typed_component_pairs(raw)
    if not pairs:
        return None
    parsed = _parse_component_amounts(pairs)
    if parsed is None:
        return None
    non_oxides = [
        (name, amount)
        for name, amount in parsed
        if not _is_engine_oxide_component(name)
    ]
    if any(amount > 0 for _name, amount in non_oxides):
        raise _EnginePrintRefused(
            "non-oxide mole fraction",
            tuple(name for name, amount in non_oxides if amount > 0),
        )
    oxides = {
        name: amount
        for name, amount in parsed
        if _is_engine_oxide_component(name)
    }
    if not oxides or sum(oxides.values(), Decimal("0")) <= 0:
        return None
    return oxides, {name for name, _amount in non_oxides}


def _engine_printed_oxides(
    raw: object,
) -> tuple[dict[str, Decimal], set[str], str | None, Decimal | None] | None:
    """Engine oxide wt% when the print uses FeOT or trace non-oxides.

    Returns None for an ordinary oxide print. FeOT beside FeO or Fe2O3 stays
    unsupported. Names requiring explicit engine listing use the shared
    dropped-mass limit; other trace non-oxides retain the existing 1 wt% cap.
    Printed names are not rewritten. The fourth item is the printed FeOT
    amount when that convention was applied.
    """

    pairs = _printed_component_pairs(raw)
    if pairs is None:
        return None
    names = [name for name, _value in pairs]
    if len(set(names)) != len(names):
        return None
    has_feot = "FeOT" in names
    non_oxides = [
        name
        for name in names
        if name != "FeOT" and not _is_engine_oxide_component(name)
    ]
    if not has_feot and not non_oxides:
        return None
    parsed: list[tuple[str, Decimal]] = []
    for name, value in pairs:
        try:
            amount = as_decimal(value)
        except (ValueError, TypeError, ArithmeticError):
            return None
        if not amount.is_finite() or amount < 0:
            return None
        parsed.append((name, amount))
    by_name = {name: amount for name, amount in parsed}
    oxides = {
        name: amount
        for name, amount in parsed
        if _is_engine_oxide_component(name)
    }
    feot = by_name.get("FeOT")
    others = [
        (name, amount)
        for name, amount in parsed
        if name != "FeOT" and not _is_engine_oxide_component(name)
    ]
    omitted_total = sum((amount for _name, amount in others), Decimal("0"))
    engine_listing_total = sum(
        (
            amount
            for name, amount in others
            if name in _COMPOSITION_COMPONENTS_REQUIRING_ENGINE_LISTING
        ),
        Decimal("0"),
    )
    if engine_listing_total > _MASS_PERCENT_MAXIMUM_DROPPED_UNKNOWN:
        raise _EnginePrintRefused(
            engine_listing_total,
            tuple(
                name
                for name, amount in others
                if name in _COMPOSITION_COMPONENTS_REQUIRING_ENGINE_LISTING
                and amount > 0
            ),
        )
    if omitted_total > _TRACE_NON_OXIDE_LIMIT_WT_PCT:
        raise _EnginePrintRefused(
            omitted_total,
            tuple(name for name, amount in others if amount > 0),
        )
    if feot is not None and ("FeO" in oxides or "Fe2O3" in oxides):
        raise _EnginePrintRefused(
            "ambiguous total iron",
            ("FeOT", "FeO" if "FeO" in oxides else "Fe2O3"),
        )
    raw_by_name = {name: value for name, value in pairs}
    exempt: set[str] = set()
    notes: list[str] = []
    if feot is not None:
        oxides["FeO"] = feot
        exempt.add("FeOT")
        notes.append(
            "calculated from printed FeOT; "
            f"relation={_TOTAL_IRON_AS_FEO}; "
            "inputs=FeOT; "
            f"{_FEOT_FLAG}"
        )
    if others:
        exempt.update(name for name, _amount in others)
        named = ", ".join(
            f"{name} {_printed_wt_token(raw_by_name[name], amount)} wt%"
            for name, amount in others
        )
        notes.append(
            f"omitted non-oxide {named}; "
            f"omitted total {_printed_wt_token(omitted_total, omitted_total)} wt% "
            f"<= {_TRACE_NON_OXIDE_LIMIT_WT_PCT} wt%"
        )
    if not oxides or sum(oxides.values(), Decimal("0")) <= 0:
        return None
    return oxides, exempt, "; ".join(notes) if notes else None, feot


def _printed_wt_token(raw: object, amount: Decimal) -> str:
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if isinstance(raw, int) and not isinstance(raw, bool):
        return str(raw)
    return decimal_token(amount)


def normalized_composition(
    experiment: Experiment, bench: Bench, observation: Observation | None = None
) -> WaypointResult:
    """Intensive composition for fixed-T/P/fO2 points; never an absolute charge."""
    del bench
    if observation is not None and observation.experiment_id != experiment.experiment_id:
        raise ValueError("Observation belongs to a different experiment")
    point = (observation.point_conditions or {}) if observation else {}
    point_printed = point.get("printed_composition")
    point_printed_map = (
        point_printed.state.value
        if isinstance(point_printed, Located) and point_printed.state.is_value
        else None
    )
    point_printed_pairs = _printed_component_pairs(point_printed_map)
    observation_identity = getattr(observation, "identity", None)
    # A component-result row is an observable, not a bulk composition claim.
    # Use the sample charge as green did; the closure guard then checks that
    # actual engine input rather than the single measured oxide.
    single_component_observation = (
        observation is not None
        and observation_identity is not None
        and observation_identity.quantity.is_value
        and observation_identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
        and observation_identity.species.formula is not None
        and point_printed_pairs is not None
        and len(point_printed_pairs) == 1
        and point_printed_pairs[0][0] == observation_identity.species.formula
        and (
            _located_present(experiment.sample.printed_composition)
            or _located_present(experiment.sample.initial_composition)
        )
    )
    routes = []
    evidence_ranks = []
    absent = []
    missing = []
    unsupported = False
    printed_mass_percent_refused = False
    printed_species: set[str] | None = None
    printed_path = None
    printed_basis_exempt: set[str] = set()
    for field, key in (("printed_composition", "printed_composition"),
                       ("initial_composition", "composition")):
        use_sample_composition = single_component_observation and key in point
        use_point_composition = key in point and not use_sample_composition
        located = (
            getattr(experiment.sample, field)
            if use_sample_composition or key not in point
            else point[key]
        )
        path = (
            f"experiment.sample.{field}"
            if not use_point_composition
            else f"observation[{observation.observation_id}].point_conditions.{key}"
        )
        if (
            field == "initial_composition"
            and key in point
            and located is not None
            and (
                not located.state.is_value
                or not isinstance(located.state.value, Composition)
            )
        ):
            return WaypointResult(
                "normalized_composition",
                None,
                (),
                WaypointAbsence(
                    "normalized_composition",
                    GapReason.UNSUPPORTED_PRINT_FORM,
                    (path,),
                ),
            )
        if located is None or not located.state.is_value:
            absent.append(path)
            continue
        raw = located.state.value
        if field == "printed_composition" and isinstance(raw, Mapping):
            _is_mass_percent, refusal = _printed_mass_percent_map_refusal(
                raw, point, reject_dropped_components=True
            )
            if refusal is not None:
                unsupported = True
                missing.append(path)
                printed_mass_percent_refused = True
                if refusal == "mass-percent composition has duplicate component keys":
                    return WaypointResult(
                        "normalized_composition",
                        None,
                        (),
                        WaypointAbsence(
                            "normalized_composition",
                            GapReason.UNSUPPORTED_PRINT_FORM,
                            (path,),
                        ),
                    )
                if (
                    "partial analysis contains unsupported component(s) above "
                    not in refusal
                ):
                    continue
        if field == "initial_composition" and isinstance(raw, Composition):
            refusal = _derived_mass_percent_refusal(located, point)
            if (
                refusal is None
                and printed_mass_percent_refused
                and located.inference is not None
                and located.inference.relation == "wt_pct_to_mole_fraction"
                and not _structured_wt_percent_parameters(located)
            ):
                refusal = "sibling printed mass-percent composition was refused"
            if refusal is not None:
                unsupported = True
                missing.append(path)
                continue
        if field == "initial_composition" and not isinstance(raw, Composition):
            unsupported = True
            missing.append(path)
            continue
        basis_exempt: set[str] = set()
        basis_notice: str | None = None
        basis_inference: Derivation | None = None
        refused_components: tuple[str, ...] = ()
        as_moles = False
        if field == "printed_composition":
            components = raw.get("components") if isinstance(raw, Mapping) else None
            if isinstance(components, Mapping):
                printed_species = {str(species) for species in components}
            elif isinstance(components, (list, tuple)):
                names = [str(item[0]) for item in components
                         if isinstance(item, (list, tuple)) and len(item) == 2]
                printed_species = set(names)
                if len(printed_species) != len(names):
                    return WaypointResult("normalized_composition", None, (), WaypointAbsence(
                        "normalized_composition", GapReason.UNSUPPORTED_PRINT_FORM, (path,)))
            if printed_species is not None:
                printed_path = path
            if printed_species is None:
                pairs = _printed_component_pairs(raw)
                if pairs is not None:
                    printed_species = {name for name, _value in pairs}
                    printed_path = path
            basis = _amount_basis_token(raw)
            if isinstance(raw, Mapping) and basis == AmountBasis.MOLE_FRACTION.value:
                # Mole amounts are already moles. The wt% threshold and the
                # molar-mass conversion both misread them.
                try:
                    mole = _engine_mole_fraction(raw)
                except _EnginePrintRefused as exc:
                    refused_components = exc.components
                    raw = None
                else:
                    if mole is None:
                        raw = None
                    else:
                        raw, basis_exempt = mole
                        as_moles = True
            elif isinstance(raw, Mapping) and (
                basis not in (None, AmountBasis.MASS_PERCENT.value)
                or (basis is None and "components" in raw)
            ):
                # Unknown basis, mol_inventory, or components with no basis.
                raw = None
            else:
                try:
                    engine_oxides = _engine_printed_oxides(raw)
                except _EnginePrintRefused as exc:
                    refused_components = exc.components
                    raw = None
                else:
                    if engine_oxides is not None:
                        raw, basis_exempt, basis_notice, feot_amount = engine_oxides
                        if feot_amount is not None:
                            basis_inference = _feot_derivation(feot_amount, located.locator)
                        if printed_species is None:
                            pairs = _printed_component_pairs(located.state.value)
                            printed_species = {name for name, _value in pairs} if pairs else set()
                            printed_path = path
                    else:
                        raw = _printed_composition_map(raw)
        try:
            if field == "printed_composition":
                if not isinstance(raw, Mapping):
                    raise ValueError("unsupported composition")
                amounts = {}
                if as_moles:
                    for species, amount in raw.items():
                        amounts[species] = as_decimal(amount)
                    # Premise: printed n_i are mole amounts, not wt%.
                    # Algebra: x_i=n_i/sum_j(n_j). No molar mass.
                    # Units: dimensionless/dimensionless=1.
                    # Sanity: SiO2=0.6 and MgO=0.4 stay 0.6 and 0.4.
                else:
                    for species, weight in raw.items():
                        molar_mass = _molar_mass_kg_mol(species)
                        if molar_mass is None:
                            raise ValueError("unknown molar mass")
                        amounts[species] = as_decimal(weight) / molar_mass
                    # Premise: printed w_i are wt%, M_i are species molar masses.
                    # Algebra: n_i=m*w_i/(100*M_i); x_i=(w_i/M_i)/sum_j(w_j/M_j).
                    # Units: w_i is dimensionless, M_i kg/mol, so each w_i/M_i
                    # is mol/kg and the normalized ratio is dimensionless.
                    # Unknown common mass m cancels; no run mass is inferred.
                    # Sanity: pure Mg2SiO4 (M=0.140693 kg/mol) gives x=1;
                    # 50/50 wt% K2O-SiO2 gives x_K2O=0.38945 from their
                    # molar masses (0.094196 and 0.060084 kg/mol).
            elif raw.amount_basis in (AmountBasis.MOL_INVENTORY, AmountBasis.MOLE_FRACTION):
                amounts = raw.as_map()
                # A printed mole fraction (Mg2SiO4, SiO2) is already the
                # charge. Only an oxide-wt derivation can now carry a formula
                # the converter accepts and the oxide table does not list
                # (H2O, Cl, Ag2O, I2O, Re). Those stay on the stored map and
                # are named here when this MELTS-centric charge cannot use them.
                if _oxide_wt_derivation(located):
                    _kept, _excluded = _melts_oxide_split(amounts)
                    if _excluded:
                        amounts = {name: amount for name, amount in _kept}
                        _unit = (
                            "mole_fraction"
                            if raw.amount_basis is AmountBasis.MOLE_FRACTION
                            else "mol"
                        )
                        _note = excluded_component_notice_reason(
                            _excluded, unit=_unit
                        )
                        basis_notice = (
                            f"{basis_notice}; {_note}" if basis_notice else _note
                        )
            else:
                raise ValueError("unsupported composition basis")
            if not amounts or any(not n.is_finite() or n < 0 for n in amounts.values()):
                raise ValueError("invalid composition")
            total = sum(amounts.values())
            if total <= 0:
                raise ValueError("empty charge")
            # n_i/sum(n_j) is dimensionless and invariant under n -> k*n, k>0.
            # A one-mole reference charge preserves ratios at specified T/P/fO2.
            notice = None
            if located.inference is not None:
                locator = located.locator
                locator_text = str(locator) if locator is not None else "source locator unavailable"
                origins = {
                    "wt_pct_to_mole_fraction":
                        "printed oxide wt% composition",
                    "calculated_from_printed_recipe_or_aimed_target":
                        "printed recipe/aimed target",
                    "measured_oxide_wt_pct_and_trace_ppm_to_oxide_mole_fraction":
                        "measured composition",
                    "identity_derived_binary_mole_fraction":
                        "identity-derived composition",
                }
                relation = located.inference.relation
                origin = origins.get(relation)
                if origin is None:
                    # Plante-style source note: X is printed and Y is its
                    # complement to 100 wt%, followed by the ordinary oxide
                    # wt%-to-mole-fraction conversion. Accept this grammar for
                    # any two distinct oxide species, not just K2O-SiO2.
                    printed, separator, complement = relation.partition("=100-")
                    output_species = printed.removesuffix("_wt_pct")
                    input_species = complement
                    is_binary_complement = (
                        separator == "=100-"
                        and printed.endswith("_wt_pct")
                        and complement.endswith("_wt_pct;wt_pct_to_mole_fraction")
                    )
                    input_species = input_species.removesuffix(
                        ";wt_pct_to_mole_fraction"
                    ).removesuffix("_wt_pct")
                    if printed_species is not None:
                        composition_species = printed_species
                    elif isinstance(raw, Composition):
                        composition_species = {
                            str(species) for species, _amount in raw.components
                        }
                    else:
                        composition_species = None
                    if (
                        is_binary_complement
                        and output_species != input_species
                        and _is_engine_oxide_component(output_species)
                        and _is_engine_oxide_component(input_species)
                        and composition_species == {output_species, input_species}
                    ):
                        origin = "printed binary oxide wt% composition"
                    else:
                        raise UnknownCompositionRelationError(
                            f"unknown normalized composition relation: {relation!r}"
                        )
                notice = (
                    f"calculated from {origin}; "
                    f"relation={relation}; "
                    f"inputs={' | '.join(located.inference.inputs)}; locator={locator_text}"
                )
            if basis_notice:
                notice = f"{notice}; {basis_notice}" if notice else basis_notice
            route_name = ("observation_" if use_point_composition else "") + "normalized_" + field
            # Rank source evidence before normalization makes every output DERIVED.
            # Evidence directness: a printed x_i outranks a printed molar inventory,
            # which outranks a wt%-to-moles derivation (external molar-mass table).
            directness = 2 if as_moles else 0
            if field == "initial_composition":
                directness = 2 if raw.amount_basis is AmountBasis.MOLE_FRACTION else 1
            if field != "printed_composition" or not printed_mass_percent_refused:
                routes.append(
                    Waypoint(
                        "normalized_composition",
                        {species: n / total for species, n in amounts.items()},
                        route_name,
                        WaypointAuthority.DERIVED,
                        (path,),
                        notice=notice,
                        inference=basis_inference,
                    )
                )
                point_temperature = point.get("temperature_K")
                relation = (
                    located.inference.relation
                    if located.inference is not None
                    else ""
                )
                same_temperature_print = (
                    use_point_composition
                    and not is_initial_charge_composition(located.state)
                    and not (
                        observation_identity is not None
                        and observation_identity.quantity.is_value
                        and observation_identity.quantity.value
                        in {
                            Quantity.RESIDUE_COMPONENT_COMPOSITION,
                            Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
                        }
                    )
                    and located.inference is not None
                    and (
                        relation == "wt_pct_to_mole_fraction"
                        or relation.endswith(";wt_pct_to_mole_fraction")
                    )
                    and isinstance(point_temperature, Located)
                    and point_temperature.locator is not None
                    and located.locator == point_temperature.locator
                )
                evidence_ranks.append(
                    (same_temperature_print, not bool(located.inference), directness)
                )
            if field == "printed_composition":
                printed_basis_exempt = set(basis_exempt)
        except UnknownCompositionRelationError:
            unsupported = True
            missing.append(f"{path} (unknown relation: {located.inference.relation})")
        except (ValueError, TypeError, ArithmeticError):
            unsupported = True
            if refused_components:
                missing.extend(f"{path}.{species}" for species in refused_components)
            else:
                missing.append(path)
    routes = [route for _, route in sorted(zip(evidence_ranks, routes),
                                          key=lambda pair: pair[0], reverse=True)]
    result = _result("normalized_composition", routes, tuple(absent))
    if result.selected is not None and printed_species is not None:
        represented = {str(species) for species in result.selected.value}
        if str(result.selected.route).endswith("normalized_printed_composition"):
            represented |= printed_basis_exempt
        dropped = tuple(sorted(printed_species - represented))
        if dropped:
            # The print names species the selected route dropped; emitting the
            # reduced sibling would silently vanish printed sample mass.
            return WaypointResult(result.name, None, result.routes, WaypointAbsence(
                result.name, GapReason.UNSUPPORTED_PRINT_FORM,
                tuple(f"{printed_path}.{species}" for species in dropped)))
    if not routes and unsupported:
        return replace(result, absence=WaypointAbsence(
            result.name, GapReason.UNSUPPORTED_PRINT_FORM, tuple(missing)))
    return result


def reference_state_is_known(observation: Observation | None) -> bool:
    """A value reference state. Unknown is not a convention the engines can match."""
    if observation is None:
        return False
    state = observation.identity.reference_state
    return state is not None and state.is_value


def reference_state_value(observation: Observation | None) -> StandardState | None:
    """The printed standard state, when it is a value. Matching is separate."""
    if not reference_state_is_known(observation):
        return None
    assert observation is not None
    assert observation.identity.reference_state is not None
    value = observation.identity.reference_state.value
    return value if isinstance(value, StandardState) else None


def is_melt_activity_observation(observation: Observation | None) -> bool:
    """True for an activity or activity-coefficient row. Other quantities do not apply."""
    if observation is None:
        return False
    from simulator.battery.identity import quantity_token

    return quantity_token(observation.identity) in MELT_ACTIVITY_OBSERVABLES


def identity_composition_waypoint(observation: Observation | None) -> Waypoint | None:
    """Row identity composition, when it is already a mole map.

    A shared experiment sample is not this row's melt. The identity axis is.
    Wt% maps stay on the printed-composition route; this route does not
    reinterpret them.
    """
    if observation is None:
        return None
    state = observation.identity.composition
    if state is None or not state.is_value:
        return None
    raw = state.value
    if not isinstance(raw, Composition):
        return None
    if raw.amount_basis not in (AmountBasis.MOLE_FRACTION, AmountBasis.MOL_INVENTORY):
        return None
    amounts = raw.as_map()
    if not amounts or any(not amount.is_finite() or amount < 0 for amount in amounts.values()):
        return None
    total = sum(amounts.values(), Decimal(0))
    if total <= 0:
        return None
    # n_i/sum(n_j) is dimensionless. A mole-fraction map is already normalized;
    # dividing again leaves it unchanged when the parts sum to 1.
    return Waypoint(
        "normalized_composition",
        {species: amount / total for species, amount in amounts.items()},
        "identity_composition",
        WaypointAuthority.DERIVED,
        (f"observation[{observation.observation_id}].identity.composition",),
    )


def _dimensions_present(dimensions: Mapping[str, Located[Value]] | None) -> bool:
    if not dimensions:
        return False
    return all(_value(dimensions.get(key)) is not None for key in ("length_m", "width_m", "height_m"))


def _rectangular_volume(dimensions: Mapping[str, Located[Value]] | None) -> Value | None:
    if not _dimensions_present(dimensions):
        return None
    keys = ("length_m", "width_m", "height_m")
    values = [_value(dimensions.get(key)) for key in keys]
    if any(item is None for item in values):
        return None
    # Premise: orthogonal rectangular internal dimensions. Algebra: V=L*W*H.
    # Units: m*m*m=m3. Sanity: 0.1*0.1*0.1 m = 1e-3 m3.
    return _multiply(*values)  # type: ignore[arg-type]


def relevant_volume(experiment: Experiment, bench: Bench) -> WaypointResult:
    routes: list[Waypoint] = []
    geometry = bench.geometry
    bench_method = (
        str(bench.method.state.value)
        if bench.method is not None and bench.method.state.is_value
        else None
    )
    knudsen = (
        experiment.method.is_value
        and experiment.method.value is MethodToken.KNUDSEN_EFFUSION
    ) or bench_method == MethodToken.KNUDSEN_EFFUSION.value
    if geometry is not None:
        if knudsen:
            value = _rectangular_volume(geometry.cell_internal_dimensions)
            if value is not None:
                routes.append(Waypoint("relevant_volume", value, "cell_internal_dimensions", WaypointAuthority.DERIVED, ("bench.geometry.cell_internal_dimensions",)))
        else:
            printed = _value(geometry.chamber_volume_m3)
            if printed is not None:
                routes.append(Waypoint("relevant_volume", printed, "printed_chamber_volume", WaypointAuthority.PRINTED, ("bench.geometry.chamber_volume_m3",)))
            value = _rectangular_volume(geometry.chamber_dimensions)
            if value is not None:
                routes.append(Waypoint("relevant_volume", value, "chamber_internal_dimensions", WaypointAuthority.DERIVED, ("bench.geometry.chamber_dimensions",)))
    if knudsen:
        volume_inputs = {
            "bench.geometry.cell_internal_dimensions": geometry is not None
            and _dimensions_present(geometry.cell_internal_dimensions),
        }
    else:
        volume_inputs = {
            "bench.geometry.chamber_volume_m3": geometry is not None
            and _value(geometry.chamber_volume_m3) is not None,
            "bench.geometry.chamber_dimensions": geometry is not None
            and _dimensions_present(geometry.chamber_dimensions),
        }
    return _result("relevant_volume", routes, tuple(volume_inputs), present=volume_inputs)


def _sossi_experiment_run_id_for_waypoint(experiment: Experiment) -> str | None:
    from simulator.battery.oxygen_identity import _sossi_experiment_run_id

    locator = experiment.locator
    try:
        return _sossi_experiment_run_id(
            {
                "locator": (
                    {
                        "note": locator.note,
                        "table": locator.table,
                        "page": locator.page,
                    }
                    if locator is not None
                    else None
                )
            }
        )
    except ValueError:
        return None


def pressure_boundary(
    experiment: Experiment, bench: Bench | None, observation: Observation | None = None
) -> WaypointResult:
    routes: list[Waypoint] = []
    point = _point_condition(experiment, observation, "total_pressure_Pa", "pressure_boundary")
    if point is not None:
        routes.append(point)
    chamber_background = _experiment_pressure_is_chamber_background(
        experiment, experiment.method
    )
    printed = (
        None
        if chamber_background
        else _value(experiment.pressure_environment.total_pressure_Pa)
    )
    if printed is not None:
        run_pressure = experiment.pressure_environment.total_pressure_Pa
        routes.append(Waypoint("pressure_boundary", printed, "printed_run_pressure",
            WaypointAuthority.DERIVED if run_pressure.inference else WaypointAuthority.PRINTED,
            ("experiment.pressure_environment.total_pressure_Pa",)))
    identity = getattr(observation, "identity", None)
    identity_pressure = getattr(identity, "total_pressure_Pa", None)
    identity_pressure_pa = (
        nominal_pressure_pa(identity_pressure)
        if identity_pressure is not None and identity_pressure.is_value
        else None
    )
    if (
        identity_pressure_pa is not None
        and identity_pressure_pa > 0
        and printed is None
        and point is None
    ):
        routes.append(
            Waypoint(
                "pressure_boundary",
                Value.point_of(identity_pressure_pa),
                "observation_identity_total_pressure_Pa",
                WaypointAuthority.DERIVED,
                (f"observation[{observation.observation_id}].identity.total_pressure_Pa",),
            )
        )
    sossi_method_implied = (
        printed is None
        and point is None
        and identity_pressure_pa is None
        and _sossi_experiment_run_id_for_waypoint(experiment) is not None
    )
    if sossi_method_implied:
        routes.append(
            Waypoint(
                "pressure_boundary",
                Value.point_of(STANDARD_ATMOSPHERE_PA),
                "DP-002_method_implied_Sossi_gas_mixing_furnace",
                WaypointAuthority.ASSUMED,
                ("experiment.method", "experiment.locator"),
                (WaypointFlag.ASSUMPTION,),
                notice=(
                    "Total pressure is unprinted; DP-002 method_implied uses "
                    "the Sossi one-atmosphere gas-mixing furnace premise."
                ),
            )
        )
    speed = None if bench is None else _value(bench.pumping_speed_m3_s)
    gas_load = (
        None
        if bench is None
        else next(
            (fact for fact in bench.other_facts if fact.name == "gas_load_Pa_m3_s"),
            None,
        )
    )
    if not sossi_method_implied and speed is not None and gas_load is not None:
        load_value = _value(gas_load.value)
        if load_value is not None:
            derived = _divide(load_value, speed)
            if derived is not None:
                # Premise: well-mixed vessel d(PV)/dt=Q-S*P at steady state.
                # Algebra: 0=Q-S*P, so P=Q/S. V cancels, and this route does
                # not apply a dwell check (tau=V/S), so relevant_volume is not
                # an input and is not a gap. Units: Pa*m3/s /(m3/s)=Pa.
                # Sanity: Q=1e-5 Pa*m3/s and S=1e-2 m3/s gives 1e-3 Pa.
                routes.append(Waypoint("pressure_boundary", derived, "steady_gas_load_over_pump_speed", WaypointAuthority.DERIVED, ("bench.other_facts.gas_load_Pa_m3_s", "bench.pumping_speed_m3_s")))
    pressure_inputs = {
        "experiment.pressure_environment.total_pressure_Pa": _value(
            experiment.pressure_environment.total_pressure_Pa
        ) is not None and not chamber_background,
        "observation.identity.total_pressure_Pa": (
            identity_pressure is not None and identity_pressure.is_value
        ),
        "bench.other_facts.gas_load_Pa_m3_s": gas_load is not None and _value(gas_load.value) is not None,
        "bench.pumping_speed_m3_s": speed is not None,
    }
    return _result("pressure_boundary", routes, tuple(pressure_inputs), present=pressure_inputs)


def _prediction_pressure_waypoint(
    result: WaypointResult, method: State[MethodToken] | None
) -> Waypoint | None:
    """Select pressure eligible as sample pressure for a prediction.

    Knudsen experiment chamber background (``printed_run_pressure``) stays
    available on the raw pressure_boundary waypoint for exterior/validity
    consumers. Prediction pressure instead uses the first non-chamber route,
    or is absent when no such route exists. Other methods retain their
    pressure_boundary selection unchanged.
    """

    selected = result.selected
    if (
        selected is not None
        and selected.route == "printed_run_pressure"
        and _knudsen_effusion_chamber_background_not_for_identity(method)
    ):
        for route in result.routes:
            if route.route != "printed_run_pressure":
                return route
        return None
    return selected


def _is_vacuum_pressure_method(experiment: Experiment | None) -> bool:
    """Classify non-Knudsen methods whose stated vacuum fixes pressure."""

    if experiment is None:
        return False
    method = experiment.method.value if experiment.method.is_value else None
    if method is MethodToken.VACUUM_CHAMBER_PYROLYSIS:
        return True
    if method not in {
        MethodToken.LANGMUIR_FREE_EVAPORATION,
        MethodToken.SOLAR_FURNACE_PYROLYSIS,
    }:
        return False
    return any(
        _names_vacuum_fO2(description)
        for description in _vacuum_method_descriptions(experiment)
    )


def _vacuum_method_descriptions(experiment: Experiment) -> tuple[str, ...]:
    descriptions = []
    note = experiment.pressure_environment.cell_internal_pressure_note
    if note is not None and note.state.is_value:
        descriptions.append(str(note.state.value).casefold())
    schedule = experiment.thermal_schedule
    if schedule is not None and schedule.method is not None and schedule.method.state.is_value:
        descriptions.append(str(schedule.method.state.value).casefold())
    container = experiment.sample.container
    if container is not None and container.state.is_value:
        descriptions.append(str(container.state.value).casefold())
    return tuple(descriptions)


def _is_vacuum_fO2_evidence(
    experiment: Experiment | None,
    observation: Observation | None,
    *,
    located_pressure_description: object | None = None,
) -> bool:
    atmosphere = (
        None
        if observation is None
        else (observation.point_conditions or {}).get("atmosphere")
    )
    if atmosphere is not None and atmosphere.state.is_value:
        value = atmosphere.state.value
        if isinstance(value, Value):
            value = value.categorical if value.kind is ValueKind.CATEGORICAL else None
        return _names_vacuum_fO2(value)
    descriptions = (
        () if experiment is None else _vacuum_method_descriptions(experiment)
    )
    pressure_descriptions = []
    if experiment is not None:
        pressure_descriptions.append(
            experiment.pressure_environment.total_pressure_Pa
        )
    if observation is not None:
        pressure_descriptions.append(
            (observation.point_conditions or {}).get("total_pressure_Pa")
        )
    located_pressure_text = []
    for located in pressure_descriptions:
        if located is not None and located.locator is not None:
            note = located.locator.note
            if note is not None:
                located_pressure_text.append(str(note))
    if located_pressure_description is not None:
        located_pressure_text.append(str(located_pressure_description))
    descriptions = (*descriptions, *located_pressure_text)
    if any(_disqualifies_vacuum_fO2(description) for description in descriptions):
        return False
    if experiment is not None and experiment.fO2_control is not None:
        channel = experiment.fO2_control.channel
        if channel.is_value and channel.value is FO2Channel.GAS_MIX:
            return False
    if experiment is not None and experiment.method.is_value:
        method = experiment.method.value
        if method is MethodToken.KNUDSEN_EFFUSION or _is_vacuum_pressure_method(
            experiment
        ):
            return True
        method_text = getattr(method, "value", method)
        if _names_vacuum_fO2(method_text):
            return True
    return any(_names_vacuum_fO2(description) for description in located_pressure_text)


def _names_vacuum_fO2(value: object) -> bool:
    if not isinstance(value, str):
        return False
    normalized, disqualified = _normalized_vacuum_fO2_text(value)
    if disqualified:
        return False
    return re.search(
        r"\b(?:vacuum|evacuated)\b",
        normalized,
    ) is not None


def _disqualifies_vacuum_fO2(value: object) -> bool:
    if not isinstance(value, str):
        return False
    return _normalized_vacuum_fO2_text(value)[1]


def _normalized_vacuum_fO2_text(value: str) -> tuple[str, bool]:
    normalized = " ".join(
        value.casefold()
        .replace("-", " ")
        .replace("_", " ")
        .replace("’", "'")
        .split()
    )
    disqualified = bool(
        re.search(
            r"\b(?:not|never|isn't|wasn't|weren't|is not|was not|were not)\b"
            r".{0,30}\b(?:under|in|inside|a\s+)?\s*vacuum\b",
            normalized,
        )
        or re.search(
            r"\b(?:not|never|isn't|wasn't|weren't|is not|was not|were not)\s+evacuated\b",
            normalized,
        )
        or re.search(
            r"\bwithout\s+(?:being\s+)?(?:under|in)\s+(?:a\s+)?vacuum\b",
            normalized,
        )
        or re.search(r"\bno\b.{0,20}\bvacuum\b", normalized)
        or re.search(r"\bnon\s+vacuum\b", normalized)
        or "vacuum free" in normalized
        or any(
            marker in normalized
            for marker in ("historical", "historically", "previously", "formerly")
        )
    )
    return normalized, disqualified


def effective_escape_area(experiment: Experiment, bench: Bench) -> WaypointResult:
    del experiment
    routes: list[Waypoint] = []
    geometry = bench.geometry
    if geometry is None:
        return _result(
            "effective_escape_area",
            routes,
            ("bench.geometry",),
            present={"bench.geometry": False},
        )
    area = _value(geometry.orifice_area_m2)
    diameter = _value(geometry.orifice_diameter_m)
    clausing = _value(geometry.clausing_factor)
    count = _value(geometry.orifice_count)
    if area is not None:
        routes.append(Waypoint("effective_escape_area", area, "printed_area", WaypointAuthority.PRINTED, ("bench.geometry.orifice_area_m2",), (WaypointFlag.GEOMETRIC_ONLY,)))
        if clausing is not None:
            # Premise: printed opening area A is geometric; C is transmission probability.
            # Algebra: A_eff=A*C. Units: m2*1=m2. Sanity: 1e-6*.51423=5.1423e-7 m2.
            derived = _multiply(area, clausing)
            if derived is not None:
                routes.append(Waypoint("effective_escape_area", derived, "printed_area_times_clausing", WaypointAuthority.DERIVED, ("bench.geometry.orifice_area_m2", "bench.geometry.clausing_factor")))
    if diameter is not None:
        # Premise: circular opening radius=d/2. Algebra: A=pi*(d/2)^2=pi*d^2/4.
        # Units: m2. Sanity: d=1 mm gives 7.854e-7 m2; short tube L/r=2 needs a separate Clausing factor (~0.51).
        geometric = _multiply(diameter, diameter, Value.point_of(_PI / Decimal(4)))
        if geometric is not None:
            inputs = ["bench.geometry.orifice_diameter_m"]
            route = "diameter_geometric_area_single_opening"
            if count is not None:
                total = _multiply(geometric, count)
                if total is not None:
                    geometric = total
                    inputs.append("bench.geometry.orifice_count")
                    route = "diameter_geometric_area_total"
            geometric_route = Waypoint(
                "effective_escape_area",
                geometric,
                route,
                WaypointAuthority.DERIVED,
                tuple(inputs),
                (WaypointFlag.GEOMETRIC_ONLY,),
            )
            if clausing is not None:
                effective = _multiply(geometric, clausing)
                if effective is not None:
                    routes.append(Waypoint("effective_escape_area", effective, "diameter_times_clausing", WaypointAuthority.DERIVED, tuple(inputs + ["bench.geometry.clausing_factor"])))
            routes.append(geometric_route)
    escape_inputs = {
        "bench.geometry.orifice_area_m2": area is not None,
        "bench.geometry.orifice_diameter_m": diameter is not None,
    }
    result = _result(
        "effective_escape_area", routes, tuple(escape_inputs), present=escape_inputs
    )
    effective = [route for route in routes if WaypointFlag.GEOMETRIC_ONLY not in route.flags]
    if effective:
        return WaypointResult(result.name, _result(result.name, effective, ()).selected, result.routes)
    return result


def thermal_path(
    experiment: Experiment, bench: Bench, observation: Observation | None = None
) -> WaypointResult:
    del bench
    routes: list[Waypoint] = []
    point = _point_condition(experiment, observation, "temperature_K", "thermal_path")
    sossi_observation = (
        observation is not None
        and observation.source_id == SOSSI_SOURCE_ID
        and observation.experiment_id == experiment.experiment_id
    )
    sossi_run = _sossi_experiment_run_id_for_waypoint(experiment) is not None
    if point is not None and not sossi_observation:
        routes.append(point)
    schedule: ThermalSchedule | None = experiment.thermal_schedule
    ramp_series: tuple[tuple[Decimal, Decimal], ...] | None = None
    hold_series: tuple[tuple[Decimal, Decimal], ...] | None = None
    if schedule is not None and schedule.points:
        pairs = []
        for point in schedule.points:
            time = _value(point.time_s)
            temperature = _value(point.temperature_K)
            if time is None or temperature is None or time.kind is not ValueKind.POINT or temperature.kind is not ValueKind.POINT:
                pairs = []
                break
            pairs.append((time.point, temperature.point))
        if pairs:
            routes.append(Waypoint("thermal_path", Value(ValueKind.SERIES, series=tuple(pairs)), "printed_time_temperature_points", WaypointAuthority.PRINTED, ("experiment.thermal_schedule.points",)))
        else:
            for point in schedule.points:
                for candidate in (_value(point.time_s), _value(point.temperature_K)):
                    if candidate is not None and candidate.kind in {
                        ValueKind.BOUND,
                        ValueKind.INTERVAL,
                    }:
                        routes.append(
                            Waypoint(
                                "thermal_path",
                                candidate,
                                "printed_time_temperature_nonpoint",
                                WaypointAuthority.PRINTED,
                                ("experiment.thermal_schedule.points",),
                            )
                        )
                        break
    if schedule is not None and schedule.ramps:
        time = Decimal(0)
        pairs = []
        nonpoint: Value | None = None
        for ramp in schedule.ramps:
            rate = _value(ramp.rate_K_s)
            start = _value(ramp.start_temperature_K)
            end = _value(ramp.end_temperature_K)
            candidates = (rate, start, end)
            if any(item is None for item in candidates):
                pairs = []
                break
            nonpoint = next(
                (
                    item
                    for item in candidates
                    if item is not None
                    and item.kind in {ValueKind.BOUND, ValueKind.INTERVAL}
                ),
                None,
            )
            if nonpoint is not None:
                pairs = []
                break
            assert rate is not None and start is not None and end is not None
            if rate.point is None or rate.point <= 0:
                pairs = []
                break
            # Premise: a printed linear ramp has constant |dT/dt|=r.
            # Algebra: dt=|T1-T0|/r. Units: K/(K/s)=s.
            # Sanity: 300→1500 K at 2 K/s takes 600 s.
            duration = abs(end.point - start.point) / rate.point
            pairs.extend(((time, start.point), (time + duration, end.point)))
            time += duration
        if pairs:
            ramp_series = tuple(pairs)
            routes.append(
                Waypoint(
                    "thermal_path",
                    Value(ValueKind.SERIES, series=ramp_series),
                    "printed_ramps",
                    WaypointAuthority.DERIVED,
                    ("experiment.thermal_schedule.ramps",),
                )
            )
        elif nonpoint is not None:
            routes.append(
                Waypoint(
                    "thermal_path",
                    nonpoint,
                    "printed_ramp_nonpoint",
                    WaypointAuthority.PRINTED,
                    ("experiment.thermal_schedule.ramps",),
                )
            )
    if schedule is not None and schedule.setpoints_and_holds:
        time = Decimal(0)
        pairs = []
        for setpoint in schedule.setpoints_and_holds:
            temperature = _value(setpoint.temperature_K)
            hold = _value(setpoint.hold_duration_s)
            if temperature is None or temperature.kind is not ValueKind.POINT or hold is None or hold.kind is not ValueKind.POINT:
                pairs = []
                break
            pairs.extend(((time, temperature.point), (time + hold.point, temperature.point)))
            time += hold.point
        if pairs:
            # Premise: each printed setpoint is held isothermally for its duration.
            # Algebra: t_end=t_start+dt, T(t)=T_set. Units: s+s=s and K.
            # Sanity: 1500 K held 600 s yields points (0,1500),(600,1500).
            hold_series = tuple(pairs)
            routes.append(Waypoint("thermal_path", Value(ValueKind.SERIES, series=hold_series), "setpoints_and_holds", WaypointAuthority.DERIVED, ("experiment.thermal_schedule.setpoints_and_holds",)))
        else:
            for setpoint in schedule.setpoints_and_holds:
                for candidate in (
                    _value(setpoint.temperature_K),
                    _value(setpoint.hold_duration_s),
                ):
                    if candidate is not None and candidate.kind in {
                        ValueKind.BOUND,
                        ValueKind.INTERVAL,
                    }:
                        routes.append(
                            Waypoint(
                                "thermal_path",
                                candidate,
                                "temperature_range_and_duration",
                                WaypointAuthority.DERIVED,
                                ("experiment.thermal_schedule.setpoints_and_holds",),
                            )
                        )
                        break
    if schedule is not None and schedule.ramps and schedule.setpoints_and_holds and not any(route.route == "printed_time_temperature_points" for route in routes):
        if ramp_series is None or hold_series is None:
            return WaypointResult(
                "thermal_path", None, tuple(routes),
                WaypointAbsence("thermal_path", GapReason.UNSUPPORTED_PRINT_FORM,
                                ("experiment.thermal_schedule.ramps", "experiment.thermal_schedule.setpoints_and_holds")),
            )
        if len(schedule.ramps) != 1 or len(schedule.setpoints_and_holds) != 1 or ramp_series[-1][1] != hold_series[0][1]:
            return WaypointResult(
                "thermal_path", None, tuple(routes),
                WaypointAbsence("thermal_path", GapReason.UNSUPPORTED_PRINT_FORM,
                                ("experiment.thermal_schedule.segment_order",)),
            )
    if ramp_series is not None and hold_series is not None:
        offset = ramp_series[-1][0]
        shifted_holds = tuple(
            (offset + time, temperature) for time, temperature in hold_series
        )
        if ramp_series[-1][1] == shifted_holds[0][1]:
            shifted_holds = shifted_holds[1:]
        # Premise: one ramp ends at the sole hold temperature; multiple arrays do not establish order.
        # Algebra: t_hold,absolute=t_ramp,end+t_hold,relative. Units: s+s=s.
        # Sanity: 300→1500 K at 2 K/s plus a 600 s hold ends at 1200 s.
        # The composed schedule ranks behind observation-scoped points and any
        # printed route, ahead of the single-block derivations it subsumes.
        insert_at = next(
            (
                index
                for index, route in enumerate(routes)
                if not route.route.startswith("observation_")
                and route.authority is not WaypointAuthority.PRINTED
            ),
            len(routes),
        )
        routes.insert(
            insert_at,
            Waypoint(
                "thermal_path",
                Value(ValueKind.SERIES, series=ramp_series + shifted_holds),
                "printed_ramps_and_holds",
                WaypointAuthority.DERIVED,
                (
                    "experiment.thermal_schedule.ramps",
                    "experiment.thermal_schedule.setpoints_and_holds",
                ),
            ),
        )
    if sossi_run:
        usable_series = [
            route
            for route in routes
            if route.value.kind is ValueKind.SERIES
            and len(route.value.series) >= 2
        ]
        if not usable_series and schedule is not None:
            duration_located = schedule.total_duration_s
            duration = _value(duration_located)
            temperature_located = None
            temperature_path = None
            if schedule.setpoints_and_holds:
                candidate = schedule.setpoints_and_holds[0].temperature_K
                if candidate.state.is_value and candidate.locator is not None:
                    temperature_located = candidate
                    temperature_path = (
                        "experiment.thermal_schedule.setpoints_and_holds[0].temperature_K"
                    )
            if (
                temperature_located is None
                and observation is not None
                and observation.experiment_id == experiment.experiment_id
            ):
                candidate = (observation.point_conditions or {}).get("temperature_K")
                if isinstance(candidate, Located) and candidate.state.is_value and candidate.locator is not None:
                    temperature_located = candidate
                    temperature_path = (
                        f"observation[{observation.observation_id}]"
                        ".point_conditions.temperature_K"
                    )
            temperature = _value(temperature_located)
            if (
                duration_located is not None
                and duration_located.locator is not None
                and duration is not None
                and duration.kind is ValueKind.POINT
                and duration.point is not None
                and duration.point > 0
                and temperature is not None
                and temperature.kind is ValueKind.POINT
                and temperature.point is not None
                and temperature_path is not None
            ):
                usable_series.append(
                    Waypoint(
                        "thermal_path",
                        Value(
                            ValueKind.SERIES,
                            series=(
                                (Decimal(0), temperature.point),
                                (duration.point, temperature.point),
                            ),
                        ),
                        "sossi_located_temperature_and_duration",
                        WaypointAuthority.DERIVED,
                        (temperature_path, "experiment.thermal_schedule.total_duration_s"),
                    )
                )
        if usable_series:
            routes = usable_series
        elif point is not None:
            routes.append(point)
    temperature = experiment.conditions.get("temperature_K")
    raw_temperature = temperature.state.value if temperature is not None and temperature.state.is_value else None
    if raw_temperature is not None and not routes:
        temp_value = raw_temperature if isinstance(raw_temperature, Value) else Value.point_of(raw_temperature)
        if temp_value.kind is ValueKind.POINT:
            routes.append(Waypoint("thermal_path", Value(ValueKind.SERIES, series=((Decimal(0), temp_value.point),)), "temperature_points_only", WaypointAuthority.PRINTED, ("experiment.conditions.temperature_K",)))
    # Used as gap text only when no route was accepted. On that path a located
    # schedule fragment or non-point conditions temperature was not usable, so
    # name both OR members instead of a weaker presence check.
    return _result(
        "thermal_path",
        routes,
        ("experiment.thermal_schedule", "experiment.conditions.temperature_K"),
    )


def _c_co_pressure_Pa(
    experiment: Experiment, bench: Bench, observation: Observation | None
) -> tuple[Value, tuple[str, ...]] | None:
    """Printed P_CO in Pa, or total P when the paper states CO is the gas.

    Prefer a single-species CO sweep (or a mixture with exactly one printed CO
    component partial pressure). Use total pressure only when the sweep
    explicitly states CO is the sole gas; never invent a mole fraction or pick
    among CO/Ar alternatives.
    """
    sweep = experiment.pressure_environment.sweep_gas
    if sweep.state.is_value and sweep.state.value.alternatives is None:
        gas = sweep.state.value
        if gas.species == "CO" and gas.partial_pressure_Pa.is_value:
            return (
                Value.point_of(gas.partial_pressure_Pa.value),
                ("experiment.pressure_environment.sweep_gas",),
            )
        if gas.components is not None:
            printed_co = [
                component
                for component in gas.components
                if component.species == "CO" and component.partial_pressure_Pa.is_value
            ]
            if len(printed_co) == 1:
                return (
                    Value.point_of(printed_co[0].partial_pressure_Pa.value),
                    ("experiment.pressure_environment.sweep_gas",),
                )
    if sweep.state.is_value and sweep.state.value.alternatives is None:
        gas = sweep.state.value
        if gas.species == "CO":
            boundary = _prediction_pressure_waypoint(
                pressure_boundary(experiment, bench, observation), experiment.method
            )
            if boundary is not None and boundary.value.kind is ValueKind.POINT:
                return boundary.value, boundary.inputs
    return None


# Names owned here. fo2_ladder and the scorer import these sets; they do not
# restate the literals.
ROUTE_OXYGEN_PARTIAL_PRESSURE = "oxygen_partial_pressure_to_log_fO2"
ROUTE_OXYGEN_SWEEP_PARTIAL_PRESSURE = "oxygen_sweep_partial_pressure"
ROUTE_OXYGEN_SWEEP_COMPONENT_PARTIAL_PRESSURE = (
    "oxygen_sweep_component_partial_pressure"
)
ROUTE_EXPERIMENT_FO2_PA = "experiment_fO2_Pa_to_log_fO2"
ROUTE_EXPERIMENT_OXYGEN_PARTIAL_PRESSURE_PA = (
    "experiment_oxygen_partial_pressure_Pa_to_log_fO2"
)
TYPED_RUN_OXYGEN_ROUTES = frozenset({
    ROUTE_OXYGEN_PARTIAL_PRESSURE,
    ROUTE_OXYGEN_SWEEP_PARTIAL_PRESSURE,
    ROUTE_OXYGEN_SWEEP_COMPONENT_PARTIAL_PRESSURE,
})
EXPERIMENT_RUN_OXYGEN_ROUTES = frozenset({
    ROUTE_EXPERIMENT_FO2_PA,
    ROUTE_EXPERIMENT_OXYGEN_PARTIAL_PRESSURE_PA,
})


def _positive_stored_pa(value: Value | None) -> Decimal | None:
    """A finite positive point pressure, or None."""

    if value is None or value.kind is not ValueKind.POINT or value.point is None:
        return None
    point = value.point
    if not isinstance(point, Decimal) or not point.is_finite() or point <= 0:
        return None
    return point


def _decimal_state_pa(raw: object) -> Decimal | None:
    if isinstance(raw, Decimal) and raw.is_finite() and raw > 0:
        return raw
    if isinstance(raw, Value):
        return _positive_stored_pa(raw)
    return None


def _vacuum_pressure_candidate(
    experiment: Experiment,
    bench: Bench | None,
    observation: Observation | None,
) -> tuple[Waypoint, Located, bool] | None:
    boundary = _prediction_pressure_waypoint(
        pressure_boundary(experiment, bench, observation), experiment.method
    )
    if boundary is None or boundary.route not in {
        "printed_run_pressure",
        "observation_total_pressure_Pa",
    }:
        return None
    located_pressure = experiment.pressure_environment.total_pressure_Pa
    if boundary.route == "observation_total_pressure_Pa" and observation is not None:
        located_pressure = (observation.point_conditions or {}).get("total_pressure_Pa")
    from simulator.battery.source_oxygen import pressure_has_only_unit_conversion

    if located_pressure is None or not pressure_has_only_unit_conversion(located_pressure):
        return None
    note = (
        str(located_pressure.locator.note or "").casefold()
        if located_pressure.locator is not None
        else ""
    )
    note = " ".join(note.replace("-", " ").replace("_", " ").split())
    sample_pressure = bool(
        re.search(
            r"\b(?:total\s+)?pressure\b.{0,50}\b(?:at|near|around|in|within)\s+(?:the\s+)?(?:sample(?:\s+region)?|melt|crucible)\b",
            note,
        )
        or re.search(
            r"\b(?:sample(?:\s+region)?|melt|crucible)\s+(?:total\s+)?pressure\b",
            note,
        )
        or re.search(
            r"\b(?:gauge|chamber)\s+to\s+(?:the\s+)?sample\s+pressure\s+transfer\b",
            note,
        )
        or (
            "sample" in note
            and any(
                marker in note
                for marker in (
                    "conductance correction",
                    "pressure ratio",
                    "pressure transfer",
                )
            )
        )
    )
    return boundary, located_pressure, sample_pressure


def vacuum_pressure_limit_context(
    experiment: Experiment,
    bench: Bench | None,
    observation: Observation | None,
) -> str | None:
    candidate = _vacuum_pressure_candidate(experiment, bench, observation)
    if candidate is None:
        return None
    boundary, located_pressure, sample_pressure = candidate
    if sample_pressure or boundary.value.kind is not ValueKind.BOUND:
        return None
    return (
        "recorded total_pressure_Pa upper bound retained as context "
        f"(value={boundary.value!r}, locator={located_pressure.locator!r}); "
        "NOT IMAGE-CHECKED; locator does not establish sample pressure or "
        "a sample-transfer basis, "
        "so this bound is not used as sample oxygen"
    )


def vacuum_bound_pressure_pa(
    experiment: Experiment,
    bench: Bench | None,
    observation: Observation | None,
) -> Decimal | None:
    """Sample-applicable printed vacuum upper bound in pascals.

    Pressure applies only when its locator places it at the sample or records
    a sample-transfer basis. Apparatus ultimate vacuum is not this bound.
    """

    candidate = _vacuum_pressure_candidate(experiment, bench, observation)
    if candidate is None:
        return None
    boundary, located_pressure, sample_pressure = candidate
    pressure_note = (
        None
        if located_pressure.locator is None
        else located_pressure.locator.note
    )
    if not sample_pressure or not _is_vacuum_fO2_evidence(
        experiment,
        observation,
        located_pressure_description=pressure_note,
    ):
        return None
    pressure = boundary.value
    upper_pa: Decimal | None = None
    if pressure.kind is ValueKind.POINT:
        upper_pa = nominal_pressure_pa(pressure)
    elif pressure.kind is ValueKind.BOUND and pressure.bound_operator in {"<", "<=", "≤"}:
        upper_pa = pressure.bound_value
    if upper_pa is None or upper_pa < 0 or upper_pa > Decimal("1"):
        return None
    return upper_pa


def observation_gas_oxygen_partial(
    experiment: Experiment,
    bench: Bench | None,
    observation: Observation | None,
) -> tuple[Value, Waypoint] | None:
    """Ideal-mixture pO2 = x_O2 * P, with the pressure waypoint that supplied P.

    Units: dimensionless mole fraction times pascals is pascals.
    At x_O2 = 0.2 and P = 1e5 Pa, log10(fO2/bar) = log10(0.2).
    """

    if observation is None:
        return None
    gas = (observation.point_conditions or {}).get("gas_composition")
    if gas is None or not gas.state.is_value:
        return None
    comp = gas.state.value
    if not isinstance(comp, Composition) or comp.amount_basis is not AmountBasis.MOLE_FRACTION:
        return None
    fraction = dict(comp.components).get("O2")
    if fraction is None:
        return None
    pressure = _prediction_pressure_waypoint(
        pressure_boundary(experiment, bench, observation), experiment.method
    )
    if pressure is None:
        return None
    partial = _multiply(pressure.value, Value.point_of(fraction))
    if partial is None:
        return None
    return partial, pressure


def observation_gas_oxygen_pa(
    experiment: Experiment,
    bench: Bench | None,
    observation: Observation | None,
) -> Decimal | None:
    """Point pascals of :func:`observation_gas_oxygen_partial`, or None."""

    partial = observation_gas_oxygen_partial(experiment, bench, observation)
    if partial is None:
        return None
    return nominal_pressure_pa(partial[0])


def route_source_pressure_pa(
    experiment: Experiment,
    bench: Bench | None,
    observation: Observation | None,
    route: str,
) -> Decimal | None:
    """Located pascals for a score route that started as a pressure.

    Log-defined buffer and gas-couple evaluations are not located pressures
    and return None. Callers must not invert those routes' logs to recover
    a pressure this function did not find.
    """

    if route == "observation_fO2_Pa_to_log_fO2":
        if observation is None:
            return None
        from simulator.battery.source_oxygen import (
            oxygen_pressure_point,
            pressure_has_only_unit_conversion,
        )

        point = oxygen_pressure_point(observation)
        if point is None or not pressure_has_only_unit_conversion(point):
            return None
        located = (observation.point_conditions or {}).get("fO2_Pa")
        if located is None or not located.state.is_value:
            return None
        raw = located.state.value
        try:
            value = raw if isinstance(raw, Value) else Value.point_of(raw)
        except (TypeError, ValueError, ArithmeticError):
            return None
        return _positive_stored_pa(value)
    if route == ROUTE_OXYGEN_PARTIAL_PRESSURE:
        control = experiment.fO2_control
        if control is None:
            return None
        return _positive_stored_pa(_value(control.oxygen_partial_pressure_Pa))
    if route == ROUTE_OXYGEN_SWEEP_PARTIAL_PRESSURE:
        sweep = experiment.pressure_environment.sweep_gas
        if (
            not sweep.state.is_value
            or sweep.state.value.alternatives is not None
            or sweep.state.value.species != "O2"
            or not sweep.state.value.partial_pressure_Pa.is_value
        ):
            return None
        return _decimal_state_pa(sweep.state.value.partial_pressure_Pa.value)
    if route == ROUTE_OXYGEN_SWEEP_COMPONENT_PARTIAL_PRESSURE:
        sweep = experiment.pressure_environment.sweep_gas
        if (
            not sweep.state.is_value
            or sweep.state.value.alternatives is not None
            or sweep.state.value.components is None
        ):
            return None
        printed_o2 = [
            component
            for component in sweep.state.value.components
            if component.species == "O2" and component.partial_pressure_Pa.is_value
        ]
        if len(printed_o2) != 1:
            return None
        return _decimal_state_pa(printed_o2[0].partial_pressure_Pa.value)
    if route == ROUTE_EXPERIMENT_FO2_PA:
        return _positive_stored_pa(_printed_run_oxygen_pa(experiment, "fO2_Pa"))
    if route == ROUTE_EXPERIMENT_OXYGEN_PARTIAL_PRESSURE_PA:
        return _positive_stored_pa(
            _printed_run_oxygen_pa(experiment, "oxygen_partial_pressure_Pa")
        )
    if route == VACUUM_PRESSURE_UPPER_BOUND_ROUTE:
        return vacuum_bound_pressure_pa(experiment, bench, observation)
    if route == "observation_gas_composition":
        return observation_gas_oxygen_pa(experiment, bench, observation)
    return None


def _printed_run_oxygen_pa(experiment: Experiment, name: str) -> Value | None:
    """Located experiment oxygen in Pa, when the print is not an inference.

    A pure unit conversion stays. A note that the condition was derived does not.
    """

    located = experiment.conditions.get(name)
    if located is None or not located.state.is_value:
        return None
    from simulator.battery.source_oxygen import pressure_has_only_unit_conversion

    if not pressure_has_only_unit_conversion(located):
        return None
    note = located.locator.note if located.locator is not None else None
    if isinstance(note, str) and "derived condition" in note.casefold():
        return None
    raw = located.state.value
    try:
        return raw if isinstance(raw, Value) else Value.point_of(raw)
    except (TypeError, ValueError, ArithmeticError):
        return None




def oxygen_condition(
    experiment: Experiment, bench: Bench, observation: Observation | None = None
) -> WaypointResult:
    """log10(fO2), never an uncontrolled default. A landed printed log is
    kept as the author stated it, never converted between pressure frames:
    an atm-referenced print stays the author's number (~0.0057 dex from the
    bar frame), and the frame offset is recorded in the locator note only
    when a companion atm pressure lands. Derived routes are
    log10(pO2 Pa / 1 bar)."""
    routes: list[Waypoint] = []
    printed = _point_condition(experiment, observation, "fO2_log", "oxygen_condition")
    if printed is not None:
        routes.append(printed)
    point_pressure = _point_condition(experiment, observation, "fO2_Pa", "oxygen_condition")
    if point_pressure is not None:
        value = _log_pressure(point_pressure.value)
        if value is not None:
            routes.append(Waypoint("oxygen_condition", value, "observation_fO2_Pa_to_log_fO2",
                WaypointAuthority.DERIVED, point_pressure.inputs))
    control = experiment.fO2_control
    container_buffer_token: str | None = None
    unsupported_container: str | None = None
    container = experiment.sample.container
    if container is not None and container.state.is_value:
        container_text = (
            str(container.state.value)
            .casefold()
            .replace("_", " ")
            .replace("–", "-")
            .replace("—", "-")
        )
        container_tokens = set(re.findall(r"[a-z0-9]+", container_text))
        if "graphite" in container_text:
            container_buffer_token = "CCO"
        elif any(
            token in container_text
            for token in (
                "fe-metal",
                "fe metal",
                "iron metal",
                "iron-wustite",
                "iron wustite",
                "iron-wüstite",
                "iron wüstite",
                "iw buffer",
            )
        ):
            container_buffer_token = "IW"
        elif any(
            token in container_text
            for token in ("nickel", "ni metal", "ni/nio", "nno buffer")
        ):
            container_buffer_token = "NNO"
        elif any(
            token in container_text
            for token in (
                "quartz-fayalite-magnetite",
                "qfm buffer",
                "fmq buffer",
            )
        ):
            container_buffer_token = "QFM"
        elif any(
            token in container_text
            for token in (
                "wustite-magnetite",
                "wüstite-magnetite",
                "wm buffer",
            )
        ):
            container_buffer_token = "WM"
        elif any(
            token in container_text
            for token in (
                "rhenium",
                "ruthenium",
                "molybdenum",
                "tungsten",
                "re/ru",
                "mo/w",
                "moo2",
            )
        ) or container_tokens.intersection({"re", "ru", "mo", "w"}):
            unsupported_container = str(container.state.value)
    if control is not None and not (
        control.channel.is_value and control.channel.value is FO2Channel.BUFFER
    ):
        pressure = _value(control.oxygen_partial_pressure_Pa)
        if pressure is not None:
            value = _log_pressure(pressure)
            if value is not None:
                routes.append(Waypoint("oxygen_condition", value, ROUTE_OXYGEN_PARTIAL_PRESSURE,
                    WaypointAuthority.DERIVED, ("experiment.fO2_control.oxygen_partial_pressure_Pa",)))
    sweep = experiment.pressure_environment.sweep_gas
    if (sweep.state.is_value and sweep.state.value.alternatives is None
            and sweep.state.value.species == "O2" and sweep.state.value.partial_pressure_Pa.is_value):
        value = _log_pressure(Value.point_of(sweep.state.value.partial_pressure_Pa.value))
        if value is not None:
            routes.append(Waypoint("oxygen_condition", value, ROUTE_OXYGEN_SWEEP_PARTIAL_PRESSURE,
                WaypointAuthority.DERIVED, ("experiment.pressure_environment.sweep_gas",)))
    if (sweep.state.is_value and sweep.state.value.alternatives is None
            and sweep.state.value.components is not None):
        # A mixture's printed O2 component partial pressure is the same evidence as a
        # single-species O2 record. Typed-absence component pressures stay refusals —
        # never inferred from mole fraction. alternatives are ambiguous by construction
        # (the paper printed "A or B"), so they are never selected from.
        printed_o2 = [c for c in sweep.state.value.components
                      if c.species == "O2" and c.partial_pressure_Pa.is_value]
        if len(printed_o2) == 1:
            value = _log_pressure(Value.point_of(printed_o2[0].partial_pressure_Pa.value))
            if value is not None:
                routes.append(Waypoint("oxygen_condition", value, ROUTE_OXYGEN_SWEEP_COMPONENT_PARTIAL_PRESSURE,
                    WaypointAuthority.DERIVED, ("experiment.pressure_environment.sweep_gas",)))
    for name, route_name in (
        ("fO2_Pa", ROUTE_EXPERIMENT_FO2_PA),
        (
            "oxygen_partial_pressure_Pa",
            ROUTE_EXPERIMENT_OXYGEN_PARTIAL_PRESSURE_PA,
        ),
    ):
        printed_pa = _printed_run_oxygen_pa(experiment, name)
        if printed_pa is None:
            continue
        value = _log_pressure(printed_pa)
        if value is None:
            continue
        routes.append(Waypoint(
            "oxygen_condition",
            value,
            route_name,
            WaypointAuthority.DERIVED,
            (f"experiment.conditions.{name}",),
        ))
    gas = (observation.point_conditions or {}).get("gas_composition") if observation else None
    if gas is not None and gas.state.is_value:
        from simulator.battery.records import Composition

        comp = gas.state.value
        if isinstance(comp, Composition) and comp.amount_basis is AmountBasis.MOLE_FRACTION:
            fractions = dict(comp.components)
            value = None
            pressure = None
            method_implied_pressure = False
            gas_oxygen = observation_gas_oxygen_partial(
                experiment, bench, observation
            )
            if gas_oxygen is not None:
                partial, pressure = gas_oxygen
                value = _log_pressure(partial)
            elif "O2" in fractions:
                pressure = _prediction_pressure_waypoint(
                    pressure_boundary(experiment, bench, observation),
                    experiment.method,
                )
                from simulator.battery.oxygen_identity import _dp002_applicability

                atmosphere_condition = (observation.point_conditions or {}).get(
                    "atmosphere"
                )
                if pressure is None and _dp002_applicability(
                    experiment.ambient_pressure_evidence,
                    atmosphere_condition=atmosphere_condition,
                ) is not None:
                    from simulator.battery.default_policy import resolve

                    dp002 = resolve("DP-002")
                    pressure = Waypoint(
                        "pressure_boundary",
                        Value.point_of(dp002.value),
                        "DP-002_method_implied_pressure",
                        WaypointAuthority.DERIVED,
                        ("default_policy.DP-002",),
                        notice=(
                            "DP-002 method-implied ambient total pressure="
                            f"{dp002.value} Pa for the printed gas mixture"
                        ),
                    )
                    method_implied_pressure = True
                if pressure is not None:
                    partial = _multiply(
                        pressure.value, Value.point_of(fractions["O2"])
                    )
                    value = _log_pressure(partial) if partial is not None else None
            if value is not None:
                route = (
                    "observation_gas_composition_method_implied_pressure"
                    if method_implied_pressure
                    else "observation_gas_composition"
                )
                routes.append(Waypoint("oxygen_condition", value, route,
                    WaypointAuthority.DERIVED,
                    (f"observation[{observation.observation_id}].point_conditions.gas_composition", *pressure.inputs)))
            elif any(set(fractions) <= set(pair) | {"Ar", "He", "N2"} and set(pair) <= set(fractions)
                     for pair in (("H2", "H2O"), ("CO", "CO2"))):
                from simulator.chemistry.offgas_fo2 import imposed_fo2, OffgasFO2Unavailable

                thermal = thermal_path(experiment, bench, observation).selected
                if thermal is not None and thermal.value.kind is ValueKind.POINT:
                    try:
                        # Premise: one equilibrated H2/H2O or CO/CO2 gas couple;
                        # NASA CEA/JANAF K(T), as documented in offgas_fo2.
                        # Algebra: log fO2=2*(log(p_oxidized/p_reduced)-log K).
                        # Units: pressure ratio and K dimensionless (1 bar reference).
                        # Sanity: ratio=K gives log fO2=0 at any admitted T.
                        computed = imposed_fo2({key: float(value) for key, value in fractions.items()}, float(thermal.value.point))
                        if computed.log10_fO2 is not None:
                            routes.append(Waypoint("oxygen_condition", Value.point_of(computed.log10_fO2),
                                "observation_gas_couple_equilibrium", WaypointAuthority.DERIVED,
                                (f"observation[{observation.observation_id}].point_conditions.gas_composition", *thermal.inputs)))
                    except OffgasFO2Unavailable:
                        pass
    # Buffer relations (graphite C–CO and Frost condensed buffers) are heavier
    # derivations than any printed pO2 above, so they rank last.
    explicit_buffer_token = (
        str(control.buffer.state.value)
        if control is not None
        and control.buffer is not None
        and control.buffer.state.is_value
        else None
    )
    buffer_token = explicit_buffer_token or container_buffer_token
    if buffer_token is not None:
        from simulator.chemistry.graphite_c_co import is_c_co_buffer_token
        from simulator.oxygen_buffers import (
            frost_condensed_buffer_log10_fO2_bar,
            _stated_co_pressure_result,
        )
        from benchmarks.buffer_reproduction import PUBLISHED_BUFFERS

        inferred_container = explicit_buffer_token is None
        thermal = thermal_path(experiment, bench, observation).selected
        if is_c_co_buffer_token(buffer_token):
            p_co = _c_co_pressure_Pa(experiment, bench, observation)
            total_pressure = (
                None
                if p_co is not None
                else _prediction_pressure_waypoint(
                    pressure_boundary(experiment, bench, observation), experiment.method
                )
            )
            if thermal is not None and (p_co is not None or total_pressure is not None):
                temperature = thermal.value
                if temperature.kind is ValueKind.SERIES and len({t for _, t in temperature.series}) == 1:
                    temperature = Value.point_of(temperature.series[0][1])
                pressure_value, pressure_inputs = (
                    p_co if p_co is not None
                    else (total_pressure.value, total_pressure.inputs)
                )
                if temperature.kind is ValueKind.POINT and pressure_value.kind is ValueKind.POINT:
                    T = temperature.point
                    # Premise: paper states graphite / C–CO buffering and prints
                    # T and P_CO, or the container closes a C–CO–CO2 gas at P.
                    # The oxygen-buffer owner evaluates either relation.
                    nominal_pa = nominal_pressure_pa(pressure_value)
                    if nominal_pa is not None:
                        P_bar = nominal_pa / BAR_PA_DECIMAL
                        if p_co is not None:
                            c_co_state = _stated_co_pressure_result(
                                float(T), float(P_bar)
                            )
                            log10_fO2_bar = c_co_state.log10_fO2_bar
                            buffer_notice = (
                                "implied_pCO2_bar="
                                f"{c_co_state.p_co2_bar:.12g}; JANAF C-095"
                            )
                        else:
                            from simulator.oxygen_buffers import cco_buffered_fO2

                            c_co_state = cco_buffered_fO2(
                                float(T), float(P_bar), reference_buffer=None
                            )
                            log10_fO2_bar = c_co_state.log10_fO2_bar
                            buffer_notice = (
                                "closed graphite C–CO–CO2 buffer at P_total; "
                                f"{c_co_state.validity}"
                            )
                        routes.append(Waypoint(
                            "oxygen_condition",
                            Value.point_of(log10_fO2_bar),
                            (
                                "container_graphite_c_co_buffer"
                                if inferred_container
                                else "graphite_c_co_buffer"
                            ),
                            WaypointAuthority.DERIVED,
                            (
                                ("experiment.sample.container",)
                                if inferred_container
                                else ("experiment.fO2_control.buffer",)
                            ) + (*thermal.inputs, *pressure_inputs),
                            notice=buffer_notice,
                        ))
        else:
            buffer = PUBLISHED_BUFFERS.get(buffer_token.upper())
            pressure = _prediction_pressure_waypoint(
                pressure_boundary(experiment, bench, observation), experiment.method
            )
            if buffer is not None and thermal is not None and pressure is not None:
                temperature = thermal.value
                if temperature.kind is ValueKind.SERIES and len({t for _, t in temperature.series}) == 1:
                    temperature = Value.point_of(temperature.series[0][1])
                if (
                    temperature.kind is ValueKind.POINT
                    and pressure.value.kind is ValueKind.POINT
                    and temperature.point is not None
                    and temperature.point.is_finite()
                    and temperature.point > 0
                ):
                    T = temperature.point
                    nominal_pa = nominal_pressure_pa(pressure.value)
                    if nominal_pa is not None:
                        P = nominal_pa / BAR_PA_DECIMAL
                        T_min = as_decimal(buffer.T_min_K)
                        T_max = as_decimal(buffer.T_max_K)
                        in_temperature_band = T_min <= T <= T_max
                        # Premise: Frost (1991) Table 1's condensed buffer line is
                        # evaluated by its published equation. An evaluation
                        # outside the table's T domain remains a point with an
                        # explicit extrapolation authority.
                        value = frost_condensed_buffer_log10_fO2_bar(
                            as_decimal(buffer.A_K),
                            as_decimal(buffer.B),
                            as_decimal(buffer.pressure_coefficient_K_per_bar),
                            T,
                            P,
                        )
                        routes.append(Waypoint("oxygen_condition", Value.point_of(value),
                            "container_buffer_relation" if inferred_container else "buffer_relation",
                            (
                                WaypointAuthority.DERIVED
                                if in_temperature_band
                                else WaypointAuthority.EXTRAPOLATED
                            ),
                            (("experiment.sample.container",) if inferred_container else ("experiment.fO2_control.buffer",))
                            + (*thermal.inputs, *pressure.inputs),
                            notice=(
                                f"Frost (1991) {buffer.name} calibration T range "
                                f"[{T_min}, {T_max}] K"
                            ),
                        ))
    # Held until after the unsupported-buffer and container checks. An earlier
    # return would hide an apparatus that cannot state an oxygen condition.
    vacuum_waypoint: Waypoint | None = None
    # Dalton's law gives pO2 <= P_total. A printed vacuum/total-pressure upper
    # bound is therefore a usable engine point only at its bound, with an
    # extrapolation notice. The bound is method_class calculated, never printed:
    # pO2 [bar] <= P_total [Pa] / 100000 Pa/bar, so log10(fO2/bar) <= log10(...).
    # Sanity: P_total=1e-4 Pa=1e-9 bar gives log10(fO2/bar) <= -9.
    # Only the run pressure waypoint is inspected. Apparatus ultimate vacuum is
    # deliberately absent from pressure_boundary and cannot create this route.
    upper_pa = vacuum_bound_pressure_pa(experiment, bench, observation)
    if upper_pa is not None:
        boundary = _prediction_pressure_waypoint(
            pressure_boundary(experiment, bench, observation), experiment.method
        )
        assert boundary is not None
        pressure = boundary.value
        locator = experiment.pressure_environment.total_pressure_Pa.locator
        locator_text = repr(locator) if locator is not None else boundary.inputs[0]
        if boundary.route == "observation_total_pressure_Pa" and observation is not None:
            located = (observation.point_conditions or {}).get("total_pressure_Pa")
            locator_text = (
                repr(located.locator)
                if located is not None and located.locator is not None
                else boundary.inputs[0]
            )
        value = _log_pressure(
            Value(ValueKind.POINT, point=upper_pa, approximate=pressure.approximate)
        )
        if value is not None:
            qualification = "approximate " if pressure.approximate else ""
            vacuum_waypoint = Waypoint(
                "oxygen_condition",
                value,
                VACUUM_PRESSURE_UPPER_BOUND_ROUTE,
                WaypointAuthority.EXTRAPOLATED,
                (*boundary.inputs, "Dalton: pO2 <= P_total"),
                notice=(
                    f"{qualification}upper bound from printed vacuum {upper_pa} Pa, "
                    f"{locator_text}; bound, not a measurement"
                ),
            )
    if routes:
        # A fired non-vacuum route remains first. Keep a qualified vacuum bound
        # visible as a lower-priority alternative without replacing that route.
        if vacuum_waypoint is not None:
            routes.append(vacuum_waypoint)
        return _result(
            "oxygen_condition",
            routes,
            ("fO2_log", "experiment.fO2_control", "temperature_K", "total_pressure_Pa"),
        )
    # No route fired, so observation fO2_log already failed _point_condition.
    # experiment.conditions.fO2_log is not an oxygen input. A located pO2 that
    # _log_pressure accepts would already have fired oxygen_partial_pressure_to_log_fO2,
    # so control is present here only when the buffer name is a published buffer.
    buffer_known = False
    if buffer_token is not None:
        from simulator.chemistry.graphite_c_co import is_c_co_buffer_token
        from benchmarks.buffer_reproduction import PUBLISHED_BUFFERS

        buffer_known = (
            is_c_co_buffer_token(buffer_token)
            or buffer_token.upper() in PUBLISHED_BUFFERS
        )
    unsupported_buffer = (
        explicit_buffer_token
        if explicit_buffer_token is not None and not buffer_known
        else None
    )
    if unsupported_buffer is not None:
        return WaypointResult(
            "oxygen_condition",
            None,
            tuple(routes),
            WaypointAbsence(
                "oxygen_condition",
                GapReason.UNSUPPORTED_PRINT_FORM,
                (
                    "experiment.fO2_control.buffer "
                    f"(unsupported token: {unsupported_buffer!r})",
                    "fO2_log",
                ),
            ),
        )
    if unsupported_container is not None and explicit_buffer_token is None:
        return WaypointResult(
            "oxygen_condition",
            None,
            tuple(routes),
            WaypointAbsence(
                "oxygen_condition",
                GapReason.UNSUPPORTED_PRINT_FORM,
                (
                    "experiment.sample.container "
                    f"(unsupported buffer material: {unsupported_container!r})",
                    "fO2_log",
                ),
            ),
        )
    if vacuum_waypoint is not None:
        return _result(
            "oxygen_condition",
            [vacuum_waypoint],
            ("fO2_log", "experiment.fO2_control", "temperature_K", "total_pressure_Pa"),
        )
    control_present = buffer_known
    oxygen_inputs = {
        "fO2_log": False,
        "experiment.fO2_control": control_present,
        "temperature_K": thermal_path(experiment, bench, observation).selected is not None,
        "total_pressure_Pa": _prediction_pressure_waypoint(
            pressure_boundary(experiment, bench, observation), experiment.method
        ) is not None,
    }
    return _result(
        "oxygen_condition",
        routes,
        ("fO2_log", "experiment.fO2_control", "temperature_K", "total_pressure_Pa"),
        present=oxygen_inputs,
    )


def _log_pressure(pressure: Value) -> Value | None:
    # Premise: ideal O2 gas, fO2/bar = pO2_Pa / 100000 Pa/bar.
    # Algebra: log10(fO2/bar)=log10(pO2_Pa/100000); argument dimensionless.
    # Sanity: pO2=1 Pa gives -5. Monotonic transform preserves bounds.
    def convert(value: Decimal) -> Decimal:
        return (value / BAR_PA_DECIMAL).log10()
    if pressure.kind is ValueKind.POINT and pressure.point > 0:
        return replace(pressure, point=convert(pressure.point))
    if pressure.kind is ValueKind.INTERVAL and pressure.interval_low > 0:
        return replace(pressure, interval_low=convert(pressure.interval_low), interval_high=convert(pressure.interval_high))
    if pressure.kind is ValueKind.BOUND and pressure.bound_value > 0:
        return replace(pressure, bound_value=convert(pressure.bound_value))
    return None


def g1(
    experiment: Experiment,
    bench: Bench,
    p_sat: Value | Mapping[str, Value],
) -> SpeciesWaypoints:
    charges = charge_moles_by_species(experiment, bench)
    volume = relevant_volume(experiment, bench).selected
    thermal = thermal_path(experiment, bench).selected
    results: dict[str, WaypointResult] = {}
    if volume is not None and thermal is not None and thermal.value.kind is ValueKind.SERIES:
        temperature = Value.point_of(thermal.value.series[-1][1])
        for species, charge_result in charges.items():
            if charge_result.selected is None:
                continue
            species_p_sat = (
                p_sat.get(species) if isinstance(p_sat, Mapping) else p_sat
            )
            if species_p_sat is None or (
                not isinstance(p_sat, Mapping) and len(charges) != 1
            ):
                results[species] = WaypointResult(
                    f"G1.{species}",
                    None,
                    (),
                    WaypointAbsence(
                        f"G1.{species}",
                        GapReason.MISSING_EVIDENCE,
                        (f"p_sat.{species}",),
                    ),
                )
                continue
            numerator = _multiply(
                charge_result.selected.value, Value.point_of(_R), temperature
            )
            denominator = _multiply(species_p_sat, volume.value)
            value = None if numerator is None or denominator is None else _divide(numerator, denominator)
            if value is not None:
                # Premise: ideal-gas saturation capacity n_sat=P_sat*V/(R*T).
                # Algebra: G1=n/n_sat=n*R*T/(P_sat*V). Units cancel to 1.
                # Sanity: 1e-4 mol, 1500 K, 100 Pa, 1e-3 m3 gives G1=12.47.
                waypoint = Waypoint(
                    f"G1.{species}",
                    value,
                    "ideal_gas_saturation_capacity",
                    WaypointAuthority.DERIVED,
                    (
                        charge_result.selected.name,
                        f"p_sat.{species}",
                        "relevant_volume",
                        "thermal_path",
                    ),
                )
                results[species] = WaypointResult(
                    f"G1.{species}", waypoint, (waypoint,)
                )
    absence = None
    if not results:
        g1_inputs = {
            "charge_moles_by_species": any(item.selected is not None for item in charges.values()),
            "p_sat": p_sat is not None and not (isinstance(p_sat, Mapping) and len(p_sat) == 0),
            "relevant_volume": volume is not None,
            "thermal_path": thermal is not None,
        }
        absence = _result("G1", [], tuple(g1_inputs), present=g1_inputs).absence
    return SpeciesWaypoints(results, absence)


def g2(experiment: Experiment, bench: Bench) -> WaypointResult:
    escape = effective_escape_area(experiment, bench).selected
    surface = _value(experiment.sample.surface_area_m2)
    alpha = _condition_value(experiment, "evaporation_alpha")
    alpha_flags: tuple[WaypointFlag, ...] = ()
    alpha_input = "experiment.conditions.evaporation_alpha"
    if alpha is None:
        alpha = Value.point_of(1)
        alpha_flags = (WaypointFlag.ASSUMPTION,)
        alpha_input = "alpha_assumed_unity"
    routes: list[Waypoint] = []
    if escape is not None and surface is not None:
        denominator = _multiply(surface, alpha)
        value = None if denominator is None else _divide(escape.value, denominator)
        if value is not None:
            # Premise: molecular escape competes with alpha-scaled surface supply.
            # Algebra: G2=S_eff/(A_evap*alpha). Units: m2/(m2*1)=1.
            # Sanity: 1e-6/(1e-4*0.1)=0.1. Missing alpha uses a visibly
            # flagged unity ceiling so G2 remains comparable without certifying it.
            routes.append(
                Waypoint(
                    "G2",
                    value,
                    "escape_over_evaporating_area_and_alpha",
                    WaypointAuthority.DERIVED,
                    (
                        "effective_escape_area",
                        "experiment.sample.surface_area_m2",
                        alpha_input,
                    ),
                    tuple(dict.fromkeys(escape.flags + alpha_flags)),
                )
            )
    g2_inputs = {
        "effective_escape_area": escape is not None,
        "experiment.sample.surface_area_m2": surface is not None,
        "experiment.conditions.evaporation_alpha": _condition_value(
            experiment, "evaporation_alpha"
        ) is not None,
    }
    return _result("G2", routes, tuple(g2_inputs), present=g2_inputs)


def g3(experiment: Experiment, bench: Bench) -> WaypointResult:
    volume = relevant_volume(experiment, bench).selected
    escape = effective_escape_area(experiment, bench).selected
    routes: list[Waypoint] = []
    if volume is not None and escape is not None:
        value = _divide(volume.value, escape.value)
        if value is not None:
            # Premise: vessel pressure response geometry scales with volume per escape area.
            # Algebra: G3=V/S_eff. Units: m3/m2=m. Sanity: 1e-3/1e-6=1000 m.
            routes.append(Waypoint("G3", value, "volume_over_escape_area", WaypointAuthority.DERIVED, ("relevant_volume", "effective_escape_area"), escape.flags))
    g3_inputs = {
        "relevant_volume": volume is not None,
        "effective_escape_area": escape is not None,
    }
    return _result("G3", routes, tuple(g3_inputs), present=g3_inputs)


def _gap(result: WaypointResult) -> ReadinessGap | None:
    if result.selected is not None:
        return None
    assert result.absence is not None
    return ReadinessGap(result.name, result.absence.reason, result.absence.missing)


def _pressure_meets_floor(value: Value) -> bool:
    low, _ = _positive_range(value)
    return low is not None and low >= RPS_PRESSURE_FLOOR_PA


def _thermal_gap(result: WaypointResult) -> ReadinessGap | None:
    missing = _gap(result)
    if missing is not None:
        return missing
    assert result.selected is not None
    if result.selected.value.kind is not ValueKind.SERIES:
        return ReadinessGap(
            "thermal_path",
            GapReason.UNSUPPORTED_PRINT_FORM,
            result.selected.inputs,
        )
    return None


def _effective_escape_gap(result: WaypointResult) -> ReadinessGap | None:
    missing = _gap(result)
    if missing is not None:
        return missing
    assert result.selected is not None
    if WaypointFlag.GEOMETRIC_ONLY in result.selected.flags:
        # A geometric route is selected only when a printed area or a diameter
        # is already present. The missing input is the Clausing factor: that
        # is what turns the geometric area into an effective one. Naming
        # orifice_area_m2 here reports a field the selected route already used.
        return ReadinessGap(
            "effective_escape_area",
            GapReason.MISSING_EVIDENCE,
            ("bench.geometry.clausing_factor",),
        )
    return None


def _orifice_knudsen(experiment, bench, thermal, pressure):
    inputs = {}
    missing = []
    diameter = _value(bench.geometry.orifice_diameter_m) if bench.geometry else None
    if diameter is None:
        missing.append("bench.geometry.orifice_diameter_m")
    else:
        inputs["d_orifice"] = bench.geometry.orifice_diameter_m
    if thermal.selected is None or thermal.selected.value.kind is not ValueKind.SERIES:
        missing.append("thermal_path")
    else:
        temperatures = [temperature for _, temperature in thermal.selected.value.series]
        value = _range_value(min(temperatures), max(temperatures))
        schedule = experiment.thermal_schedule
        evidence = []
        if schedule:
            evidence = [p.temperature_K for p in (schedule.points or ())] + [p.temperature_K for p in (schedule.setpoints_and_holds or ())]
            evidence += [p.start_temperature_K for p in (schedule.ramps or ())] + [p.end_temperature_K for p in (schedule.ramps or ())]
        if not evidence:
            evidence = [experiment.conditions.get("temperature_K")]
        inputs["T"] = Located(State.of(value))
    if pressure.selected is None:
        missing.append("pressure_boundary")
    else:
        inputs["P"] = Located(State.of(pressure.selected.value), locator=experiment.pressure_environment.total_pressure_Pa.locator)
    gas = experiment.pressure_environment.sweep_gas
    species = gas.state.value.species if gas.state.is_value else None
    sigma = COLLISION_DIAMETERS_M.get(species)
    if sigma is None:
        missing.append("pressure_environment.sweep_gas.species.collision_diameter")
    if missing:
        return None, inputs, species, ReadinessGap("knudsen_number_orifice", GapReason.MISSING_EVIDENCE, tuple(missing))
    # Premise: hard-sphere mean free path in gas of collision diameter sigma.
    # Algebra: Kn=lambda/d=k_B*T/(sqrt(2)*pi*sigma^2*P*d).
    # Units: J/K*K/(m2*Pa*m)=1. At 1500 K, sigma=3e-10 m:
    # lambda=0.0518/P m; d=0.5 mm needs P<=10.4 Pa for Kn>=10.
    cross_section = Decimal(2).sqrt() * _PI * as_decimal(sigma) ** 2
    numerator = _multiply(inputs["T"].state.value, Value.point_of("1.380649e-23"))
    denominator = _multiply(inputs["P"].state.value, diameter, Value.point_of(cross_section))
    kn = _divide(numerator, denominator) if numerator is not None and denominator is not None else None
    gap = None if kn is not None else ReadinessGap("knudsen_number_orifice", GapReason.UNSUPPORTED_PRINT_FORM,
                                                   ("d_orifice", "T", "P"))
    located_inputs = {key: (value,) for key, value in inputs.items()}
    located_inputs["T"] = tuple(item for item in evidence if item is not None)
    if pressure.selected.route != "printed_run_pressure":
        located_inputs["P"] = tuple(
            item for item in [bench.pumping_speed_m3_s] + [fact.value for fact in bench.other_facts if fact.name == "gas_load_Pa_m3_s"]
            if item is not None
        )
    notice_inputs = {
        key: KnudsenInput(value.state.value, tuple(dict.fromkeys(
            item.locator for item in located_inputs[key] if item.locator is not None
        ))) for key, value in inputs.items()
    }
    return kn, notice_inputs, species, gap


PURE_SUBSTANCE_ENGINE_POINT_REASON = (
    "pure-substance reference table; scored by the pure-phase consumer, not engine_point"
)


def _compilation_role_flags(relation: str) -> dict[str, bool | None]:
    """Parse compilation_role tokens a derivation.relation already carries.

    Generators stamp ``engine_reference_input=true, scoring_eligible=false``
    into the relation string. Detection is data-driven on those tokens — never
    on a source-id substring.
    """

    flags: dict[str, bool | None] = {
        "engine_reference_input": None,
        "scoring_eligible": None,
    }
    if not relation:
        return flags
    normalized = relation.replace(" ", "").lower()
    for key in flags:
        true_token = f"{key}=true"
        false_token = f"{key}=false"
        if true_token in normalized:
            flags[key] = True
        elif false_token in normalized:
            flags[key] = False
    return flags


def is_pure_substance_engine_reference(observation: Observation) -> bool:
    """True when the row declares itself a pure-substance engine reference.

    All required, and none of them is a source id:
    - ``identity.composition`` is ``not_applicable`` (no melt composition axis)
    - ``derivation.pure_substance_reference`` is true (declared by the
      generator; absent on peer Gibbs tables that share the role stamps)
    - derivation.relation stamps ``engine_reference_input=true``
    - derivation.relation stamps ``scoring_eligible=false`` (not a melt /
      engine_point scoring reference; pure-phase scoring is a separate consumer)
    """

    identity = observation.identity
    composition = getattr(identity, "composition", None)
    if composition is None or not composition.is_not_applicable:
        return False
    derivation = observation.derivation
    if derivation is None or derivation.pure_substance_reference is not True:
        return False
    if not derivation.relation:
        return False
    flags = _compilation_role_flags(derivation.relation)
    if flags.get("engine_reference_input") is not True:
        return False
    # scoring_eligible=false: not a melt/engine_point scoring reference.
    # (Pure-phase scoring of MAGEMin/ThermoEngine is a separate consumer.)
    if flags.get("scoring_eligible") is not False:
        return False
    return True


def pure_substance_engine_point_gap() -> ReadinessGap:
    return ReadinessGap(
        "normalized_composition",
        GapReason.PURE_SUBSTANCE_REFERENCE,
        (PURE_SUBSTANCE_ENGINE_POINT_REASON,),
    )


def _consumer_constraints(
    experiment: Experiment, bench: Bench, observation: Observation | None = None
) -> tuple[ConsumerReadiness, ...]:
    thermal = thermal_path(experiment, bench)
    pressure = pressure_boundary(experiment, bench)
    escape = effective_escape_area(experiment, bench)

    def build(
        consumer: str,
        gaps: list[ReadinessGap],
        status: ReadinessStatus | None = None,
        engine: str | None = None,
    ) -> ConsumerReadiness:
        return ConsumerReadiness(
            consumer,
            status or (ReadinessStatus.GAP if gaps else ReadinessStatus.READY),
            tuple(gaps),
            engine,
        )

    thermal_gap = _thermal_gap(thermal)
    kems_gaps = [gap for gap in (_effective_escape_gap(escape),) if gap and escape.selected]
    kems_status = None
    kems_notices = ()
    method = experiment.method.value.value if experiment.method.is_value else None
    if method is None and bench.method is not None and bench.method.state.is_value:
        method = str(bench.method.state.value)
    kn, kn_inputs, species, kn_gap = _orifice_knudsen(experiment, bench, thermal, pressure)
    threshold = as_decimal(FREE_MOLECULAR_KNUDSEN_MIN)
    low, high = _positive_range(kn) if kn is not None else (None, None)
    if method == MethodToken.KNUDSEN_EFFUSION.value:
        if high is not None:
            minimum_T, maximum_T = _positive_range(kn_inputs["T"].value)
            # Premise: all temperatures in the point schedule occur, and Kn is linear in T.
            # Algebra: max(Kn at Tmin)=max(Kn)*Tmin/Tmax. Units: 1*K/K=1.
            # Sanity: Kn=[2.97,14.86] over 300..1500 K fails at 300 K.
            high_at_minimum_T = high * minimum_T / maximum_T if maximum_T else high
            if high_at_minimum_T < threshold:
                kems_notices = (KnudsenConsistencyNotice(kn, threshold, kn_inputs, species),)
    elif method in {item.value for item in MethodToken}:
        kems_gaps = [ReadinessGap("method", GapReason.OUTSIDE_PRESSURE_REGIME, (method,))]
        kems_status = ReadinessStatus.NOT_APPLICABLE
    elif low is not None and low >= threshold:
        pass
    elif high is not None and high < threshold:
        kems_gaps = [ReadinessGap("knudsen_number_orifice", GapReason.OUTSIDE_PRESSURE_REGIME)]
        kems_status = ReadinessStatus.NOT_APPLICABLE
    else:
        kems_gaps.append(kn_gap or ReadinessGap("knudsen_number_orifice", GapReason.UNSUPPORTED_PRINT_FORM, ("Kn>=10 not established",)))
    rps_gaps = [thermal_gap] if thermal_gap and thermal.selected else []
    if thermal.selected is not None and thermal.selected.route == "temperature_points_only":
        rps_gaps.append(
            ReadinessGap(
                "thermal_path",
                GapReason.MISSING_EVIDENCE,
                ("experiment.thermal_schedule.points", "experiment.thermal_schedule.setpoints_and_holds"),
            )
        )
    rps_status = None
    if pressure.selected is not None and not _pressure_meets_floor(pressure.selected.value):
        value = pressure.selected.value
        _, high = _positive_range(value)
        below = high is not None and (high < RPS_PRESSURE_FLOOR_PA or (
            high == RPS_PRESSURE_FLOOR_PA and value.kind is ValueKind.BOUND and value.bound_operator == "<"
        ))
        gap = ReadinessGap("pressure_boundary", GapReason.BELOW_PRESSURE_FLOOR)
        if below:
            rps_gaps = [gap]
            rps_status = ReadinessStatus.NOT_APPLICABLE
        else:
            rps_gaps.append(gap)
    engine_gaps = []
    engine_status = None
    if observation is not None and is_pure_substance_engine_reference(observation):
        engine_gaps = [pure_substance_engine_point_gap()]
        engine_status = ReadinessStatus.NOT_APPLICABLE
    else:
        intensive = normalized_composition(experiment, bench, observation)
        if intensive.selected is not None and len(intensive.selected.value) == 1:
            engine_gaps = [ReadinessGap("normalized_composition", GapReason.SINGLE_SPECIES_CHARGE)]
            engine_status = ReadinessStatus.NOT_APPLICABLE
    engine_results = tuple(
        build("engine_point", engine_gaps, engine_status, engine)
        for engine in ENGINE_POINT_CONSUMERS
    )
    return (
        ConsumerReadiness("kems", kems_status or (ReadinessStatus.GAP if kems_gaps else ReadinessStatus.READY), tuple(kems_gaps), notices=kems_notices),
        build("rps", rps_gaps, rps_status),
        *engine_results,
    )


def consumer_readiness(experiment: Experiment, bench: Bench, observation: Observation | None = None,
                       *, modelling_inputs=None) -> tuple[ConsumerReadiness, ...]:
    from simulator.battery.consumer_inputs import collect_consumer_inputs
    from simulator.battery.generators.bench import (
        engine_point_requests,
        kems_case,
        melt_activity_requests,
        vacuum_pyrolysis_preset,
    )

    inputs = collect_consumer_inputs(experiment, bench, observation)
    generated = (kems_case(inputs), vacuum_pyrolysis_preset(inputs, modelling_inputs=modelling_inputs),
                 *engine_point_requests(inputs), *melt_activity_requests(
                     inputs, experiment=experiment, bench=bench, observation=observation,
                 ))
    return tuple(item.readiness for item in generated)
