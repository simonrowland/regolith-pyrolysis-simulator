"""Compilation-tier scoring: streamed series cells and engine thermochemistry.

Evaluated compilations stay COMPILATION_ASSESSED. Printed (T, value) pairs
are scored in place. They are not written back as new store rows: a JANAF
slice measured 2026-09-25 was 53,135 JSON bytes for 769 cells and about
2.46 MB if each cell became its own observation (46×). At that ratio the
574,790 banded cells are on the order of 1.8 GB on top of the existing
observation store.

A series point's identity is ``{observation_id}#t{T}v{value}`` with an
``n{occurrence}`` suffix only when the same temperature and value repeat.
Reordering the stored pairs does not rename a printed point. Intervals
are not collapsed. ``transition_temperature`` series are not expanded.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import re
import subprocess
import tempfile
import threading
from collections import defaultdict
from dataclasses import dataclass, field, replace
from decimal import Decimal, ROUND_FLOOR
from functools import lru_cache
from fractions import Fraction
from pathlib import Path
from typing import Callable, Iterable, Literal, Mapping, NamedTuple, Sequence

from simulator.battery.decimal_tokens import decimal_token
from simulator.battery.source_declarations import (
    B677_SOURCE_ID,
    SOURCE_DECLARATIONS,
    source_rule_enabled,
)
from simulator.battery.enums import (
    EQUILIBRIUM_FIT_QUANTITIES,
    FORMATION_QUANTITIES,
    FUSION_QUANTITIES,
    PURE_STANDARD_THERMO,
    QUANTITY_UNITS,
    Authority,
    Engine,
    EvidenceClass,
    IdentityEqualKind,
    NoticeKind,
    PerBasis,
    Phase,
    Polymorph,
    PolymorphRejectionKind,
    Quantity,
    Rail,
    ResidualExclusionKind,
    RefusalReason,
    MetricOperation,
    ResidualStatus,
    point_error_eligible,
    SourceRelation,
    ValueKind,
    ProprietaryEngineRefusal,
    refuse_proprietary_engine_use,
    residual_status_token,
)
from simulator.battery.identity import (
    Identity,
    PA_PER_BAR_DEC,
    _parse_enthalpy_increment_subtype,
    assumed_gas_entropy_standard_pressure_Pa,
    assumed_crystal_standard_pressure_Pa,
    ideal_gas_entropy_pressure_shift_J_per_mol_K,
    identity_equal,
    log10K_from_delta_fG_kJ_mol,
    quantity_token,
    standard_pressure_delta_g_kJ_per_mol,
)
from simulator.battery.polymorph_dictionary import (
    canonical_element_allotrope,
    unrecognised_polymorph_spelling,
)
from simulator.battery.phase_resolution import SOURCE_PHASE_BINDING_PREFIX
from simulator.battery.records import (
    DecisionBand,
    Notice,
    Observation,
    Residual,
    ResidualExclusion,
    Species,
    StatedDefault,
    State,
    Uncertainty,
    Value,
    as_decimal,
    phase_token,
    polymorph_token,
)
from simulator.chemistry.ellingham_thermo import (
    ELLINGHAM_FIT_SEGMENTS,
    ELLINGHAM_OUTSIDE_SEGMENT_REASON,
    EllinghamFitSegment,
    ellingham_same_phase_extension,
    ellingham_segment_for_temperature,
)
from simulator.physical_constants import PA_PER_BAR
from simulator.state_types import StateTag
from openvapour.engines import vaporock
from openvapour.runner.failures import MissingProgram, NativeError, RunnerError

# ``-> [coeff ]Formula(token)``. Coeff defaults to 1 (``TiO2(rutile,s)``).
_PRODUCT_RE = re.compile(
    r"->\s*(?:([0-9]+(?:/[0-9]+)?)\s+)?([A-Za-z][A-Za-z0-9]*)\(([^)]+)\)"
)
_PHASED_SPECIES_RE = re.compile(r"([A-Za-z][A-Za-z0-9]*)\(([^)]+)\)")

# Berman symbols. The live pure-phase call returns the database formula;
# a disagreement is a refusal, not a scored residual. Polymorph labels
# stay on the engine module (_TE_PURE_PHASE_POLYMORPH).
_TE_FORMULA: dict[str, str] = {
    "Fo": "Mg2SiO4",
    "Fa": "Fe2SiO4",
    "Per": "MgO",
    "Qz": "SiO2",
    "Crs": "SiO2",
    "Trd": "SiO2",
    "En": "MgSiO3",
    "cEn": "MgSiO3",
    "pEn": "MgSiO3",
    "Lm": "CaO",
    "Crn": "Al2O3",
    "Spl": "MgAl2O4",
    "And": "Al2SiO5",
    "Ky": "Al2SiO5",
    "Sil": "Al2SiO5",
    # (a) rows. Formula is PurePhaseList.csv Formula. Berman
    # FormulaOveride is empty, so the live call returns this string.
    # Polymorph-confirmed first. Brc is omitted: Mg(OH)2 does not parse.
    "Rt": "TiO2",
    "Mag": "Fe3O4",
    "An": "CaAl2Si2O8",
    "Wo": "CaSiO3",
    # Not an (a) row. Berman has two CaSiO3 crystals. Wo alone would be
    # the unique candidate for unset CaSiO3, which is (c).
    "pWo": "CaSiO3",
    "Gh": "Ca2Al2SiO7",
    "Grs": "Ca3Al2Si3O12",
    "Hem": "Fe2O3",
    "Spn": "CaTiSiO5",
    "Kls": "KAlSiO4",
    "Cal": "CaCO3",
    "Ak": "Ca2MgSi2O7",
    "CaTs": "CaAl2SiO6",
    "Mgs": "MgCO3",
    "Nph": "NaAlSiO4",
    "Prp": "Mg3Al2Si3O12",
    "Jd": "NaAlSi2O6",
    "Chr": "FeCr2O4",
    "Mtc": "CaMgSiO4",
    "Prv": "CaTiO3",
}

_THERMO_QUANTITIES = (
    FORMATION_QUANTITIES
    | EQUILIBRIUM_FIT_QUANTITIES
    | PURE_STANDARD_THERMO
    | FUSION_QUANTITIES
)
_PHASE_ASSEMBLAGE_QUANTITIES = frozenset(
    {Quantity.EQUILIBRIUM_PHASE_COMPOSITION, Quantity.DISTRIBUTION_RATIO}
)
_ENGINE_ELLINGHAM_QUANTITIES = frozenset({Quantity.DELTA_FG, Quantity.LOG10_KF})
_ENGINE_PURE_PHASE_QUANTITIES = frozenset(
    {Quantity.CP, Quantity.S, Quantity.H_MINUS_H298}
)
_ENGINE_THERMO_QUANTITIES: dict[Engine, frozenset[Quantity]] = {
    Engine.INTERNAL_ANALYTICAL: _ENGINE_ELLINGHAM_QUANTITIES | FUSION_QUANTITIES,
    Engine.VAPOROCK: _ENGINE_PURE_PHASE_QUANTITIES,
    Engine.THERMOENGINE: _ENGINE_PURE_PHASE_QUANTITIES,
    Engine.MAGEMIN: _ENGINE_PURE_PHASE_QUANTITIES,
    Engine.NASA_CEA_9: frozenset(
        {
            Quantity.CP,
            Quantity.S,
            Quantity.H_MINUS_H298,
            Quantity.DELTA_FH,
            Quantity.DELTA_FG,
            Quantity.LOG10_KF,
        }
    ),
}
# Engines emit H(T)−H(298.15 K). The Decimal is the subtype anchor; the
# float is the pure-phase call temperature. They are the same value.
_ENGINE_ENTHALPY_ANCHOR_K = Decimal("298.15")
_H298_K = float(_ENGINE_ENTHALPY_ANCHOR_K)
_ANCHOR_OFFSET_LIMIT_K = Decimal("1")
_REFERENCE_PHASE_TOKEN = {
    "solid": Phase.CR,
    "crystal": Phase.CR,
    "crystalline": Phase.CR,
    "cr": Phase.CR,
    "s": Phase.CR,
    "liquid": Phase.L,
    "melt": Phase.L,
    "l": Phase.L,
    "gas": Phase.G,
    "g": Phase.G,
    "glass": Phase.GLASS,
}
# Fallback when the engine does not expose V. Derivation is on
# ``_pressure_effect_bound_J``.
_STATED_PRESSURE_EFFECT_BOUND_J_MOL = Decimal("4")


@dataclass(frozen=True)
class _ThermoPhaseResolution:
    phase: Phase | None
    defaulted: bool
    reason: str
    symbol: str | None = None
    basis: str | None = None
    original_reason: str | None = None
    margin_G_J_mol: Decimal | None = None
    crossover_distance_K: Decimal | None = None


@dataclass(frozen=True)
class _ThermoPhaseAlternative:
    phase: Phase
    stable_value: Decimal | None = None
    symbol: str | None = None
    lower_temperature_K: Decimal | None = None
    entropy_J_mol_K: Decimal | None = None


def _engine_thermo_quantities(engine: Engine) -> frozenset[Quantity]:
    return _ENGINE_THERMO_QUANTITIES.get(engine, frozenset())


class _UnroutedEngines(tuple):
    """Empty thermochemistry route that still names each decline.

    A plain empty tuple is a different case (internal consistency, or a
    quantity this router does not own). Scoring emits one typed refusal
    only for this object, so an eligible cell cannot vanish.
    """

    declines: tuple[str, ...]

    def __new__(cls, declines: tuple[str, ...] = ()) -> _UnroutedEngines:
        result = super().__new__(cls, ())
        result.declines = declines
        return result

    def refusal_engine(self, engines: Sequence[Engine]) -> Engine:
        """Carrier for the one refusal: an engine this route declined.

        ``SCORE_ENGINE_SET`` starts with VapoRock. Using ``engines[0]``
        files the residual on VapoRock when the declines are NASA and
        the pure-phase engines. The first decline that names a member
        of ``engines`` is the carrier.
        """

        by_value = {engine.value: engine for engine in engines}
        for decline in self.declines:
            engine = by_value.get(decline.split(":", 1)[0])
            if engine is not None:
                return engine
        if not engines:
            raise ValueError("unrouted compilation cell has no engine")
        return engines[0]


def _compilation_engines_for_pair(
    engines: Sequence[Engine],
    identity: Identity,
    *,
    origin: str = "",
    source_table_id: str | None = None,
) -> tuple[Engine, ...]:
    """Keep engines whose owners declare a capability for this identity.

    Phase-assemblage quantities reach every requested engine. Scoring,
    the unrouted summary, and the NASA-9 fit all call this function.
    An engine that cannot report an assemblage refuses in
    ``_predict_phase_row``; dropping it here left no residual.
    """

    quantity = quantity_token(identity)
    if quantity is None:
        return tuple(engines)
    if quantity in _PHASE_ASSEMBLAGE_QUANTITIES:
        return tuple(engines)
    if quantity is Quantity.P_PARTIAL:
        return tuple(engine for engine in engines if engine is not Engine.MAGEMIN)
    if quantity is Quantity.FE3_FE2_RATIO:
        return tuple(
            engine
            for engine in engines
            if engine not in {Engine.MAGEMIN, Engine.VAPOROCK}
        )
    if quantity not in _THERMO_QUANTITIES:
        return tuple(engines)
    species = identity.species
    phase = phase_token(species) if species is not None else None
    temperature = _state_value(identity.temperature_K)
    temperature_d = None if temperature is None else as_decimal(temperature)
    # A printed window is a phase. Unknown with no window stays on every
    # thermo engine so the attempt can flag the engine-stable default.
    source_window = (
        _source_phase_window(
            identity,
            source_table_id=source_table_id,
            temperature_K=temperature_d,
        )
        if species is not None and phase is None
        else None
    )
    routed: list[Engine] = []
    declines: list[str] = []
    for engine in engines:
        if quantity not in _engine_thermo_quantities(engine):
            continue
        if species is None or (phase is None and source_window is None):
            routed.append(engine)
            continue
        if engine in {Engine.THERMOENGINE, Engine.MAGEMIN}:
            temperature = _state_value(identity.temperature_K)
            resolution = _resolve_symbol(
                engine,
                identity,
                origin=origin,
                source_table_id=source_table_id,
                temperature_K=(
                    None if temperature is None else as_decimal(temperature)
                ),
            )
            if resolution.symbol is not None or resolution.reason not in {
                "pure-phase-is-crystal-only",
                "pure-phase-symbol-unmapped",
            }:
                routed.append(engine)
            else:
                declines.append(f"{engine.value}:{resolution.reason}")
            continue
        if engine is Engine.NASA_CEA_9:
            temperature = _state_value(identity.temperature_K)
            temperature_d = None if temperature is None else as_decimal(temperature)
            phase_resolution = _resolve_symbol(
                Engine.NASA_CEA_9,
                identity,
                origin=origin,
                source_table_id=source_table_id,
                temperature_K=temperature_d,
            )
            if phase_resolution.phase is None:
                routed.append(engine)
                continue
            resolution = _nasa_cea_9_record_for_species(
                species,
                temperature_d,
                phase_override=phase_resolution.phase,
                record_override_id=phase_resolution.symbol,
            )
            if resolution.record is not None or resolution.reason not in {
                "nasa-cea-formula-not-covered",
                "nasa-cea-phase-not-covered",
            }:
                routed.append(engine)
            else:
                declines.append(f"{engine.value}:{resolution.reason}")
            continue
        if engine is Engine.VAPOROCK:
            capability = _vaporock_gas_phase_capability(identity)
            if capability is None and source_window is not None:
                resolution = _resolve_symbol(
                    Engine.VAPOROCK,
                    identity,
                    origin=origin,
                    source_table_id=source_table_id,
                    temperature_K=temperature_d,
                )
                capability = (
                    None
                    if resolution.phase is None
                    else resolution.phase is Phase.G
                )
            if capability is not False:
                routed.append(engine)
            else:
                declines.append(f"{engine.value}:engine-thermo-does-not-emit")
            continue
        if (
            engine is Engine.INTERNAL_ANALYTICAL
            and quantity in _ENGINE_ELLINGHAM_QUANTITIES
        ):
            temperature = _state_value(identity.temperature_K)
            if temperature is not None and as_decimal(temperature) > 0:
                attempt = _ellingham_attempt(
                    identity,
                    quantity,
                    as_decimal(temperature),
                    origin="compilation-routing",
                )
                reason = attempt.refusal_detail.get("reason")
                if reason in {
                    "engine-thermo-does-not-emit",
                    "ellingham-phase-or-polymorph-not-in-fit",
                }:
                    declines.append(f"{engine.value}:{reason}")
                    continue
        # Internal Analytical's fusion evaluator remains the capability
        # owner; only its declared fusion quantities are routed here.
        routed.append(engine)
    if routed:
        return tuple(routed)
    return _UnroutedEngines(tuple(declines))


def _compilation_engines_for_scoring(
    engines: Sequence[Engine],
    observation: Observation,
    origin: str | None,
    *,
    production_scoring: bool,
) -> tuple[Engine, ...]:
    """Apply production compilation filtering before building residuals.

    Phase-assemblage rows go through ``_compilation_engines_for_pair``,
    the same owner the unrouted summary and the NASA-9 fit use.
    """

    if not production_scoring:
        return tuple(engines)
    from simulator.battery.score import is_compilation_source, is_internal_consistency

    if (
        isinstance(observation.identity, Identity)
        and quantity_token(observation.identity) in _PHASE_ASSEMBLAGE_QUANTITIES
    ):
        return _compilation_engines_for_pair(engines, observation.identity)
    if not (
        is_compilation_evidence(observation)
        or is_compilation_source(observation.source_id, origin)
    ):
        return tuple(engines)
    if is_internal_consistency(origin):
        return ()
    if not isinstance(observation.identity, Identity):
        return tuple(engines)
    return _compilation_engines_for_pair(
        engines,
        observation.identity,
        origin=origin or observation.observation_id,
        source_table_id=(
            observation.locator.table
            if observation.locator is not None
            and source_rule_enabled(observation.source_id, "janaf_phase_table_id")
            else None
        ),
    )


def _unrouted_compilation_prediction(
    observation: Observation,
    engine: Engine,
    declines: tuple[str, ...],
):
    """One typed refusal when no thermo engine can be called for this cell."""

    identity = observation.identity
    quantity = quantity_token(identity) if isinstance(identity, Identity) else None
    if quantity is None:
        raise ValueError("unrouted compilation cell has no quantity")
    attempt = _refuse(
        RefusalReason.UNSUPPORTED,
        "compilation-thermo-unrouted",
        quantity=quantity,
        origin=observation.observation_id,
        extra={"declines": list(declines)},
    )
    return _prediction_from_attempt(engine, observation, attempt)


class _SelectedResiduals(tuple):
    """Keep pre-score selection beside the legacy residual tuple."""

    def __new__(cls, residuals, selected_ids):
        result = super().__new__(cls, residuals)
        result.selected = frozenset(selected_ids)
        return result


def unrouted_compilation_summary_lines(
    observations: Mapping[str, Observation],
    origins: Mapping[str, str],
    engines: Sequence[Engine],
    selected_observation_ids: Iterable[str],
) -> list[str]:
    """Aggregate compilation engine pairs omitted by the production router."""

    from simulator.battery.score import (
        is_compilation_source,
        is_internal_consistency,
    )

    counts: dict[tuple[str, str, str], int] = defaultdict(int)
    selected_ids = {
        parent_observation_id(observation_id)
        for observation_id in selected_observation_ids
    }
    for observation_id in sorted(selected_ids):
        observation = observations.get(observation_id)
        if observation is None:
            continue
        origin = origins.get(observation.observation_id)
        if not (
            is_compilation_evidence(observation)
            or is_compilation_source(observation.source_id, origin)
        ):
            continue
        for point in _iter_compilation_series_cells(observation, origin):
            if not isinstance(point.identity, Identity):
                continue
            quantity = quantity_token(point.identity)
            if quantity is None:
                continue
            phase = (
                phase_token(point.identity.species)
                if point.identity.species is not None
                else None
            )
            routed = (
                ()
                if is_internal_consistency(origin)
                else _compilation_engines_for_pair(
                    engines,
                    point.identity,
                    origin=point.observation_id,
                    source_table_id=(
                        point.locator.table
                        if point.locator is not None
                        and source_rule_enabled(point.source_id, "janaf_phase_table_id")
                        else None
                    ),
                )
            )
            for engine in engines:
                if engine not in routed:
                    phase_name = "unknown" if phase is None else phase.value
                    counts[(engine.value, quantity.value, phase_name)] += 1
    if not counts:
        return []
    lines = [
        "",
        "### Unrouted compilation engine pairs",
        "",
        "Each row summarizes compilation cells skipped before engine scoring.",
        "",
        "| engine | quantity | phase | skipped cells |",
        "|---|---|---|---:|",
    ]
    lines.extend(
        f"| {engine} | {quantity} | {phase} | {count} |"
        for (engine, quantity, phase), count in sorted(counts.items())
    )
    return lines


@dataclass(frozen=True)
class _Product:
    formula: str
    coeff: Fraction
    phase: Phase | None
    polymorph: str | None  # None = generic crystal or a fluid
    token: str
    literature_note: bool = False  # citation text, not a phase


@dataclass(frozen=True)
class _CompilationSeriesCell:
    """Scalar scoring view of one stored compilation-series cell."""

    parent: Observation
    observation_id: str
    identity: Identity
    value: Value
    notices: tuple[Notice, ...]

    @property
    def derived_from(self) -> tuple[str, ...]:
        return (self.parent.observation_id,) + tuple(self.parent.derived_from or ())

    def __getattr__(self, name: str) -> object:
        return getattr(self.parent, name)


@dataclass(frozen=True)
class ThermoAttempt:
    """One engine thermochemistry attempt. ``value is None`` is a refusal.

    Never a placeholder 0. ``call_evidence`` names the segment or phase.
    """

    value: Decimal | None
    unit: str | None
    authority: Authority
    notices: tuple[Notice, ...]
    refusal_reason: RefusalReason | None
    refusal_detail: dict[str, object]
    call_evidence: str
    coefficient_sources: tuple[str, ...] | None = None
    exclusion: ResidualExclusion | None = None
    _phase_resolution: _ThermoPhaseResolution | None = None


@dataclass(frozen=True)
class _Nasa9FitComparison:
    record: Mapping[str, object]
    quantity: Quantity
    temperature_K: Decimal
    engine: Engine
    reference: Observation
    residual: Residual


def _decimal_token(value: Decimal) -> str:
    text = decimal_token(value)
    if text == "-0":
        return "0"
    return text


_NASA9_FIT_GRID_RULE = (
    "Tmin, Tmax, and every interior 100 K multiple; when that yields more than "
    "11 points, use 11 evenly spaced points including both endpoints"
)


def _nasa9_fit_temperature_grid(
    valid_min: Decimal, valid_max: Decimal
) -> tuple[Decimal, ...]:
    """Return the declared bounded grid for a range-only NASA-9 fit."""

    if valid_min > valid_max:
        return ()
    points = [valid_min]
    # Floor then advance selects the first strict interior multiple; an exact
    # lower-bound multiple is already included as Tmin.
    next_multiple = (valid_min / Decimal("100")).to_integral_value(
        rounding=ROUND_FLOOR
    ) + 1
    interior = next_multiple * Decimal("100")
    while interior < valid_max:
        points.append(interior)
        interior += Decimal("100")
    if valid_max != valid_min:
        points.append(valid_max)
    if len(points) <= 11:
        return tuple(points)

    # The convention caps dense ranges at 11 samples, preserving both printed
    # limits and dividing the entire validity span into ten equal intervals.
    interval = (valid_max - valid_min) / Decimal("10")
    return tuple(valid_min + interval * index for index in range(11))


def _is_decimal_token(text: str) -> bool:
    body = text[1:] if text.startswith("-") else text
    if not body or body.count(".") > 1:
        return False
    return body.replace(".", "").isdigit()


def _is_point_suffix(suffix: str) -> bool:
    if not suffix.startswith("t"):
        return False
    body = suffix[1:]
    head, sep, tail = body.partition("v")
    if not sep or not head:
        return False
    if "n" in tail:
        value, mark, occurrence = tail.rpartition("n")
        if not mark or not occurrence.isdigit():
            return False
        tail = value
    return _is_decimal_token(head) and _is_decimal_token(tail)


def compilation_point_id(
    observation_id: str,
    temperature: Decimal,
    magnitude: Decimal,
    occurrence: int = 0,
) -> str:
    """Stable id of one printed series cell. Not its stored position."""

    token = f"t{_decimal_token(temperature)}v{_decimal_token(magnitude)}"
    if occurrence:
        token = f"{token}n{occurrence}"
    return f"{observation_id}#{token}"


def compilation_point_temperature(reference_id: str) -> Decimal | None:
    """Printed T of a compilation series cell id, else None.

    The inverse of the ``t`` token ``compilation_point_id`` writes. Ids that
    are not a printed cell (plain ids, ``#<index>`` points) return None.
    """

    _parent, sep, suffix = reference_id.rpartition("#")
    if not sep or not _is_point_suffix(suffix):
        return None
    return Decimal(suffix[1:].partition("v")[0])


def parent_observation_id(reference_id: str) -> str:
    """Series-point ids end in ``#<index>`` or ``#t<T>v<value>``.

    Anything else is itself. No stored observation id contains ``#``.
    """

    parent, sep, suffix = reference_id.rpartition("#")
    if sep and (suffix.isdigit() or _is_point_suffix(suffix)):
        return parent
    return reference_id


def is_compilation_evidence(observation: Observation) -> bool:
    evidence = observation.evidence.class_
    return bool(
        evidence.is_value and evidence.value is EvidenceClass.COMPILATION_ASSESSED
    )


def _is_compilation_thermo_reference(
    observation: Observation, origin: str | None
) -> bool:
    is_compilation_source, is_internal_consistency, is_sf04_workbook, _parse = (
        _score_predicates()
    )
    quantity = (
        quantity_token(observation.identity)
        if isinstance(observation.identity, Identity)
        else None
    )
    compilation = is_compilation_evidence(observation) or is_compilation_source(
        observation.source_id, origin
    )
    return bool(
        quantity in FORMATION_QUANTITIES | PURE_STANDARD_THERMO | FUSION_QUANTITIES
        and compilation
        and not is_internal_consistency(origin)
        and not is_sf04_workbook(observation)
    )


def _score_predicates():
    from simulator.battery.score import (
        is_compilation_source,
        is_internal_consistency,
        is_sf04_workbook,
        parse_species_formula,
    )

    return is_compilation_source, is_internal_consistency, is_sf04_workbook, parse_species_formula


def _is_janaf_compilation_observation(
    observation: Observation, origin: str | None
) -> bool:
    is_compilation_source, is_internal_consistency, is_sf04_workbook, _parse = (
        _score_predicates()
    )
    source_id = observation.source_id or ""
    compilation_family = SOURCE_DECLARATIONS.get(source_id, {}).get(
        "compilation_family"
    )
    janaf_source = (
        compilation_family is not None and compilation_family.value == "janaf"
    ) or (
        (origin or "").replace("\\", "/").startswith("compilations-janaf/")
    )
    compilation_source = is_compilation_evidence(observation) or is_compilation_source(
        source_id, origin
    )
    return bool(
        janaf_source
        and compilation_source
        and not is_internal_consistency(origin)
        and not is_sf04_workbook(observation)
    )


def _compilation_series_pairs(
    observation: Observation,
    origin: str | None,
) -> tuple[tuple[object, object], ...] | None:
    is_compilation_source, is_internal_consistency, is_sf04_workbook, _parse = (
        _score_predicates()
    )
    if is_internal_consistency(origin) or is_sf04_workbook(observation):
        return None
    compilation = is_compilation_evidence(observation) or is_compilation_source(
        observation.source_id, origin
    )
    value = observation.value
    if (
        not compilation
        or value.kind is not ValueKind.SERIES
        or not value.series
        or not isinstance(observation.identity, Identity)
        or quantity_token(observation.identity) is Quantity.TRANSITION_TEMPERATURE
    ):
        return None
    return value.series


def _compilation_series_point_count(
    observation: Observation,
    origin: str | None = None,
) -> int:
    pairs = _compilation_series_pairs(observation, origin)
    return 1 if pairs is None else len(pairs)


def _series_point_cell(
    observation: Observation,
    temperature: Decimal,
    magnitude: Decimal,
    occurrence: int,
) -> _CompilationSeriesCell:
    """One printed series cell. The catalog and the scorer share this constructor."""

    identity = replace(observation.identity, temperature_K=State.of(temperature))
    notices = observation.notices
    reaction = identity.reaction
    # The stored series has one id. A reference that changes with temperature
    # is unknown on that id and resolved here, at the printed temperature.
    from simulator.battery.migrate import (
        _REFERENCE_CHANGES_INSIDE_SERIES, _formation_window_notices,
        compilation_formation_at_temperature,
    )

    if (
        isinstance(reaction, State)
        and reaction.is_unknown
        and reaction.reason
        and _REFERENCE_CHANGES_INSIDE_SERIES in reaction.reason
    ):
        species = identity.species
        quantity = quantity_token(identity)
        source_id = observation.source_id
        if (
            species is not None
            and species.formula
            and quantity is not None
            and source_id
        ):
            formed = compilation_formation_at_temperature(
                source_id, species.formula, species, temperature
            )
            if formed is not None:
                identity = replace(
                    identity,
                    reaction=formed.reaction,
                    formation_elements=formed.formation_elements,
                )
                notices = observation.notices + _formation_window_notices(
                    formed,
                    (temperature,),
                    quantity,
                    observation.observation_id,
                )
    return _CompilationSeriesCell(
        parent=observation,
        observation_id=compilation_point_id(
            observation.observation_id, temperature, magnitude, occurrence
        ),
        identity=identity,
        value=Value.point_of(magnitude),
        notices=notices,
    )


def _compilation_series_slots(
    observation: Observation,
    origin: str | None = None,
):
    """Yield ``(temperature, magnitude, occurrence)`` without building cells.

    ``None`` means this observation is not a compilation series. Occurrence
    matches ``_series_point_cell`` so a later caller can build one cell.
    """

    pairs = _compilation_series_pairs(observation, origin)
    if pairs is None:
        return None
    seen: dict[str, int] = {}

    def generate():
        for temperature, magnitude in pairs:
            temp_d = as_decimal(temperature)
            mag_d = as_decimal(magnitude)
            key = f"{_decimal_token(temp_d)}|{_decimal_token(mag_d)}"
            occurrence = seen.get(key, 0)
            seen[key] = occurrence + 1
            yield temp_d, mag_d, occurrence

    return generate()


def _iter_compilation_series_cells(
    observation: Observation,
    origin: str | None = None,
) -> Iterable[Observation | _CompilationSeriesCell]:
    slots = _compilation_series_slots(observation, origin)
    if slots is None:
        yield observation
        return
    for temperature, magnitude, occurrence in slots:
        yield _series_point_cell(observation, temperature, magnitude, occurrence)


def _state_value(state: object) -> object | None:
    if isinstance(state, State):
        return state.value if state.is_value else None
    return state


def _per_basis(identity: Identity) -> PerBasis | None:
    value = _state_value(identity.per)
    return value if isinstance(value, PerBasis) else None


def _product_phase(token: str) -> tuple[Phase, str | None]:
    text = token.strip().lower()
    if text in {"liquid", "l"}:
        return Phase.L, None
    if text in {"g", "gas"}:
        return Phase.G, None
    specific = text[:-2] if text.endswith(",s") else text
    if specific in {"s", "cr", "c"}:
        return Phase.CR, None
    return Phase.CR, specific


def _is_literature_phase_note(token: str) -> bool:
    """``lit. liquid range`` cites a neighbour. It is not a phase token."""

    return "lit." in token.strip().lower()


def _parse_product(segment: EllinghamFitSegment) -> _Product | None:
    match = _PRODUCT_RE.search(segment.phase_basis)
    if match is None:
        return None
    coeff_text, formula, token = match.group(1), match.group(2), match.group(3)
    coeff = Fraction(1) if coeff_text is None else Fraction(coeff_text)
    if coeff != Fraction(segment.n_ox).limit_denominator(12) and abs(
        float(coeff) - float(segment.n_ox)
    ) > 1e-9:
        return None
    if _is_literature_phase_note(token):
        return _Product(
            formula,
            coeff,
            None,
            None,
            token.strip(),
            literature_note=True,
        )
    phase, polymorph = _product_phase(token)
    return _Product(formula, coeff, phase, polymorph, token.strip())


def _janaf_row_contains(temperature: float, row: object) -> bool:
    """One JANAF coefficient row. Open at T_min, closed at T_max.

    This is the only copy of that bound. ``_vaporock_gas_attempt``,
    ``_classify_shomate_enthalpy_form``, and the source-basis adapter use it.
    """

    return temperature > float(row["T_min"]) and temperature <= float(row["T_max"])


def _registered_vaporock() -> tuple[Path, Path] | None:
    """(checkout, JANAF CSV path) of the registered install, or None."""

    from openvapour.install.find import engine_install_path, find_registered
    from openvapour.install.pins import load_engine_lock

    lock = load_engine_lock()
    pin = lock.engines["vaporock"]
    entry = find_registered("vaporock", pin.pin)
    if entry is None or entry.kind != "python":
        return None
    checkout = engine_install_path(lock, entry.executable.parents[2], "vaporock")
    package = checkout / (pin.editable_subdir or "vaporock") / "vaporock"
    return checkout, package / "data" / "JANAF-vapor-data-full.csv"


def _installed_janaf_vapor_csv() -> Path | None:
    registered = _registered_vaporock()
    return registered[1] if registered else None


_JANAF_INTERVALS = Path(__file__).with_name("vaporock_janaf_intervals.json")


def _janaf_source() -> dict:
    from openvapour.install.pins import load_engine_lock

    vaporock = load_engine_lock().engines["vaporock"]
    return {"pin": vaporock.pin, "patches": list(vaporock.patches)}


def _registered_janaf_intervals() -> dict:
    path = _installed_janaf_vapor_csv()
    if path is None:
        raise RuntimeError("No registered private VapoRock for the current pin")
    source = path.read_bytes()
    intervals = defaultdict(list)
    for row in csv.DictReader(io.StringIO(source.decode("utf-8"), newline="")):
        intervals[row["species_name"]].append(
            {"T_min": row["T_min"], "T_max": row["T_max"]}
        )
    return {
        **_janaf_source(),
        "sha256": hashlib.sha256(source).hexdigest(),
        "intervals": dict(intervals),
    }


def _write_janaf_intervals() -> None:
    """Regenerate from the pinned, patched JANAF-vapor-data-full.csv."""
    text = json.dumps(_registered_janaf_intervals(), indent=2, sort_keys=True)
    _JANAF_INTERVALS.write_text(text + "\n", encoding="utf-8")


@lru_cache(maxsize=1)
def _janaf_vapor_rows() -> dict[str, list[dict[str, str]]]:
    table = json.loads(_JANAF_INTERVALS.read_text(encoding="utf-8"))
    if {key: table[key] for key in ("pin", "patches")} != _janaf_source():
        raise RuntimeError(f"{_JANAF_INTERVALS.name} describes another VapoRock; regenerate it")
    return table["intervals"]


def _janaf_selection(
    temperature: float, rows: Sequence[Mapping[str, float | str]]
) -> tuple[bool, int | None]:
    """Return coverage and the row index if unambiguous."""
    hits = [i for i, row in enumerate(rows) if _janaf_row_contains(temperature, row)]
    return bool(hits), hits[0] if len(hits) == 1 else None


def vaporock_gas_has_one_coefficient_row(
    species_name: str,
    temperatures_K: Iterable[Decimal],
) -> bool:
    """Use the pinned intervals so migration needs no installed engine."""
    rows = _janaf_vapor_rows().get(species_name, ())
    return any(_janaf_selection(float(t), rows)[1] is not None for t in temperatures_K)


_JANAF_RUNNER_LOCK = threading.Lock()


def _janaf_runner():
    """The one kept VapoRock runner for JANAF scoring in this process."""

    runner = getattr(_janaf_runner, "_runner", None)
    if runner is not None and getattr(runner, "is_alive", lambda: True)():
        return runner
    with _JANAF_RUNNER_LOCK:
        runner = getattr(_janaf_runner, "_runner", None)
        if runner is not None and getattr(runner, "is_alive", lambda: True)():
            return runner
        if runner is not None:
            setattr(_janaf_runner, "_runner", None)
            runner.close()
        runner = vaporock.start()
        setattr(_janaf_runner, "_runner", runner)
        return runner


def _janaf_call(runner, request: dict) -> dict:
    with _JANAF_RUNNER_LOCK:
        return runner.call(request)


def _janaf_number(value) -> float:
    if isinstance(value, dict):
        return float(value["nonfinite"])
    return float(value)


def _janaf_species_rows(
    runner, species_name: str
) -> tuple[tuple[dict[str, float], ...] | None, object]:
    """(Coefficient rows as plain dicts or None when absent, module path)."""

    reply = _janaf_call(runner, {"janaf": {"species": species_name}})
    if reply.get("status") == "absent":
        return None, reply.get("module")
    if reply.get("status") != "present":
        raise ValueError(f"unexpected JANAF rows reply: {reply!r}")
    columns = reply["columns"]
    rows = []
    for values in reply["rows"]:
        if len(values) != len(columns):
            raise ValueError(f"unexpected JANAF row width: {values!r}")
        rows.append(
            {name: _janaf_number(value) for name, value in zip(columns, values)}
        )
    return tuple(rows), reply.get("module")


def _janaf_evaluation(
    runner,
    species_name: str,
    row_number: int,
    temperature: float,
    fields: tuple[str, ...] = ("S", "dH"),
) -> dict[str, float]:
    """Requested S/dH values from VapoRock's own JANAF methods."""

    reply = _janaf_call(
        runner,
        {
            "janaf": {
                "species": species_name,
                "row": row_number,
                "temperature_K": float(temperature),
                "fields": list(fields),
            }
        },
    )
    if reply.get("status") != "present":
        raise ValueError(f"unexpected JANAF evaluation reply: {reply!r}")
    return {field: _janaf_number(reply[field]) for field in fields}


def _janaf_unavailable_refusal(
    exc: BaseException,
    quantity: Quantity,
    origin: str,
    call_evidence: str,
) -> ThermoAttempt:
    detail = (
        f"{exc}. Run python -m openvapour install vaporock"
        if isinstance(exc, MissingProgram)
        else str(exc)
    )
    return _refuse(
        RefusalReason.ATTEMPTED_UNAVAILABLE,
        "vaporock-janaf-unavailable",
        quantity=quantity,
        origin=origin,
        extra={"engine": Engine.VAPOROCK.value, "detail": detail},
        call_evidence=call_evidence,
    )


def formula_is_ellingham_oxide_product(formula: str) -> bool:
    """True when the formula's composition is a parsed Ellingham oxide product.

    Same composition parser the formation attempt uses. A string spelling
    that does not parse is not a match.
    """

    _, _, _, parse_species_formula = _score_predicates()
    target = parse_species_formula(formula)
    if target is None:
        return False
    return target in _ellingham_product_compositions(parse_species_formula)


def _ellingham_product_compositions(parse_species_formula) -> frozenset:
    cached = getattr(_ellingham_product_compositions, "_value", None)
    if cached is None:
        found = []
        for segments in ELLINGHAM_FIT_SEGMENTS.values():
            for segment in segments:
                product = _parse_product(segment)
                if product is None:
                    continue
                parsed = parse_species_formula(product.formula)
                if parsed is not None and parsed not in found:
                    found.append(parsed)
        cached = frozenset(found)
        setattr(_ellingham_product_compositions, "_value", cached)
    return cached
def _crystal_coefficient_donor(
    metal: str, segment: EllinghamFitSegment
) -> str | None:
    """Phase basis of a crystal neighbour whose dH and dS this segment copies.

    Equality is the stored floats. The only such pair is the MnO
    ``lit. liquid range`` segment and the MnO(s) segment below it; any
    later pair is the same refusal.
    """

    for other in ELLINGHAM_FIT_SEGMENTS.get(metal, ()):
        if other is segment:
            continue
        if (
            other.dH_f_kJ_per_mol_O2 != segment.dH_f_kJ_per_mol_O2
            or other.dS_f_kJ_per_mol_K_per_mol_O2
            != segment.dS_f_kJ_per_mol_K_per_mol_O2
        ):
            continue
        parsed = _parse_product(other)
        if (
            parsed is not None
            and not parsed.literature_note
            and parsed.phase is Phase.CR
        ):
            return other.phase_basis
    return None


def _phase_compatible(product: _Product, identity: Identity) -> bool:
    if product.literature_note or product.phase is None:
        return False
    if phase_token(identity.species) is not product.phase:
        return False
    if product.phase is not Phase.CR:
        return True
    identity_poly = polymorph_token(identity.species)
    identity_name = None if identity_poly is None else identity_poly.value
    if product.polymorph is None:
        return True
    if identity_name is None:
        return False
    return identity_name == product.polymorph


# These tokens do not name a crystal form. REFERENCE is resolved to the
# standard state at T before comparison. CRYSTALLINE is not alpha or beta.
_NONSPECIFIC_ELEMENT_ALLOTROPES = frozenset(
    {Polymorph.REFERENCE.value, Polymorph.CRYSTALLINE.value}
)


def _element_basis_label(
    formula: str, phase: Phase | None, allotrope: str | None
) -> str:
    if phase is None:
        return formula
    if allotrope:
        return f"{formula}({phase.value},{allotrope})"
    return f"{formula}({phase.value})"


def _segment_element_bases(
    segment: EllinghamFitSegment,
) -> dict[str, tuple[Phase, str | None]]:
    reactant_side = segment.phase_basis.split("->", 1)[0]
    return {
        formula: _product_phase(token)
        for formula, token in _PHASED_SPECIES_RE.findall(reactant_side)
        if formula != "O2"
    }


def _ellingham_call(metal: str, product: _Product, temperature_K: Decimal) -> str:
    call = f"ellingham:{metal}:{product.token}:T={temperature_K}"
    if product.polymorph is None and product.phase is Phase.CR:
        call += ":generic-solid"
    return call


def _outside_segment_refusal(
    segment: EllinghamFitSegment,
    temperature_K: Decimal,
    *,
    quantity: Quantity,
    origin: str,
    call_evidence: str,
) -> ThermoAttempt:
    """Refuse a clamp that is not a same-phase extension.

    The caller answers a same-phase extension before this helper. What
    remains is a phase crossing, an ambiguous neighbour, or a copied-liquid
    label read outside its range.
    """

    return _refuse(
        RefusalReason.UNSUPPORTED,
        ELLINGHAM_OUTSIDE_SEGMENT_REASON,
        quantity=quantity,
        origin=origin,
        extra={
            "segment_range_K": [segment.range_K[0], segment.range_K[1]],
            "temperature_K": str(temperature_K),
            "phase_basis": segment.phase_basis,
        },
        call_evidence=call_evidence,
    )


def _janaf_element_reference(
    formula: str, temperature_K: Decimal
) -> tuple[tuple[Phase, str | None] | None, str]:
    """Phase and allotrope from the element's JANAF (ref) table.

    The schedule owner is ``_element_reference_state``. ``None`` means that
    table does not name a single state at this temperature.
    """

    from simulator.battery.generators.janaf import _element_reference_state

    species_state, _count, _locator, note, _convention = _element_reference_state(
        formula, temperature_K
    )[:5]
    if not species_state.is_value:
        return None, species_state.reason or note
    species = species_state.value
    phase = phase_token(species)
    if phase is None:
        return None, note
    poly = polymorph_token(species)
    return (phase, None if poly is None else poly.value), note


def _element_reference_refusal(
    identity: Identity,
    segment: EllinghamFitSegment,
    *,
    temperature_K: Decimal,
    quantity: Quantity,
    origin: str,
    call_evidence: str,
) -> tuple[ThermoAttempt | None, tuple[Notice, ...]]:
    """Refuse a declared reactant whose phase or allotrope is not this segment.

    Each known element reactant is compared on its own. An unknown phase on
    one term, including O2 or the product, does not skip the others. A
    missing reaction is not this refusal; the standard-pressure transform
    still owns the phases it needs.

    ``Polymorph.REFERENCE`` means the element's standard state at this
    temperature, taken from its JANAF (ref) table. The B1452 crystal stamp
    is not that state. An unresolved reference state is admissible and
    noticed. An omitted observation allotrope is not a mismatch. A
    nonspecific token, including crystalline, is not a declared name. A
    declared named allotrope is compared with the allotrope that table
    gives a generic segment solid; if the table names none, the segment
    cannot support the declaration. CEA ``Zr(a)`` / ``Zr(b)`` and JANAF
    alpha / beta are one allotrope.
    """

    reaction = _explicit_reaction(identity)
    if reaction is None:
        return None, ()
    segment_bases = _segment_element_bases(segment)
    notices: list[Notice] = []
    for term in reaction.terms:
        if term.coefficient >= 0 or term.species.formula == "O2":
            continue
        formula = term.species.formula
        cell_phase = phase_token(term.species)
        cell_poly = polymorph_token(term.species)
        cell_allotrope = None if cell_poly is None else cell_poly.value
        if cell_allotrope == Polymorph.REFERENCE.value:
            resolved, detail = _janaf_element_reference(formula, temperature_K)
            if resolved is None:
                notices.append(
                    Notice(
                        kind=NoticeKind.INPUT_OMITTED,
                        affected_quantities=(quantity,),
                        reason=(
                            "element-reference-state-unresolved: "
                            f"{formula} at {temperature_K} K; {detail}"
                        ),
                        origin=origin,
                    )
                )
                continue
            cell_phase, cell_allotrope = resolved
        if cell_phase is None:
            continue
        found = segment_bases.get(formula)
        if found is None:
            segment_phase: Phase | None = None
            segment_allotrope = None
        else:
            segment_phase, segment_allotrope = found
        segment_allotrope_name = canonical_element_allotrope(formula, segment_allotrope)
        if segment_phase is Phase.CR and segment_allotrope_name is None:
            resolved_segment, _detail = _janaf_element_reference(formula, temperature_K)
            if (
                resolved_segment is not None
                and resolved_segment[0] is Phase.CR
                and resolved_segment[1] is not None
            ):
                segment_allotrope = resolved_segment[1]
                segment_allotrope_name = canonical_element_allotrope(
                    formula, segment_allotrope
                )
        cell_allotrope_name = canonical_element_allotrope(formula, cell_allotrope)
        observation_basis = _element_basis_label(
            formula, cell_phase, cell_allotrope_name
        )
        segment_basis = _element_basis_label(
            formula, segment_phase, segment_allotrope_name
        )
        extra: dict[str, object] = {
            "element": formula,
            "cell_phase": cell_phase.value,
            "segment_phase": None if segment_phase is None else segment_phase.value,
            "observation_element_basis": observation_basis,
            "segment_element_basis": segment_basis,
        }

        def refuse(detail: str, **more: object) -> tuple[ThermoAttempt, tuple[Notice, ...]]:
            return (
                _refuse(
                    RefusalReason.IDENTITY_MISMATCH,
                    detail,
                    quantity=quantity,
                    origin=origin,
                    extra={**extra, **more},
                    call_evidence=call_evidence,
                ),
                (),
            )

        if segment_phase is not cell_phase:
            return refuse("identity-mismatch-element-reference-phase")
        specific = (
            cell_allotrope_name is not None
            and cell_allotrope_name not in _NONSPECIFIC_ELEMENT_ALLOTROPES
        )
        if (
            specific
            and segment_allotrope_name
            and cell_allotrope_name != segment_allotrope_name
        ):
            return refuse(
                "identity-mismatch-element-reference-allotrope",
                cell_allotrope=cell_allotrope_name,
                segment_allotrope=segment_allotrope_name,
            )
        if specific and segment_allotrope_name is None:
            return refuse(
                "identity-mismatch-element-reference-allotrope",
                cell_allotrope=cell_allotrope_name,
                segment_allotrope=segment_allotrope_name,
            )
    return None, tuple(notices)


def _vaporock_gas_provenance(module_path) -> str:
    """Identify the child's JANAF table and checkout, once per module path."""
    path = Path(module_path).resolve()
    cached = getattr(_vaporock_gas_provenance, "_identity", None)
    if cached is None or cached[0] != str(path):
        table_path = (
            path.parent / "data" / "JANAF-vapor-data-full.csv"
        ).resolve(strict=True)
        table_sha256 = hashlib.sha256(table_path.read_bytes()).hexdigest()
        checkout = path.parents[2]
        git_sha = subprocess.run(
            ["git", "-C", str(checkout), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
        dirty = bool(
            subprocess.run(
                ["git", "-C", str(checkout), "status", "--porcelain"],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout.strip()
        )
        identity = (
            f"janaf_csv_path={table_path}:janaf_csv_sha256={table_sha256}:"
            f"vaporock_git_sha={git_sha}:vaporock_git_dirty={str(dirty).lower()}"
        )
        cached = (str(path), identity)
        setattr(_vaporock_gas_provenance, "_identity", cached)
    return cached[1]


def _refuse(
    reason: RefusalReason,
    detail: str,
    *,
    quantity: Quantity,
    origin: str,
    extra: dict[str, object] | None = None,
    call_evidence: str = "thermochemistry",
) -> ThermoAttempt:
    payload: dict[str, object] = {"reason": detail, "quantity": quantity.value}
    if extra:
        payload.update(extra)
    return ThermoAttempt(
        value=None,
        unit=None,
        authority=Authority.REFUSED,
        notices=(),
        refusal_reason=reason,
        refusal_detail=payload,
        call_evidence=call_evidence,
        coefficient_sources=() if quantity in FUSION_QUANTITIES else None,
    )


def _exclude(
    exclusion: ResidualExclusion,
    *,
    quantity: Quantity,
    origin: str,
) -> ThermoAttempt:
    return ThermoAttempt(
        value=None,
        unit=None,
        authority=Authority.REFUSED,
        notices=(),
        refusal_reason=None,
        refusal_detail={},
        call_evidence=f"definitional-identity:{origin}:{quantity.value}",
        coefficient_sources=(),
        exclusion=exclusion,
    )


def _is_formation_target_species(identity: Identity, species: Species) -> bool:
    """Match a reaction species to its formation target by formula and phase."""

    target = identity.species
    return (
        target is not None
        and species.formula == target.formula
        and phase_token(species) is phase_token(target)
    )


def _reaction_label(reaction) -> str:
    def side(positive: bool) -> str:
        terms = []
        for term in reaction.terms:
            if (term.coefficient > 0) != positive:
                continue
            phase = phase_token(term.species)
            poly = polymorph_token(term.species)
            species = _element_basis_label(
                term.species.formula,
                phase,
                None if poly is None else poly.value,
            )
            coefficient = abs(term.coefficient)
            terms.append(
                species
                if coefficient == 1
                else f"{coefficient} {species}"
            )
        return " + ".join(terms) or "0"

    return f"{side(False)} -> {side(True)}"


def _definitional_reference_species(
    element: str,
    temperature_K: Decimal,
    source_id: str | None,
    product_formula: str | None = None,
) -> Species | None:
    """The source's elemental reference species at this temperature.

    A source declaration may supply its resolver. Its handled flag preserves
    the distinction between a source schedule that cannot resolve an element
    and one that delegates to the JANAF (ref) fallback.
    """

    resolver_rule = SOURCE_DECLARATIONS.get(source_id or "", {}).get(
        "element_reference_resolver"
    )
    if resolver_rule is not None:
        handled, species = resolver_rule.value(
            element, temperature_K, product_formula
        )
        if handled:
            return species
    from simulator.battery.generators.janaf import _element_reference_state
    from simulator.battery.migrate import (
        _COMPILATION_FORMATION_SOURCES,
        _compilation_cited_pressure_Pa,
    )

    pressure_Pa = (
        _compilation_cited_pressure_Pa(source_id)
        if source_id in _COMPILATION_FORMATION_SOURCES
        else None
    )
    reference_state, _count, _locator, _note, _convention = _element_reference_state(
        element, temperature_K, pressure_Pa
    )[:5]
    if not reference_state.is_value:
        return None
    return reference_state.value


def _definitional_identity_exclusion(
    identity: Identity,
    reaction,
    temperature_K: Decimal,
    *,
    source_id: str | None = None,
) -> ResidualExclusion | None:
    """Identify a net-zero elemental formation reaction in its reference species.

    The species comes from that source's element table. Comparison is formula,
    phase, canonical allotrope, and charge. ``Polymorph.REFERENCE`` is replaced
    by ``_janaf_element_reference`` before the compare. An omitted polymorph
    matches the resolved species when formula and phase match. An unresolved
    lookup, including an exact transition where both phases apply, returns
    None. The printed magnitude is not an input.
    """

    target = identity.species
    if target is None:
        return None
    target_phase = phase_token(target)
    from simulator.battery.records import charge_value
    from simulator.battery.composition import parse_species_formula

    composition = parse_species_formula(target.formula)
    if (
        target_phase is None
        or charge_value(target) != 0
        or composition is None
        or len(composition) != 1
        or any(charge_value(term.species) != 0 for term in reaction.terms)
        or sum((term.coefficient for term in reaction.terms), Fraction(0)) != 0
    ):
        return None

    element = composition[0][0]
    reference_species = _definitional_reference_species(
        element, temperature_K, source_id, target.formula
    )
    if reference_species is None:
        return None
    unresolved = object()

    def identity_key(species: Species):
        phase = phase_token(species)
        token = polymorph_token(species)
        poly_state = species.polymorph
        omitted = poly_state is None or (
            isinstance(poly_state, State)
            and poly_state.is_unknown
            and poly_state.rejection_kind
            in {None, PolymorphRejectionKind.OMITTED}
        )
        if token is Polymorph.REFERENCE:
            resolved, _detail = _janaf_element_reference(
                species.formula, temperature_K
            )
            if resolved is None:
                return unresolved
            phase, allotrope = resolved
            return (
                species.formula,
                phase,
                canonical_element_allotrope(species.formula, allotrope),
                charge_value(species),
                False,
            )
        if omitted:
            return (species.formula, phase, None, charge_value(species), True)
        name = None if token is None else token.value
        return (
            species.formula,
            phase,
            canonical_element_allotrope(species.formula, name),
            charge_value(species),
            False,
        )

    reference_key = identity_key(reference_species)
    if reference_key is unresolved or reference_key[1] is None:
        return None
    ref_formula, ref_phase, ref_allotrope, ref_charge, _ref_omitted = reference_key

    def matches(species: Species) -> bool | object:
        key = identity_key(species)
        if key is unresolved:
            return unresolved
        formula, phase, allotrope, charge, omitted = key
        if (
            formula != ref_formula
            or phase is not ref_phase
            or charge != ref_charge
        ):
            return False
        if omitted:
            return True
        return allotrope == ref_allotrope

    compared = [matches(target)]
    compared.extend(matches(term.species) for term in reaction.terms)
    if any(item is unresolved for item in compared) or not all(compared):
        return None
    label = _element_basis_label(ref_formula, ref_phase, ref_allotrope)
    return ResidualExclusion(
        kind=ResidualExclusionKind.DEFINITIONAL_IDENTITY,
        reason=(
            f"{label} is the elemental reference "
            f"state at {temperature_K} K and the formation reaction has zero net extent"
        ),
        reaction=_reaction_label(reaction),
    )


def _point_is_definitional(
    identity: Identity, *, source_id: str | None = None
) -> bool:
    """Whether this point's own formation reaction is a definitional identity.

    Counted once per point, on the same grain as reachable. Engines are not
    asked: a predict= census fans one point out over the whole engine set.
    ``source_id`` selects that source's element schedule inside the predicate.
    """

    quantity = quantity_token(identity)
    if quantity not in FORMATION_QUANTITIES:
        return False
    temperature = identity.temperature_K
    if (
        not isinstance(temperature, State)
        or not temperature.is_value
        or temperature.value is None
    ):
        return False
    temperature_K = as_decimal(temperature.value)
    if temperature_K <= 0:
        return False
    reaction = _explicit_reaction(identity)
    if reaction is None:
        return False
    return (
        _definitional_identity_exclusion(
            identity, reaction, temperature_K, source_id=source_id
        )
        is not None
    )


class _NasaCeaRecordResolution(NamedTuple):
    record: Mapping[str, object] | None
    reason: str
    match_kind: Literal[
        "exact",
        "composition",
        "isomer_mismatch",
        "formula_order",
        "ground_state",
        "ambiguous",
        "none",
    ]
    candidates: tuple[str, ...] = ()
    notice_kind: NoticeKind | None = None
    notice_size: str | None = None
    printed_label: str | None = None
    notice_context: str | None = None


def _nasa_cea_printed_formula(species) -> str:
    from simulator.battery.records import charge_value

    formula = species.formula
    charge = charge_value(species)
    if charge == 1:
        return f"{formula}+"
    if charge == -1:
        return f"{formula}−"
    if charge:
        return f"{formula}^{charge:+d}"
    return formula


@lru_cache(maxsize=128)
def _nasa_cea_janaf_isomer_tables(
    formula: str,
) -> tuple[tuple[str, str, str, Decimal], ...]:
    """JANAF gas conformers and their printed ΔfH298, keyed by formula."""

    from simulator.reference_data import janaf

    manifest = janaf.load_manifest()
    variants: list[tuple[str, str, str, Decimal]] = []
    for entry in manifest.get("entries") or ():
        if not isinstance(entry, Mapping):
            continue
        table_id = str(entry.get("table_id") or "")
        if (
            not table_id
            or str(entry.get("formula_normalised") or "").casefold()
            != formula.casefold()
            or str(entry.get("phase") or "").casefold() != "g"
            or entry.get("charge") not in (0, "0")
        ):
            continue
        document = janaf.load_table_document(janaf.TABLES_DIR / f"{table_id}.yaml")
        table = document.get("table", document)
        index_entry = table.get("index_entry")
        index_entry = index_entry if isinstance(index_entry, Mapping) else {}
        name = str(index_entry.get("name") or "")
        title = str(table.get("title_as_published") or name or formula)
        isomer = re.search(r"\b(cis|trans)\b", f"{name} {title}", re.IGNORECASE)
        if isomer is None:
            continue
        row = next(
            (
                value
                for value in table.get("values") or ()
                if isinstance(value, Mapping)
                and isinstance(value.get("temperature"), Mapping)
                and value["temperature"].get("value") == 298.15
            ),
            None,
        )
        enthalpy = row.get("formation_enthalpy") if isinstance(row, Mapping) else None
        if not isinstance(enthalpy, Mapping) or enthalpy.get("value") is None:
            continue
        variants.append(
            (
                table_id,
                isomer.group(1).casefold(),
                title,
                as_decimal(str(enthalpy["value"])),
            )
        )
    return tuple(variants)


@lru_cache(maxsize=4096)
def _nasa_cea_janaf_source_isomer(
    table_id: str, formula: str
) -> tuple[str, str] | None:
    from simulator.reference_data import janaf

    path = janaf.TABLES_DIR / f"{table_id}.yaml"
    if not path.is_file():
        return None
    document = janaf.load_table_document(path)
    table = document.get("table", document)
    index_entry = table.get("index_entry")
    index_entry = index_entry if isinstance(index_entry, Mapping) else {}
    if str(index_entry.get("formula_normalised") or "").casefold() != formula.casefold():
        return None
    name = str(index_entry.get("name") or "")
    title = str(table.get("title_as_published") or name or table_id)
    match = re.search(r"\b(cis|trans)\b", f"{name} {title}", re.IGNORECASE)
    return None if match is None else (match.group(1).casefold(), title)


def _nasa_cea_record_delta_fh(record: Mapping[str, object]) -> Decimal | None:
    value = record.get("delta_f_H_298_15")
    if not isinstance(value, Mapping) or value.get("value") is None:
        return None
    try:
        return as_decimal(str(value["value"]))
    except (TypeError, ValueError):
        return None


def _nasa_cea_is_hill_formula(formula: str) -> bool:
    from simulator.reference_data.janaf import FORMULA_TOKEN_RE, flatten_subscripts

    label = flatten_subscripts(formula).strip()
    tokens = FORMULA_TOKEN_RE.findall(label)
    if (
        not tokens
        or "".join(element + (count or "") for element, count in tokens) != label
    ):
        return False
    order: list[str] = []
    for element, _count in tokens:
        if not order or order[-1] != element:
            order.append(element)
    elements = set(order)
    expected = (
        (["C"] if "C" in elements else [])
        + (["H"] if "C" in elements and "H" in elements else [])
        + sorted(elements - ({"C", "H"} if "C" in elements else set()))
    )
    return order == expected


def _nasa_cea_formula_atom_order(
    formula: str, allowed_elements: set[str] | None = None
) -> tuple[str, ...] | None:
    from simulator.reference_data.janaf import FORMULA_TOKEN_RE, flatten_subscripts

    label = flatten_subscripts(formula).strip()
    if allowed_elements and label and label.upper() == label:
        atoms: list[str] = []
        cursor = 0
        choices = sorted(allowed_elements, key=lambda symbol: (-len(symbol), symbol))
        while cursor < len(label):
            element = next(
                (
                    symbol
                    for symbol in choices
                    if label[cursor : cursor + len(symbol)].casefold()
                    == symbol.casefold()
                ),
                None,
            )
            if element is None:
                return None
            cursor += len(element)
            digit_start = cursor
            while cursor < len(label) and label[cursor].isdigit():
                cursor += 1
            try:
                multiplicity = int(label[digit_start:cursor] or "1")
            except ValueError:
                return None
            if multiplicity < 1 or multiplicity > 128:
                return None
            atoms.extend((element,) * multiplicity)
        return tuple(atoms)
    tokens = FORMULA_TOKEN_RE.findall(label)
    if (
        not tokens
        or "".join(element + (count or "") for element, count in tokens) != label
    ):
        return None
    atoms: list[str] = []
    for element, count in tokens:
        try:
            multiplicity = int(count or "1")
        except ValueError:
            return None
        if multiplicity < 1 or multiplicity > 128:
            return None
        atoms.extend((element,) * multiplicity)
    return tuple(atoms)


@lru_cache(maxsize=1)
def _nasa_cea_9_record_index():
    from simulator.reference_data.nasa_glenn import load_all_record_documents

    by_formula: dict[str, list[Mapping[str, object]]] = defaultdict(list)
    by_composition: dict[
        tuple[tuple[str, float], ...], list[Mapping[str, object]]
    ] = defaultdict(list)
    by_id: dict[str, Mapping[str, object]] = {}
    for record in load_all_record_documents():
        formula = record.get("formula")
        record_id = record.get("record_id")
        if isinstance(formula, str) and isinstance(record_id, str):
            by_formula[formula].append(record)
            by_id[record_id] = record
        raw_composition = record.get("composition")
        if isinstance(raw_composition, Sequence) and not isinstance(
            raw_composition, (str, bytes)
        ):
            counts: dict[str, float] = defaultdict(float)
            for item in raw_composition:
                if not isinstance(item, Mapping):
                    continue
                element = item.get("element")
                count = item.get("count")
                if (
                    isinstance(element, str)
                    and isinstance(count, (int, float))
                    and math.isfinite(float(count))
                    and float(count) != 0.0
                ):
                    counts[element] += float(count)
            composition = tuple(sorted(counts.items()))
            if composition:
                by_composition[composition].append(record)
    return (
        {formula: tuple(records) for formula, records in by_formula.items()},
        by_id,
        {composition: tuple(records) for composition, records in by_composition.items()},
    )


def _nasa_cea_phase_alternatives(
    species: Species, temperature_K: Decimal
) -> tuple[_ThermoPhaseAlternative, ...]:
    by_formula, _by_id, _by_composition = _nasa_cea_9_record_index()
    alternatives: list[_ThermoPhaseAlternative] = []
    for record in by_formula.get(species.formula, ()):
        phase = _nasa_cea_record_phase(record)
        intervals = tuple(
            (as_decimal(interval["T_min_K"]["value"]), as_decimal(interval["T_max_K"]["value"]))
            for interval in record.get("intervals", ())
            if isinstance(interval, Mapping)
            and isinstance(interval.get("T_min_K"), Mapping)
            and isinstance(interval.get("T_max_K"), Mapping)
            and interval["T_min_K"].get("value") is not None
            and interval["T_max_K"].get("value") is not None
        )
        covering = tuple(
            (low, high)
            for low, high in intervals
            if low <= temperature_K <= high and low < high
        )
        if not covering:
            continue
        try:
            record_id = str(record["record_id"])
            polynomial = _nasa_cea_9_polynomial(record_id)
            state, _outside = _nasa_cea_9_state(polynomial, temperature_K)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        # The engine supplies G° at its standard pressure; the phase owner
        # compares that value for this same formula unit.
        gibbs = as_decimal(str(state.g_J_per_mol))
        alternatives.append(
            _ThermoPhaseAlternative(
                phase,
                gibbs,
                record_id,
                min(low for low, _high in covering),
                as_decimal(str(state.s_J_per_mol_K)),
            )
        )
    return tuple(alternatives)


def _nasa_cea_record_phase(record: Mapping[str, object]) -> Phase:
    """NASA CEA has gas and liquid records; every other record is condensed."""

    phase_text = str(record.get("phase", "")).strip().casefold()
    if phase_text in {"g", "gas"}:
        return Phase.G
    if phase_text in {"l", "liquid"}:
        return Phase.L
    return Phase.CR


def _nasa_cea_9_record_for_species(
    species,
    temperature_K: Decimal | None = None,
    *,
    source_table_id: str | None = None,
    phase_override: Phase | None = None,
    record_override_id: str | None = None,
) -> _NasaCeaRecordResolution:
    from simulator.battery.composition import parse_species_formula
    from simulator.battery.records import charge_value
    from simulator.reference_data.janaf import FORMULA_TOKEN_RE, flatten_subscripts

    by_formula, _by_id, by_composition = _nasa_cea_9_record_index()
    formula = species.formula
    phase = phase_override or phase_token(species)
    polymorph = polymorph_token(species)
    printed_crystal_label = None
    if phase is Phase.G:
        phase_labels = {"g", "gas"}
    elif phase is Phase.L:
        phase_labels = {"l", "liquid"}
    elif phase is Phase.CR:
        allotropes = {
            "alpha": "a",
            "beta": "b",
            "gamma": "c",
            "delta": "d",
            "graphite": "gr",
        }
        if polymorph is not None and polymorph is not Polymorph.REFERENCE:
            printed_crystal_label = allotropes.get(
                polymorph.value.casefold(), polymorph.value.casefold()
            )
            phase_labels = {printed_crystal_label}
        else:
            phase_labels = {"cr"}
    else:
        phase_labels = set()
    if not phase_labels:
        return _NasaCeaRecordResolution(
            None, "nasa-cea-phase-not-covered", "none"
        )

    exact_records = by_formula.get(formula, ())
    exact_matches = tuple(
        record
        for record in exact_records
        if str(record.get("phase", "")).strip().casefold() in phase_labels
        and (
            record_override_id is None
            or str(record.get("record_id")) == record_override_id
        )
    )

    def candidate_names(
        records: Sequence[Mapping[str, object]],
    ) -> tuple[str, ...]:
        return tuple(
            f"{record.get('name_as_published') or record.get('formula')} "
            f"({record.get('formula')}; {record.get('record_id')})"
            for record in records
        )

    if phase is Phase.CR and temperature_K is not None:
        temperature = float(temperature_K)
        if math.isfinite(temperature) and temperature > 0:
            crystal_records = tuple(
                record
                for record in exact_records
                if _nasa_cea_record_phase(record) is Phase.CR
                and (
                    record_override_id is None
                    or str(record.get("record_id")) == record_override_id
                )
            )

            def usable_ranges(record: Mapping[str, object]):
                return tuple(
                    (low, high)
                    for interval in record.get("intervals", ())
                    if (low := float(interval["T_min_K"]["value"]))
                    < (high := float(interval["T_max_K"]["value"]))
                )

            covering = tuple(
                record
                for record in crystal_records
                if any(
                    low <= temperature <= high
                    for low, high in usable_ranges(record)
                )
            )
            if covering:
                choices = covering
                if printed_crystal_label is not None:
                    printed = tuple(
                        record
                        for record in choices
                        if str(record.get("phase", "")).strip().casefold()
                        == printed_crystal_label
                    )
                    if printed:
                        choices = printed
                starts_here = tuple(
                    record
                    for record in choices
                    if any(
                        temperature == low
                        for low, _high in usable_ranges(record)
                    )
                )
                if len(starts_here) == 1:
                    choices = starts_here
                if len(choices) == 1:
                    selected = choices[0]
                    selected_phase = str(selected.get("phase", "")).strip().casefold()
                    if (
                        printed_crystal_label is not None
                        and selected_phase != printed_crystal_label
                    ):
                        return _NasaCeaRecordResolution(
                            selected,
                            "",
                            "isomer_mismatch",
                            candidate_names(covering),
                            NoticeKind.ISOMER_MISMATCH,
                            "unsized",
                            polymorph.value,
                            (
                                f"printed allotrope={polymorph.value}; "
                                f"selected CEA phase={selected_phase}; "
                                f"record_id={selected.get('record_id')}"
                            ),
                        )
                    return _NasaCeaRecordResolution(selected, "", "exact")
                return _NasaCeaRecordResolution(
                    None,
                    "nasa-cea-phase-ambiguous",
                    "ambiguous",
                    candidate_names(choices),
                )

            def distance(record: Mapping[str, object]) -> float:
                ranges = usable_ranges(record)
                if not ranges:
                    return math.inf
                return min(
                    0.0
                    if low <= temperature <= high
                    else min(abs(temperature - low), abs(temperature - high))
                    for low, high in ranges
                )

            if crystal_records:
                nearest_distance = min(distance(record) for record in crystal_records)
                nearest = tuple(
                    record
                    for record in crystal_records
                    if distance(record) == nearest_distance
                )
                if len(nearest) > 1 and printed_crystal_label is not None:
                    printed = tuple(
                        record
                        for record in nearest
                        if str(record.get("phase", "")).strip().casefold()
                        == printed_crystal_label
                    )
                    if printed:
                        nearest = printed
                if len(nearest) > 1:
                    return _NasaCeaRecordResolution(
                        None,
                        "nasa-cea-phase-ambiguous",
                        "ambiguous",
                        candidate_names(nearest),
                    )
                selected = nearest[0]
                selected_phase = str(selected.get("phase", "")).strip().casefold()
                if (
                    printed_crystal_label is not None
                    and selected_phase != printed_crystal_label
                ):
                    return _NasaCeaRecordResolution(
                        selected,
                        "",
                        "isomer_mismatch",
                        candidate_names(crystal_records),
                        NoticeKind.ISOMER_MISMATCH,
                        "unsized",
                        polymorph.value,
                        (
                            f"printed allotrope={polymorph.value}; "
                            f"selected CEA phase={selected_phase}; "
                            f"record_id={selected.get('record_id')}"
                        ),
                    )
                return _NasaCeaRecordResolution(selected, "", "exact")

    label = flatten_subscripts(formula).strip()
    structural_prefix = re.match(r"(?i)^(cis|trans)[-\s]+(.+)$", label)
    target_formula = structural_prefix.group(2) if structural_prefix else formula
    tokens = FORMULA_TOKEN_RE.findall(flatten_subscripts(target_formula).strip())
    rebuilt = "".join(element + (count or "") for element, count in tokens)
    symbols = [element for element, _count in tokens]
    structural_palindrome = (
        bool(tokens)
        and rebuilt == flatten_subscripts(target_formula).strip()
        and len(tokens) >= 4
        and len(set(symbols)) > 1
        and all(not count for _element, count in tokens)
        and symbols == list(reversed(symbols))
    )

    target_composition = None
    if phase is Phase.G:
        parsed = parse_species_formula(target_formula)
        charge = charge_value(species)
        if parsed is not None and charge is not None:
            counts = dict(parsed)
            if charge:
                counts["E"] = float(-charge)
            target_composition = tuple(
                sorted((element, count) for element, count in counts.items() if count)
            )
    composition_matches = (
        tuple(
            record
            for record in by_composition.get(target_composition, ())
            if str(record.get("phase", "")).strip().casefold() in {"g", "gas"}
        )
        if target_composition is not None and phase is Phase.G
        else ()
    )

    source_isomer = (
        structural_prefix.group(1).casefold()
        if structural_prefix
        else None
    )
    source_printed_label = _nasa_cea_printed_formula(species)
    janaf_variants: tuple[tuple[str, str, str, Decimal], ...] = ()
    source_variant_label = (
        _nasa_cea_janaf_source_isomer(source_table_id, target_formula)
        if source_table_id is not None
        else None
    )
    if source_variant_label is not None:
        source_isomer, source_printed_label = source_variant_label
    if phase is Phase.G and target_composition is not None and (
        source_isomer or structural_palindrome
    ):
        janaf_variants = _nasa_cea_janaf_isomer_tables(target_formula)

    def resolution_with_notice(
        record: Mapping[str, object],
        match_kind: Literal[
            "composition", "isomer_mismatch", "formula_order", "ground_state"
        ],
        notice_kind: NoticeKind,
        records: Sequence[Mapping[str, object]],
        *,
        size: str,
        context: str | None = None,
    ) -> _NasaCeaRecordResolution:
        return _NasaCeaRecordResolution(
            record,
            "",
            match_kind,
            candidate_names(records),
            notice_kind,
            size,
            source_printed_label,
            context,
        )

    def candidate_spread(records: Sequence[Mapping[str, object]]) -> str:
        values = [
            value
            for record in records
            if (value := _nasa_cea_record_delta_fh(record)) is not None
        ]
        return (
            f"{max(values) - min(values)} J/mol"
            if len(values) == len(records) and len(values) > 1
            else "unsized"
        )

    def record_composition(
        record: Mapping[str, object],
    ) -> tuple[tuple[str, float], ...]:
        counts: dict[str, float] = defaultdict(float)
        for slot in record.get("composition") or ():
            if not isinstance(slot, Mapping):
                continue
            element = slot.get("element")
            count = slot.get("count")
            if isinstance(element, str) and isinstance(count, (int, float)):
                counts[element] += float(count)
        return tuple(sorted(counts.items()))

    def table_spread_context() -> str | None:
        values = [variant[3] * Decimal(1000) for variant in janaf_variants]
        if len(values) < 2:
            return None
        return f"JANAF-printed ΔfH298 gap={max(values) - min(values)} J/mol"

    # An exact formula is definitive when no other gas record shares its
    # composition. Where it is one of several isomers, keep resolving below so
    # the chosen record carries the required identity flag.
    if exact_matches and len(composition_matches) <= 1:
        if len(exact_matches) > 1 and phase is Phase.G:
            compositions = {record_composition(record) for record in exact_matches}
            if len(compositions) == 1:
                if source_isomer and len(janaf_variants) > 1:
                    source_variant = next(
                        (
                            variant
                            for variant in janaf_variants
                            if variant[0] == source_table_id
                            or variant[1] == source_isomer
                        ),
                        None,
                    )
                    if source_variant is not None:
                        selected = min(
                            exact_matches,
                            key=lambda record: (
                                _nasa_cea_record_delta_fh(record) is None,
                                abs(
                                    (_nasa_cea_record_delta_fh(record) or Decimal(0))
                                    - source_variant[3] * Decimal(1000)
                                ),
                            ),
                        )
                        return resolution_with_notice(
                            selected,
                            "composition",
                            NoticeKind.SPECIES_IDENTIFIED_BY_COMPOSITION,
                            exact_matches,
                            size=candidate_spread(exact_matches),
                        )
                composition = next(iter(compositions))
                elements = {
                    element for element, _count in composition if element != "E"
                }
                target_order = _nasa_cea_formula_atom_order(
                    target_formula, elements
                )
                formula_matches = tuple(
                    record
                    for record in exact_matches
                    if _nasa_cea_formula_atom_order(
                        str(record.get("name_as_published") or ""), elements
                    )
                    == target_order
                    and target_order is not None
                )
                if (
                    not _nasa_cea_is_hill_formula(target_formula)
                    and len(formula_matches) == 1
                ):
                    return resolution_with_notice(
                        formula_matches[0],
                        "formula_order",
                        NoticeKind.ISOMER_SELECTED_BY_FORMULA_ORDER,
                        exact_matches,
                        size=candidate_spread(exact_matches),
                    )
                selected = min(
                    exact_matches,
                    key=lambda record: (
                        _nasa_cea_record_delta_fh(record) is None,
                        _nasa_cea_record_delta_fh(record)
                        if _nasa_cea_record_delta_fh(record) is not None
                        else Decimal("Infinity"),
                        str(record.get("record_id") or ""),
                    ),
                )
                return resolution_with_notice(
                    selected,
                    "ground_state",
                    NoticeKind.ISOMER_DEFAULT_GROUND_STATE,
                    exact_matches,
                    size=candidate_spread(exact_matches),
                )
            return _NasaCeaRecordResolution(
                None,
                "nasa-cea-charge-ambiguous",
                "ambiguous",
                candidate_names(exact_matches),
            )
        if len(exact_matches) > 1:
            return _NasaCeaRecordResolution(
                None,
                "nasa-cea-phase-ambiguous",
                "ambiguous",
                candidate_names(exact_matches),
            )
        record = exact_matches[0]
        if record.get("phase_ordinal") is not None:
            return _NasaCeaRecordResolution(
                None, "nasa-cea-phase-ordinal-unresolved", "none"
            )
        return _NasaCeaRecordResolution(record, "", "exact")

    if phase is Phase.G and composition_matches:
        # A source-labelled cis/trans pair can be compared to the one CEA
        # record using its 298.15 K formation enthalpy. CEA's unlabeled record
        # represents the nearer JANAF conformer.
        if len(composition_matches) > 1 and source_isomer and len(janaf_variants) > 1:
            source_variant = next(
                (
                    variant
                    for variant in janaf_variants
                    if variant[0] == source_table_id
                    or variant[1] == source_isomer
                ),
                None,
            )
            if source_variant is not None:
                same_isomer_record = min(
                    composition_matches,
                    key=lambda record: (
                        _nasa_cea_record_delta_fh(record) is None,
                        abs(
                            (_nasa_cea_record_delta_fh(record) or Decimal(0))
                            - source_variant[3] * Decimal(1000)
                        ),
                    ),
                )
                return resolution_with_notice(
                    same_isomer_record,
                    "composition",
                    NoticeKind.SPECIES_IDENTIFIED_BY_COMPOSITION,
                    composition_matches,
                    size=candidate_spread(composition_matches),
                )
        if len(composition_matches) == 1 and source_isomer and len(janaf_variants) > 1:
            record = composition_matches[0]
            cea_hf = _nasa_cea_record_delta_fh(record)
            if cea_hf is not None:
                cea_variant = min(
                    janaf_variants,
                    key=lambda variant: abs(cea_hf - variant[3] * Decimal(1000)),
                )
                if cea_variant[1] != source_isomer:
                    return resolution_with_notice(
                        record,
                        "isomer_mismatch",
                        NoticeKind.ISOMER_MISMATCH,
                        composition_matches,
                        size="unsized",
                        context=table_spread_context(),
                    )
                return resolution_with_notice(
                    record,
                    "composition",
                    NoticeKind.SPECIES_IDENTIFIED_BY_COMPOSITION,
                    composition_matches,
                    size="unsized",
                )

        if len(composition_matches) == 1:
            record = composition_matches[0]
            if structural_prefix or structural_palindrome:
                return resolution_with_notice(
                    record,
                    "ground_state",
                    NoticeKind.ISOMER_DEFAULT_GROUND_STATE,
                    composition_matches,
                    size="unsized",
                    context=table_spread_context(),
                )
            return resolution_with_notice(
                record,
                "composition",
                NoticeKind.SPECIES_IDENTIFIED_BY_COMPOSITION,
                composition_matches,
                size="unsized",
            )

        non_hill = not _nasa_cea_is_hill_formula(target_formula)
        target_elements = {
            element for element, _count in target_composition if element != "E"
        }
        target_order = _nasa_cea_formula_atom_order(
            target_formula, target_elements
        )
        formula_matches = tuple(
            record
            for record in composition_matches
            if _nasa_cea_formula_atom_order(
                str(record.get("name_as_published") or ""), target_elements
            )
            == target_order
            and target_order is not None
        )
        if non_hill and len(formula_matches) == 1:
            record = formula_matches[0]
            return resolution_with_notice(
                record,
                "formula_order",
                NoticeKind.ISOMER_SELECTED_BY_FORMULA_ORDER,
                composition_matches,
                size=candidate_spread(composition_matches),
            )
        record = min(
            composition_matches,
            key=lambda candidate: (
                _nasa_cea_record_delta_fh(candidate) is None,
                _nasa_cea_record_delta_fh(candidate)
                if _nasa_cea_record_delta_fh(candidate) is not None
                else Decimal("Infinity"),
                str(candidate.get("record_id") or ""),
            ),
        )
        return resolution_with_notice(
            record,
            "ground_state",
            NoticeKind.ISOMER_DEFAULT_GROUND_STATE,
            composition_matches,
            size=candidate_spread(composition_matches),
        )

    if exact_matches:
        if len(exact_matches) > 1:
            return _NasaCeaRecordResolution(
                None,
                "nasa-cea-phase-ambiguous",
                "ambiguous",
                candidate_names(exact_matches),
            )
        record = exact_matches[0]
        if record.get("phase_ordinal") is not None:
            return _NasaCeaRecordResolution(
                None, "nasa-cea-phase-ordinal-unresolved", "none"
            )
        return _NasaCeaRecordResolution(record, "", "exact")

    if not exact_records:
        return _NasaCeaRecordResolution(
            None, "nasa-cea-formula-not-covered", "none"
        )
    return _NasaCeaRecordResolution(None, "nasa-cea-phase-not-covered", "none")


@lru_cache(maxsize=512)
def _nasa_cea_9_polynomial(record_id: str):
    from simulator.vapour_rail.catalog import (
        CatalogCompileError,
        _polynomial_from_thermo_record,
    )
    from simulator.vapour_rail.nasa_cea import NASA9_DEFAULT_EXPONENTS

    _by_formula, by_id, _by_composition = _nasa_cea_9_record_index()
    record = by_id[record_id]
    phase = str(record["phase"]).strip().casefold()
    standard_state = {
        "g": "gas",
        "gas": "gas",
        "l": "condensed_liquid",
        "liquid": "condensed_liquid",
    }.get(phase, "condensed_solid")
    segments: list[dict[str, object]] = []
    for interval in record["intervals"]:
        lower = float(interval["T_min_K"]["value"])
        upper = float(interval["T_max_K"]["value"])
        if lower >= upper:
            continue
        exponents = tuple(
            float(item["value"]) for item in interval["exponents"][:7]
        )
        if exponents != NASA9_DEFAULT_EXPONENTS:
            raise CatalogCompileError(
                f"{record_id}: unsupported NASA-9 exponent sequence {exponents!r}"
            )
        segments.append(
            {
                "T_min_K": lower,
                "T_max_K": upper,
                "a_coefficients": [
                    item["value"] for item in interval["a_coefficients"]
                ],
                "b1": interval["b1"]["value"],
                "b2": interval["b2"]["value"],
            }
        )
    if not segments:
        published_bounds = ", ".join(
            f"[{interval['T_min_K']['value']}, {interval['T_max_K']['value']}] K"
            for interval in record["intervals"]
        )
        raise CatalogCompileError(
            f"{record_id}: no usable NASA-9 interval; published bounds: "
            f"{published_bounds or 'none'}"
        )
    payload = {
        "formula": record["formula"],
        "standard_state": standard_state,
        "segments": segments,
        "delta_f_H_298_15_J_per_mol": record["delta_f_H_298_15"]["value"],
        "citation": record["citation_as_published"],
        "source_ref_code": record["source_ref_code"],
        "reference_pressure_Pa": PA_PER_BAR,
    }
    polynomial = _polynomial_from_thermo_record(
        name=record_id,
        family="nasa_cea_9",
        record=payload,
    )
    return polynomial


def _nasa_cea_9_state(polynomial, temperature_K: Decimal):
    from simulator.vapour_rail.nasa_cea import ThermoState

    temperature = float(temperature_K)
    outside = not (
        polynomial.T_min_K <= temperature <= polynomial.T_max_K
    )
    if not outside:
        return polynomial.evaluate(temperature), False
    segment = (
        polynomial.segments[0]
        if temperature < polynomial.T_min_K
        else polynomial.segments[-1]
    )
    return ThermoState(temperature, *segment.evaluate_ratios(temperature)), True


def _nasa_cea_9_attempt_success(
    quantity: Quantity,
    value: Decimal,
    *,
    origin: str,
    call_evidence: str,
    polynomials: Sequence[object],
    extrapolated: bool,
    resolutions: Sequence[_NasaCeaRecordResolution] = (),
) -> ThermoAttempt:
    authority = Authority.EXTRAPOLATED if extrapolated else Authority.BRIDGE
    notices: tuple[Notice, ...] = tuple(
        Notice(
            kind=resolution.notice_kind or NoticeKind.SPECIES_IDENTIFIED_BY_COMPOSITION,
            affected_quantities=(quantity,),
            reason=(
                f"printed_string={(resolution.printed_label or resolution.record.get('formula'))!r}; "
                f"CEA record={resolution.record.get('name_as_published') or resolution.record.get('formula')!r} "
                f"({resolution.record.get('formula')}; {resolution.record.get('record_id')}); "
                f"candidates={list(resolution.candidates)!r}; "
                f"size={resolution.notice_size or 'unsized'}"
                + (
                    f"; {resolution.notice_context}"
                    if resolution.notice_context
                    else ""
                )
            ),
            origin=origin,
        )
        for resolution in resolutions
        if resolution.notice_kind is not None and resolution.record is not None
    )
    _by_formula, records_by_id, _by_composition = _nasa_cea_9_record_index()
    skipped_intervals = []
    for polynomial in polynomials:
        record = records_by_id.get(polynomial.name)
        if record is None:
            continue
        for interval in record["intervals"]:
            lower = float(interval["T_min_K"]["value"])
            upper = float(interval["T_max_K"]["value"])
            if lower >= upper:
                skipped_intervals.append(
                    (polynomial.name, record.get("name_as_published"), lower, upper)
                )
    notices += tuple(
        Notice(
            kind=NoticeKind.ENGINE_MODEL_CAVEAT,
            affected_quantities=(quantity,),
            reason=(
                f"NASA CEA record {record_id} ({name}) skipped unusable interval "
                f"[{lower}, {upper}] K"
            ),
            origin=origin,
        )
        for record_id, name, lower, upper in dict.fromkeys(skipped_intervals)
    )
    if extrapolated:
        band = "; ".join(
            f"{polynomial.name} [{polynomial.T_min_K}, "
            f"{polynomial.T_max_K}] K"
            for polynomial in polynomials
        )
        notices += (
            Notice(
                kind=NoticeKind.OUT_OF_CERTIFIED_BAND,
                affected_quantities=(quantity,),
                reason="nasa_cea_9_temperature_extrapolated",
                origin=origin,
                band=band,
                authority=Authority.EXTRAPOLATED,
            ),
        )
    return ThermoAttempt(
        value=value,
        unit=QUANTITY_UNITS[quantity],
        authority=authority,
        notices=notices,
        refusal_reason=None,
        refusal_detail={},
        call_evidence=call_evidence,
        coefficient_sources=("nasa-glenn",),
    )


def _nasa_cea_9_attempt(
    identity: Identity,
    quantity: Quantity,
    temperature_K: Decimal,
    *,
    origin: str,
    source_table_id: str | None = None,
    source_phase_table_id: str | None = None,
) -> ThermoAttempt:
    from simulator.vapour_rail.nasa_cea import (
        reaction_equilibrium_constant,
    )

    if identity.species is None:
        return _refuse(
            RefusalReason.IDENTITY_UNKNOWN,
            "nasa-cea-species-unknown",
            quantity=quantity,
            origin=origin,
        )
    if quantity is Quantity.P_SAT:
        from simulator.battery.score import stated_pure_substance_reservoir

        reservoir_basis = stated_pure_substance_reservoir(identity)
        reservoir = identity.reservoir
        if (
            reservoir_basis is None
            or not isinstance(reservoir, State)
            or not reservoir.is_value
            or reservoir.value is None
        ):
            return _refuse(
                RefusalReason.IDENTITY_INCOMPLETE,
                "nasa-cea-pure-reservoir-not-stated",
                quantity=quantity,
                origin=origin,
            )
        gas_resolution = _nasa_cea_9_record_for_species(
            identity.species,
            temperature_K,
            source_table_id=source_table_id,
        )
        condensed_resolution = _nasa_cea_9_record_for_species(
            reservoir.value, temperature_K
        )
        gas_record = gas_resolution.record
        condensed_record = condensed_resolution.record
        if gas_record is None or condensed_record is None:
            resolution = (
                gas_resolution if gas_record is None else condensed_resolution
            )
            extra: dict[str, object] = {"formula": identity.species.formula}
            if resolution.candidates:
                extra["candidates"] = list(resolution.candidates)
            return _refuse(
                RefusalReason.UNSUPPORTED,
                resolution.reason,
                quantity=quantity,
                origin=origin,
                extra=extra,
            )
        try:
            gas_poly = _nasa_cea_9_polynomial(str(gas_record["record_id"]))
            condensed_poly = _nasa_cea_9_polynomial(
                str(condensed_record["record_id"])
            )
            gas_state, gas_outside = _nasa_cea_9_state(
                gas_poly, temperature_K
            )
            condensed_state, condensed_outside = _nasa_cea_9_state(
                condensed_poly, temperature_K
            )
            if gas_outside or condensed_outside:
                pressure_ratio = reaction_equilibrium_constant(
                    ((1.0, gas_state), (-1.0, condensed_state)),
                    T_K=float(temperature_K),
                )
            else:
                pressure_ratio = gas_poly.pure_psat_over_Pstd(
                    condensed_poly, float(temperature_K)
                )
            if not math.isfinite(pressure_ratio) or pressure_ratio <= 0:
                raise ValueError("NASA-9 pure vaporization ratio is outside float range")
            pressure = as_decimal(str(pressure_ratio)) * as_decimal(
                str(gas_poly.reference_pressure_Pa)
            )
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            return _refuse(
                RefusalReason.ATTEMPTED_UNAVAILABLE,
                "nasa-cea-psat-evaluation-unavailable",
                quantity=quantity,
                origin=origin,
                extra={"detail": str(exc)},
            )
        return _nasa_cea_9_attempt_success(
            quantity,
            pressure,
            origin=origin,
            call_evidence=(
                f"nasa-cea-9:pure-psat:{identity.species.formula}:"
                f"{gas_record['record_id']}+{condensed_record['record_id']}:"
                f"T={temperature_K}"
            ),
            polynomials=(gas_poly, condensed_poly),
            extrapolated=gas_outside or condensed_outside,
            resolutions=(gas_resolution, condensed_resolution),
        )

    if quantity in {Quantity.CP, Quantity.S, Quantity.H_MINUS_H298}:
        per = _per_basis(identity)
        if per is not PerBasis.MOL_SPECIES:
            return _refuse(
                RefusalReason.UNSUPPORTED,
                "nasa-cea-pure-thermo-requires-mol-species",
                quantity=quantity,
                origin=origin,
                extra={"per": None if per is None else per.value},
            )
        reference_temperature = temperature_K
        declared_anchor = ""
        if quantity is Quantity.H_MINUS_H298:
            accepted = _accepted_enthalpy_anchor(
                identity, engine=Engine.NASA_CEA_9, quantity=quantity, origin=origin
            )
            if isinstance(accepted, ThermoAttempt):
                return accepted
            reference_temperature, declared_anchor = accepted
        phase_alternatives = (
            _nasa_cea_phase_alternatives(identity.species, temperature_K)
            if phase_token(identity.species) is None
            else ()
        )
        phase_resolution = _resolve_symbol(
            Engine.NASA_CEA_9,
            identity,
            origin=origin,
            source_table_id=source_phase_table_id,
            temperature_K=temperature_K,
            alternatives=phase_alternatives,
        )
        if phase_resolution.phase is None:
            return _refuse(
                RefusalReason.UNSUPPORTED,
                "phase_unknown",
                quantity=quantity,
                origin=origin,
                extra={"engine": Engine.NASA_CEA_9.value},
            )
        resolution = _nasa_cea_9_record_for_species(
            identity.species,
            temperature_K,
            source_table_id=source_table_id,
            phase_override=phase_resolution.phase,
            record_override_id=phase_resolution.symbol,
        )
        record = resolution.record
        if record is None:
            extra: dict[str, object] = {"formula": identity.species.formula}
            if resolution.candidates:
                extra["candidates"] = list(resolution.candidates)
            return _refuse(
                RefusalReason.UNSUPPORTED,
                resolution.reason,
                quantity=quantity,
                origin=origin,
                extra=extra,
            )
        gas_entropy_pressure: Decimal | None = None
        assumed_gas_entropy_pressure = False
        if quantity is Quantity.S and phase_resolution.phase is Phase.G:
            pressure_state = identity.standard_pressure_Pa
            if pressure_state is None or pressure_state.is_unknown:
                gas_entropy_pressure = (
                    assumed_gas_entropy_standard_pressure_Pa(identity)
                )
                if gas_entropy_pressure is None:
                    return _refuse(
                        RefusalReason.IDENTITY_UNKNOWN,
                        "nasa-cea-gas-entropy-pressure-missing",
                        quantity=quantity,
                        origin=origin,
                    )
                assumed_gas_entropy_pressure = True
            elif not pressure_state.is_value:
                return _refuse(
                    RefusalReason.IDENTITY_UNKNOWN,
                    "nasa-cea-gas-entropy-pressure-missing",
                    quantity=quantity,
                    origin=origin,
                )
            else:
                try:
                    gas_entropy_pressure = as_decimal(pressure_state.value)
                except (TypeError, ValueError):
                    gas_entropy_pressure = Decimal("NaN")
            if not gas_entropy_pressure.is_finite() or gas_entropy_pressure <= 0:
                return _refuse(
                    RefusalReason.IDENTITY_UNKNOWN,
                    "nasa-cea-gas-entropy-pressure-not-positive",
                    quantity=quantity,
                    origin=origin,
                )
        try:
            polynomial = _nasa_cea_9_polynomial(str(record["record_id"]))
            state, outside = _nasa_cea_9_state(polynomial, temperature_K)
            if quantity is Quantity.CP:
                value = as_decimal(str(state.cp_J_per_mol_K))
            elif quantity is Quantity.S:
                value = as_decimal(str(state.s_J_per_mol_K))
                if gas_entropy_pressure is not None:
                    # The NASA gas polynomial gives S(T, p0), p0 = 100000 Pa.
                    # S(T,p) = S(T,p0) - R ln(p/p0): zero shift at p0 and
                    # about +95.7 J/mol/K at 1 Pa. Use the identity owner.
                    value += ideal_gas_entropy_pressure_shift_J_per_mol_K(
                        PA_PER_BAR_DEC, gas_entropy_pressure
                    )
            else:
                anchor_state, anchor_outside = _nasa_cea_9_state(
                    polynomial, reference_temperature
                )
                value = as_decimal(
                    str((state.h_J_per_mol - anchor_state.h_J_per_mol) / 1000.0)
                )
                outside = outside or anchor_outside
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            return _refuse(
                RefusalReason.ATTEMPTED_UNAVAILABLE,
                "nasa-cea-thermo-evaluation-unavailable",
                quantity=quantity,
                origin=origin,
                extra={"detail": str(exc)},
            )
        evidence = (
            f"nasa-cea-9:{record['record_id']}:{quantity.value}:T={temperature_K}"
        )
        if declared_anchor:
            evidence += f":anchor={declared_anchor}"
        attempt = _nasa_cea_9_attempt_success(
            quantity,
            value,
            origin=origin,
            call_evidence=evidence,
            polynomials=(polynomial,),
            extrapolated=outside,
            resolutions=(resolution,),
        )
        attempt = replace(attempt, _phase_resolution=phase_resolution)
        phase_notice = _phase_default_notice(
            phase_resolution, quantity, origin=origin
        )
        if phase_notice is not None:
            attempt = replace(attempt, notices=attempt.notices + (phase_notice,))
        if assumed_gas_entropy_pressure:
            # Premise: the model uses 1 bar, while the older standard
            # atmosphere is 1.01325 bar. For an ideal gas,
            # S(1 bar)-S(1 atm) = R ln(1.01325) = 0.1094 J/(mol K).
            # R contributes J/(mol K) and the logarithm is dimensionless;
            # about 0.1 J/(mol K) is the expected small sanity-check shift.
            pressure_notice = Notice(
                kind=NoticeKind.OUT_OF_CERTIFIED_BAND,
                affected_quantities=(quantity,),
                reason=(
                    "standard-pressure-assumed: declared=unknown; pressure_Pa=100000; "
                    "basis=IUPAC_1982_1_bar; "
                    "1_atm_vs_1_bar_entropy_difference_J_per_mol_K=0.1094"
                ),
                origin=origin,
                band="1 bar assumed; 0.1094 J/(mol K) vs 1 atm",
                authority=Authority.BRIDGE,
                original=Decimal("0.1094"),
            )
            attempt = replace(attempt, notices=attempt.notices + (pressure_notice,))
        return attempt

    if quantity in {Quantity.DELTA_FH, Quantity.DELTA_FG, Quantity.LOG10_KF}:
        reaction = _explicit_reaction(identity)
        per = _per_basis(identity)
        if reaction is None:
            return _refuse(
                RefusalReason.IDENTITY_INCOMPLETE,
                "nasa-cea-formation-reaction-unknown",
                quantity=quantity,
                origin=origin,
            )
        if per not in {PerBasis.MOL_SPECIES, PerBasis.MOL_O2}:
            return _refuse(
                RefusalReason.UNSUPPORTED,
                "nasa-cea-formation-per-basis-unsupported",
                quantity=quantity,
                origin=origin,
                extra={"per": None if per is None else per.value},
            )
        if quantity is Quantity.LOG10_KF and per is not PerBasis.MOL_SPECIES:
            return _refuse(
                RefusalReason.UNSUPPORTED,
                "nasa-cea-log10-kf-requires-mol-species-basis",
                quantity=quantity,
                origin=origin,
                extra={"per": per.value},
            )
        target_coefficient = sum(
            (
                term.coefficient
                for term in reaction.terms
                if _is_formation_target_species(identity, term.species)
            ),
            Fraction(0),
        )
        if target_coefficient <= 0 or any(
            term.coefficient > 0
            and not _is_formation_target_species(identity, term.species)
            for term in reaction.terms
        ):
            return _refuse(
                RefusalReason.IDENTITY_MISMATCH,
                "nasa-cea-formation-reaction-target-not-single-product",
                quantity=quantity,
                origin=origin,
            )
        phase_alternatives = (
            _nasa_cea_phase_alternatives(identity.species, temperature_K)
            if phase_token(identity.species) is None
            else ()
        )
        phase_resolution = _resolve_symbol(
            Engine.NASA_CEA_9,
            identity,
            origin=origin,
            source_table_id=source_phase_table_id,
            temperature_K=temperature_K,
            alternatives=phase_alternatives,
        )
        if phase_resolution.phase is None:
            return _refuse(
                RefusalReason.UNSUPPORTED,
                "phase_unknown",
                quantity=quantity,
                origin=origin,
                extra={"engine": Engine.NASA_CEA_9.value},
            )
        try:
            from simulator.battery.identity import (
                rescale_energy_per_basis,
            )

            term_states = []
            polynomials = []
            resolutions: list[_NasaCeaRecordResolution] = []
            extrapolated = False
            for term in reaction.terms:
                resolution = _nasa_cea_9_record_for_species(
                    term.species,
                    temperature_K,
                    source_table_id=(
                        source_table_id
                        if term.species.formula == identity.species.formula
                        else None
                    ),
                    phase_override=(
                        phase_resolution.phase
                        if _is_formation_target_species(identity, term.species)
                        else None
                    ),
                    record_override_id=(
                        phase_resolution.symbol
                        if _is_formation_target_species(identity, term.species)
                        else None
                    ),
                )
                record = resolution.record
                if record is None:
                    extra: dict[str, object] = {"formula": term.species.formula}
                    if resolution.candidates:
                        extra["candidates"] = list(resolution.candidates)
                    return _refuse(
                        RefusalReason.UNSUPPORTED,
                        resolution.reason,
                        quantity=quantity,
                        origin=origin,
                        extra=extra,
                    )
                resolutions.append(resolution)
                polynomial = _nasa_cea_9_polynomial(str(record["record_id"]))
                state, outside = _nasa_cea_9_state(polynomial, temperature_K)
                term_states.append((float(term.coefficient), state))
                polynomials.append(polynomial)
                extrapolated = extrapolated or outside
            if quantity is Quantity.DELTA_FH:
                energy_J_per_reaction = sum(
                    coefficient * state.h_J_per_mol
                    for (coefficient, state) in term_states
                )
            else:
                # NASA state G values are J/mol species. The reaction Gibbs
                # energy is ΔG°rxn(T) = ΣνᵢGᵢ°(T), in J/mol reaction, so it
                # avoids exponentiating ΔG/RT. Dividing by the target coefficient
                # below gives kJ/mol target; positive ΔG would imply K < 1.
                energy_J_per_reaction = sum(
                    coefficient * state.g_J_per_mol
                    for (coefficient, state) in term_states
                )
            per_species = as_decimal(str(energy_J_per_reaction / 1000.0)) / as_decimal(
                target_coefficient
            )
            if quantity in {Quantity.DELTA_FG, Quantity.LOG10_KF}:
                pressure = identity.standard_pressure_Pa
                if (
                    not isinstance(pressure, State)
                    or not pressure.is_value
                    or pressure.value is None
                    or pressure.value <= 0
                ):
                    return _refuse(
                        RefusalReason.IDENTITY_UNKNOWN,
                        "nasa-cea-standard-pressure-unknown",
                        quantity=quantity,
                        origin=origin,
                    )
                gas_coefficient = sum(
                    (
                        term.coefficient
                        for term in reaction.terms
                        if (
                            phase_resolution.phase is Phase.G
                            if _is_formation_target_species(identity, term.species)
                            else phase_token(term.species) is Phase.G
                        )
                    ),
                    Fraction(0),
                ) / target_coefficient
                per_species += standard_pressure_delta_g_kJ_per_mol(
                    as_decimal(gas_coefficient),
                    temperature_K,
                    PA_PER_BAR_DEC,
                    as_decimal(pressure.value),
                )
            if (
                quantity is not Quantity.LOG10_KF
                and per is PerBasis.MOL_O2
                and identity.species.formula != "O2"
            ):
                per_species = rescale_energy_per_basis(
                    per_species,
                    PerBasis.MOL_SPECIES,
                    PerBasis.MOL_O2,
                    reaction,
                )
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            return _refuse(
                RefusalReason.ATTEMPTED_UNAVAILABLE,
                "nasa-cea-formation-evaluation-unavailable",
                quantity=quantity,
                origin=origin,
                extra={"detail": str(exc)},
            )
        if quantity is Quantity.LOG10_KF:
            per_species = log10K_from_delta_fG_kJ_mol(per_species, temperature_K)
            derivation = (
                "; derived-log10Kf=-delta_fG/(R*T*ln(10)); "
                "sanity[-100 kJ/mol,1000 K]=5.223"
            )
        else:
            derivation = ""
        attempt = _nasa_cea_9_attempt_success(
            quantity,
            per_species,
            origin=origin,
            call_evidence=(
                f"nasa-cea-9:formation:{quantity.value}:T={temperature_K}"
                f"{derivation}"
            ),
            polynomials=polynomials,
            extrapolated=extrapolated,
            resolutions=resolutions,
        )
        attempt = replace(attempt, _phase_resolution=phase_resolution)
        phase_notice = _phase_default_notice(
            phase_resolution, quantity, origin=origin
        )
        return (
            attempt
            if phase_notice is None
            else replace(attempt, notices=attempt.notices + (phase_notice,))
        )

    return _refuse(
        RefusalReason.UNSUPPORTED,
        "nasa-cea-engine-does-not-emit",
        quantity=quantity,
        origin=origin,
        extra={"engine": Engine.NASA_CEA_9.value},
    )


def _explicit_reaction(identity: Identity):
    reaction_state = identity.reaction
    if isinstance(reaction_state, State) and reaction_state.is_value:
        return reaction_state.value
    return None


def _element_reference_phase_mismatch(
    segment: EllinghamFitSegment,
    reaction,
) -> dict[str, object] | None:
    """First requested product phase that is not the phase on this segment.

    An extension compares the oxide even at the fit pressure: that request
    is a different reaction. Reactant phase and allotrope belong to
    ``_element_reference_refusal``, which resolves REFERENCE before comparing.
    O2 is the shared gas. An unknown product phase is left to the pressure
    transform; a known mismatch is not hidden by an unknown sibling.
    """

    segment_phases = {
        formula: _product_phase(token)[0]
        for formula, token in _PHASED_SPECIES_RE.findall(segment.phase_basis)
        if formula != "O2"
    }
    for term in reaction.terms:
        if term.coefficient <= 0 or term.species.formula == "O2":
            continue
        cell_phase = phase_token(term.species)
        if cell_phase is None:
            continue
        segment_phase = segment_phases.get(term.species.formula)
        if segment_phase is not cell_phase:
            return {
                "element": term.species.formula,
                "cell_phase": cell_phase.value,
                "segment_phase": (
                    None if segment_phase is None else segment_phase.value
                ),
            }
    return None


def _ellingham_attempt(
    identity: Identity,
    quantity: Quantity,
    temperature_K: Decimal,
    *,
    origin: str,
) -> ThermoAttempt:
    """ΔfG and log10 Kf from the Ellingham reaction fit. Nothing else.

    The fit stores dG(T) = dH − T·dS in kJ per mol O2 for one reaction,
    ``n_M metal + O2 → n_ox oxide``, with the metal and oxide phases
    named on that segment. Dividing by n_ox is the oxide formation value
    only while those phases are the standard states, which is the
    segment's own temperature range. Outside that range the selector
    clamps to a neighbouring reaction. The owner evaluates that reaction
    only when T is still in the nearest segment's metal and oxide phase
    fields, and the battery flags the value as extrapolated. Crossing a
    phase transition stays refused: that number is a different reference
    state.

    Unit check: (kJ/mol O2) / (mol oxide / mol O2) = kJ/mol oxide.
    log10 Kf = −ΔfG / (R T ln 10) with ΔfG in kJ/mol and R in kJ/(mol·K)
    (``log10K_from_delta_fG_kJ_mol``). Dimensionless.

    Sanity, JANAF Na-014 Na2O(l) at 2200 K, printed ΔfG° = −3.886 kJ/mol
    and log10 Kf = 0.092. The 2200 K segment is
    ``4 Na(g) + O2 → 2 Na2O(l)`` with dG = −7.4056 kJ/mol O2, so
    ΔfG = −7.4056 / 2 = −3.7028 kJ/mol. Residual +0.183 kJ/mol, inside
    the segment's 0.442 kJ/mol O2 construction bound (0.221 kJ/mol oxide).
    log10 Kf from −3.7028 kJ/mol is 0.0879, 0.004 from the printed 0.092.
    K2O at 298.15 K is below the potassium boiling point, so the K(g)
    segment is a different phase and stays refused. CaO at 3200 K is the
    JANAF crystal-to-liquid point, outside the solid field, and stays
    refused.

    The segment's element basis is the reactant phase and allotrope printed
    on ``phase_basis``. A generic solid's allotrope is the one the element's
    JANAF reference table names at this temperature. ``Polymorph.REFERENCE``
    is that standard state, not a separate allotrope. A declared reactant
    that names a different phase, or a different named allotrope, is refused
    before this value is returned, at every printed pressure including
    exactly 1 bar and a missing pressure.
    When the bases match and the printed pressure is some other positive
    value, the 1 bar fit is still shifted by Δν_g R T ln(p2/p1).

    A product token that is a literature note (``lit. liquid range``) is
    not a phase. If that segment's dH and dS are copied from a crystal
    neighbour, a liquid-product identity is refused instead of answered.
    """

    if quantity not in _ENGINE_ELLINGHAM_QUANTITIES:
        return _refuse(
            RefusalReason.UNSUPPORTED,
            "ellingham-emits-reaction-dg-only",
            quantity=quantity,
            origin=origin,
        )
    per = _per_basis(identity)
    if per not in {PerBasis.MOL_SPECIES, PerBasis.MOL_O2}:
        return _refuse(
            RefusalReason.UNSUPPORTED,
            "per-basis-unsupported",
            quantity=quantity,
            origin=origin,
            extra={"per": None if per is None else per.value},
        )
    formula = identity.species.formula
    _is_comp, _is_internal, _is_sf04, parse_species_formula = _score_predicates()
    target = parse_species_formula(formula, species=identity.species)
    if target is None:
        return _refuse(
            RefusalReason.IDENTITY_UNKNOWN,
            "species-formula-unparsed",
            quantity=quantity,
            origin=origin,
            extra={"formula": formula},
        )
    temperature = float(temperature_K)
    matches: list[tuple[str, EllinghamFitSegment, _Product, bool]] = []
    unknown_phase_candidates: list[
        tuple[str, EllinghamFitSegment, _Product, bool]
    ] = []
    copied_liquid: list[tuple[str, EllinghamFitSegment, _Product, bool, str]] = []
    formula_hit = False
    for metal in ELLINGHAM_FIT_SEGMENTS:
        segment = ellingham_segment_for_temperature(metal, temperature)
        product = _parse_product(segment)
        if product is None:
            continue
        if parse_species_formula(product.formula) != target:
            continue
        formula_hit = True
        low, high = segment.range_K
        extrapolated = not (low <= temperature <= high)
        if phase_token(identity.species) is None:
            if not product.literature_note and product.phase is not None:
                unknown_phase_candidates.append(
                    (metal, segment, product, extrapolated)
                )
            continue
        if phase_token(identity.species) is Phase.L and (
            product.literature_note or product.phase is Phase.L
        ):
            donor = _crystal_coefficient_donor(metal, segment)
            if donor is not None:
                copied_liquid.append((metal, segment, product, extrapolated, donor))
                continue
        if not _phase_compatible(product, identity):
            continue
        matches.append((metal, segment, product, extrapolated))
    phase_alternatives = tuple(
        _ThermoPhaseAlternative(phase)
        for phase in sorted(
            {
                item[2].phase
                for item in unknown_phase_candidates
                if item[2].phase is not None
            },
            key=lambda item: item.value,
        )
    )
    phase_resolution = _resolve_symbol(
        Engine.INTERNAL_ANALYTICAL,
        identity,
        origin=origin,
        temperature_K=temperature_K,
        alternatives=phase_alternatives,
    )
    if phase_token(identity.species) is None and phase_resolution.phase is not None:
        resolved_species = replace(
            identity.species, phase=State.of(phase_resolution.phase)
        )
        resolved_identity = replace(identity, species=resolved_species)
        identity = resolved_identity
        matches = [
            item
            for item in unknown_phase_candidates
            if item[2].phase is phase_resolution.phase
            and _phase_compatible(item[2], resolved_identity)
        ]
    if not matches and len(copied_liquid) == 1:
        metal, segment, product, extrapolated, donor = copied_liquid[0]
        call = _ellingham_call(metal, product, temperature_K)
        if extrapolated:
            return _outside_segment_refusal(
                segment,
                temperature_K,
                quantity=quantity,
                origin=origin,
                call_evidence=call + ":outside-segment",
            )
        return _refuse(
            RefusalReason.IDENTITY_MISMATCH,
            "ellingham-liquid-label-copies-crystal-coefficients",
            quantity=quantity,
            origin=origin,
            extra={
                "observation_product_basis": f"{product.formula}({Phase.L.value})",
                "segment_phase_basis": segment.phase_basis,
                "crystal_neighbour_phase_basis": donor,
            },
            call_evidence=call,
        )
    if not matches:
        return _refuse(
            RefusalReason.UNSUPPORTED,
            "phase_unknown"
            if formula_hit
            and phase_token(identity.species) is None
            and phase_resolution.phase is None
            else "ellingham-phase-or-polymorph-not-in-fit"
            if formula_hit
            else "engine-thermo-does-not-emit",
            quantity=quantity,
            origin=origin,
            extra={"formula": formula},
        )
    if len(matches) != 1:
        return _refuse(
            RefusalReason.UNSUPPORTED,
            "ellingham-oxide-ambiguous",
            quantity=quantity,
            origin=origin,
            extra={"formulas": [item[0] for item in matches]},
        )
    metal, segment, product, extrapolated = matches[0]
    call = _ellingham_call(metal, product, temperature_K)
    extension = None
    if extrapolated:
        # The selector clamps. A same-phase neighbour is flagged as
        # extrapolated. A phase crossing stays the outside-segment refusal.
        extension = ellingham_same_phase_extension(metal, temperature)
        if extension is None or extension["segment"] is not segment:
            return _outside_segment_refusal(
                segment,
                temperature_K,
                quantity=quantity,
                origin=origin,
                call_evidence=call + ":outside-segment",
            )

    basis_refusal, basis_notices = _element_reference_refusal(
        identity,
        segment,
        temperature_K=temperature_K,
        quantity=quantity,
        origin=origin,
        call_evidence=call,
    )
    if basis_refusal is not None:
        return basis_refusal
    if extension is not None:
        # Reactant phase and allotrope were compared above. The oxide is
        # not a reactant. At the fit pressure the transform below does not
        # run, so the extension still has to be the reaction that was asked
        # for. An unknown sibling must not hide a known oxide mismatch.
        reaction = _explicit_reaction(identity)
        if reaction is not None:
            mismatch = _element_reference_phase_mismatch(segment, reaction)
            if mismatch is not None:
                return _refuse(
                    RefusalReason.IDENTITY_MISMATCH,
                    "identity-mismatch-element-reference-phase",
                    quantity=quantity,
                    origin=origin,
                    extra=mismatch,
                    call_evidence=call,
                )

    # dG is kJ/mol O2. mol-species divides by n_ox (mol oxide per mol O2).
    dG = Decimal(str(segment.delta_g_kJ_per_mol_O2(temperature)))
    per_species = dG / (Decimal(product.coeff.numerator) / Decimal(product.coeff.denominator))
    gibbs = per_species if per is PerBasis.MOL_SPECIES else dG

    # Premise: this Ellingham fit is at 1 bar, while a compilation cell may
    # print another ideal-gas standard pressure. Its explicit formation
    # reaction supplies Δν_g, normalized below to the identity's declared
    # molar basis. Algebra: ΔfG°(p2)-ΔfG°(p1) = Δν_g R T ln(p2/p1).
    # log10 Kf is recomputed from that shifted ΔfG. The one-mole entropy
    # form of the same ln is ideal_gas_entropy_pressure_shift_J_per_mol_K;
    # this attempt emits no entropy. Unit check: R·T is
    # J/mol, divided by 1000 gives kJ/mol; the log shift is dimensionless.
    # Sanity: CaO from Ca(s)+½O2(g)→CaO(cr) has Δν_g=-½, so at 1000 K
    # and 1 atm the ΔfG shift is -½·8.314·1000·ln(1.01325) ≈ -54.7 J/mol.
    pressure_state = identity.standard_pressure_Pa
    if (
        isinstance(pressure_state, State)
        and pressure_state.is_value
        and pressure_state.value is not None
    ):
        printed_pressure = as_decimal(pressure_state.value)
        if printed_pressure != PA_PER_BAR_DEC:
            if printed_pressure <= 0:
                return _refuse(
                    RefusalReason.IDENTITY_UNKNOWN,
                    "standard-pressure-transform-pressure-nonpositive",
                    quantity=quantity,
                    origin=origin,
                )
            reaction = _explicit_reaction(identity)
            reaction_phases = (
                tuple(phase_token(term.species) for term in reaction.terms)
                if reaction is not None
                else ()
            )
            if reaction is None:
                return _refuse(
                    RefusalReason.IDENTITY_UNKNOWN,
                    "standard-pressure-transform-reaction-unknown",
                    quantity=quantity,
                    origin=origin,
                )
            if any(phase is None for phase in reaction_phases):
                return _refuse(
                    RefusalReason.IDENTITY_UNKNOWN,
                    "standard-pressure-transform-phase-unknown",
                    quantity=quantity,
                    origin=origin,
                )
            delta_n_g = sum(
                (
                    term.coefficient
                    for term, phase in zip(reaction.terms, reaction_phases)
                    if phase is Phase.G
                ),
                Fraction(0),
            )
            if per is PerBasis.MOL_SPECIES:
                basis_coefficient = sum(
                    (
                        term.coefficient
                        for term in reaction.terms
                        if term.species == identity.species and term.coefficient > 0
                    ),
                    Fraction(0),
                )
            else:
                basis_coefficient = sum(
                    (
                        -term.coefficient
                        for term, phase in zip(reaction.terms, reaction_phases)
                        if term.species.formula == "O2"
                        and phase is Phase.G
                        and term.coefficient < 0
                    ),
                    Fraction(0),
                )
            if basis_coefficient <= 0:
                return _refuse(
                    RefusalReason.IDENTITY_UNKNOWN,
                    "standard-pressure-transform-reaction-basis-unknown",
                    quantity=quantity,
                    origin=origin,
                )
            delta_n_g /= basis_coefficient
            delta_n_g_decimal = Decimal(delta_n_g.numerator) / Decimal(delta_n_g.denominator)
            gibbs += standard_pressure_delta_g_kJ_per_mol(
                delta_n_g_decimal,
                temperature_K,
                PA_PER_BAR_DEC,
                printed_pressure,
            )
    if quantity is Quantity.LOG10_KF:
        value = log10K_from_delta_fG_kJ_mol(gibbs, temperature_K)
        unit = QUANTITY_UNITS[Quantity.LOG10_KF]
    else:
        value = gibbs
        unit = QUANTITY_UNITS[Quantity.DELTA_FG]
    notices: list[Notice] = list(basis_notices)
    phase_notice = _phase_default_notice(
        phase_resolution, quantity, origin=origin
    )
    if phase_notice is not None:
        notices.append(phase_notice)
    authority = Authority.CERTIFIED
    if segment.authority_status != "authoritative":
        authority = Authority.EXTRAPOLATED
        notices.append(
            Notice(
                kind=NoticeKind.OUT_OF_CERTIFIED_BAND,
                affected_quantities=(quantity,),
                reason=(
                    f"Ellingham segment {segment.range_K} "
                    f"authority {segment.authority_status}"
                ),
                origin=origin,
                band=str(segment.range_K),
            )
        )
    if extension is not None:
        authority = Authority.EXTRAPOLATED
        notices.append(
            Notice(
                kind=NoticeKind.OUT_OF_CERTIFIED_BAND,
                affected_quantities=(quantity,),
                reason=extension["notice_reason"],
                origin=origin,
                band=str(extension["segment_range_K"]),
                authority=Authority.EXTRAPOLATED,
            )
        )
    return ThermoAttempt(
        value=value,
        unit=unit,
        authority=authority,
        notices=tuple(notices),
        refusal_reason=None,
        refusal_detail={},
        call_evidence=call,
        _phase_resolution=phase_resolution,
    )


def _standard_pressure_bar(identity: Identity) -> tuple[float | None, str | None]:
    state = identity.standard_pressure_Pa
    if isinstance(state, State) and state.is_value and state.value is not None:
        return float(as_decimal(state.value) / PA_PER_BAR_DEC), None
    return None, "standard-pressure-unknown"


def _pressure_effect_bound_J(*sources: object) -> tuple[Decimal, str]:
    """J/mol per bar for an enthalpy at an assumed 1 bar.

    Premise. (dH/dP)_T = V(1 - alpha*T), with alpha = (1/V)(dV/dT)_P.
    One bar is 1e5 Pa. (dS/dP)_T = -alpha*V and
    (dCp/dP)_T = -T d²V/dT². These property objects carry neither alpha
    nor d²V/dT², so the caller attaches this bound to enthalpy only.

    Algebra. The scored enthalpy is the engine value at 1 bar. The
    notice bound is |V| x 1e5 Pa when this engine exposes molar volume,
    which is V*dP and omits (1 - alpha*T) because alpha is absent.
    Otherwise the bound is the stated 4 J/mol per bar.

    Units. m3/mol x Pa = J/mol. The scored enthalpy stays kJ/mol; this
    bound is not added to it.

    Sanity. CaSiO3 V is about 4e-5 m3/mol x 1e5 Pa, about 4 J/mol per
    bar, against printed increments of about 450 kJ/mol.
    """

    for source in sources:
        if source is None:
            continue
        volume = _finite_number(getattr(source, "volume_m3_mol", None))
        if volume is None or volume <= 0.0:
            continue
        bound = (as_decimal(str(volume)) * PA_PER_BAR_DEC).copy_abs().normalize()
        return bound, "engine-V"
    return _STATED_PRESSURE_EFFECT_BOUND_J_MOL, "stated-V"


def _poly_name(identity: Identity) -> str | None:
    poly = polymorph_token(identity.species)
    if poly is not None:
        return poly.value
    state = identity.species.polymorph
    if state is not None and state.is_unknown:
        return unrecognised_polymorph_spelling(state.reason)
    return None


def _same_mineral(engine_poly: str | None, identity_poly: str | None) -> bool:
    if identity_poly is None or engine_poly is None:
        return False
    if engine_poly == identity_poly:
        return True
    from simulator.melt_backend.pure_phase_janaf_score import SAME_MINERAL_SUBFORMS

    covered = SAME_MINERAL_SUBFORMS.get(engine_poly)
    return bool(covered and identity_poly in covered)


def _pure_phase_rows(engine: Engine) -> tuple[tuple[str, str, str | None], ...] | None:
    """(symbol, formula, polymorph) from the engine's own map. None if unread."""

    try:
        if engine is Engine.MAGEMIN:
            from simulator.melt_backend.magemin import _MAGEMIN_PURE_PHASES

            return tuple(
                (symbol, spec.formula, spec.polymorph)
                for symbol, spec in _MAGEMIN_PURE_PHASES.items()
            )
        if engine is Engine.THERMOENGINE:
            from engines.alphamelts.thermoengine import _TE_PURE_PHASE_POLYMORPH

            rows = []
            for symbol, formula in _TE_FORMULA.items():
                rows.append((symbol, formula, _TE_PURE_PHASE_POLYMORPH.get(symbol)))
            return tuple(rows)
    except Exception as exc:  # noqa: BLE001 - missing engine module is a refusal
        _pure_phase_rows.failure = f"{type(exc).__name__}: {exc}"  # type: ignore[attr-defined]
        return None
    return ()


def _source_phase_window(
    identity: Identity,
    *,
    source_table_id: str | None,
    temperature_K: Decimal | None,
) -> tuple[Phase, str] | None:
    species = identity.species
    if species is not None and isinstance(species.phase, State) and species.phase.is_unknown:
        reason = species.phase.reason or ""
        transition = re.search(
            r'printed .*? at ([0-9]+(?:\.[0-9]+)?) K;.*following rows are ([^;/,]+)',
            reason,
            re.IGNORECASE,
        )
        if transition is not None and temperature_K is not None:
            boundary = Decimal(transition.group(1))
            if temperature_K > boundary:
                label = transition.group(2).strip().casefold()
                phase = {
                    "liquid": Phase.L,
                    "gas": Phase.G,
                    "crystal": Phase.CR,
                    "solid": Phase.CR,
                }.get(label)
                if phase is not None:
                    return phase, (
                        f"printed transition at {boundary} K selects {phase.value}; "
                        f"source_reason={reason}"
                    )
            # T <= the printed boundary is the glass / supercooled side.
            # Fe-006 prints GLASS <--> LIQUID at 1200 K: Cp is 41.355 at
            # 1000 K and the constant liquid 46.024 only at and above that
            # row. This arm does not read source_table_id, so Ellingham
            # (which omits it) stays off the manifest liquid phase.
            elif "glass" in reason.casefold():
                return Phase.GLASS, (
                    f"printed transition at {boundary} K selects glass; "
                    f"source_reason={reason}"
                )
    table_id = source_table_id
    if table_id is None:
        return None
    try:
        from simulator.reference_data import janaf

        entries = janaf.load_manifest().get("entries") or ()
    except (OSError, ValueError, TypeError):
        return None
    for entry in entries:
        if not isinstance(entry, Mapping) or entry.get("table_id") != table_id:
            continue
        phase_text = str(entry.get("phase") or "").strip().casefold()
        phase = {
            "g": Phase.G,
            "gas": Phase.G,
            "l": Phase.L,
            "liquid": Phase.L,
            "cr": Phase.CR,
            "s": Phase.CR,
            "glass": Phase.GLASS,
        }.get(phase_text)
        if phase is not None:
            return phase, (
                f"JANAF manifest phase window; table={table_id}; "
                f"phase={phase.value}; T={temperature_K} K"
            )
    return None


def _resolve_symbol(
    engine: Engine,
    identity: Identity,
    *,
    origin: str = "",
    source_table_id: str | None = None,
    temperature_K: Decimal | None = None,
    alternatives: Sequence[_ThermoPhaseAlternative] = (),
) -> _ThermoPhaseResolution:
    if temperature_K is None:
        temperature = _state_value(identity.temperature_K)
        if temperature is not None:
            temperature_K = as_decimal(temperature)
    phase = phase_token(identity.species) if identity.species is not None else None
    source_basis: str | None = None
    source_reason = "source phase is unresolved"
    if phase is None:
        source_window = _source_phase_window(
            identity,
            source_table_id=source_table_id,
            temperature_K=temperature_K,
        )
        if source_window is not None:
            phase, source_basis = source_window
            if (
                identity.species is not None
                and isinstance(identity.species.phase, State)
                and identity.species.phase.is_unknown
            ):
                source_reason = identity.species.phase.reason
            if engine in {Engine.THERMOENGINE, Engine.MAGEMIN} and phase is not Phase.CR:
                return _ThermoPhaseResolution(
                    phase,
                    False,
                    "pure-phase-is-crystal-only",
                    basis=source_basis,
                    original_reason=source_reason,
                )
            if engine not in {Engine.THERMOENGINE, Engine.MAGEMIN}:
                return _ThermoPhaseResolution(
                    phase,
                    False,
                    "source-phase-window",
                    basis=source_basis,
                    original_reason=source_reason,
                )
    if phase is not None and engine in {Engine.THERMOENGINE, Engine.MAGEMIN} and phase is not Phase.CR:
        return _ThermoPhaseResolution(phase, False, "pure-phase-is-crystal-only")
    if phase is not None and engine not in {Engine.THERMOENGINE, Engine.MAGEMIN}:
        return _ThermoPhaseResolution(
            phase,
            False,
            "source-phase-window" if source_basis is not None else "",
            basis=source_basis,
            original_reason=source_reason if source_basis is not None else None,
        )
    if phase is None and alternatives:
        usable = tuple(item for item in alternatives if item.stable_value is not None)
        if usable:
            minimum_G = min(item.stable_value for item in usable)
            tied = tuple(
                item
                for item in usable
                if math.isclose(
                    float(item.stable_value),
                    float(minimum_G),
                    rel_tol=1e-12,
                )
            )
            # At an exact G° tie, the lower-temperature phase has lower S°
            # because d(G°_runner_up-G°_selected)/dT = -ΔS. A source phase
            # window was already applied above and takes precedence here.
            chosen = min(
                tied,
                key=lambda item: (
                    item.entropy_J_mol_K
                    if item.entropy_J_mol_K is not None
                    else Decimal("Infinity"),
                    item.lower_temperature_K
                    if item.lower_temperature_K is not None
                    else Decimal("Infinity"),
                    item.phase.value,
                    item.symbol or "",
                ),
            )
            runner_up = min(
                (item for item in usable if item is not chosen),
                key=lambda item: (item.stable_value, item.phase.value, item.symbol or ""),
                default=None,
            )
            margin_G = (
                None
                if runner_up is None
                else runner_up.stable_value - chosen.stable_value
            )
            entropy_difference = (
                None
                if runner_up is None
                or runner_up.entropy_J_mol_K is None
                or chosen.entropy_J_mol_K is None
                else runner_up.entropy_J_mol_K - chosen.entropy_J_mol_K
            )
            crossover_distance = (
                None
                if margin_G is None
                or entropy_difference in (None, Decimal(0))
                else margin_G / abs(entropy_difference)
            )
            basis = (
                "argmin G°(T)=H°(T)-T·S°(T) at P° for the same formula unit"
            )
            if runner_up is None:
                basis += "; no runner-up record at T, so no dG/dT margin"
            elif crossover_distance is None:
                basis += (
                    "; margin dG=G°_runner_up-G°_selected="
                    f"{format(margin_G, 'f')} J/mol; dT unavailable because ΔS=0 or missing"
                )
            else:
                basis += (
                    "; margin dG=G°_runner_up-G°_selected="
                    f"{format(margin_G, 'f')} J/mol; "
                    "dT≈dG/|S°_runner_up-S°_selected|="
                    f"{format(crossover_distance, 'f')} K"
                )
            if len(tied) > 1 and all(
                item.lower_temperature_K is not None for item in tied
            ):
                basis += "; exact G° tie: source phase window, else lower-temperature phase"
            return _ThermoPhaseResolution(
                chosen.phase,
                True,
                "phase_unknown",
                chosen.symbol,
                basis,
                identity.species.phase.reason
                if identity.species is not None
                and isinstance(identity.species.phase, State)
                and identity.species.phase.is_unknown
                else "source phase is unresolved",
                margin_G,
                crossover_distance,
            )
        if len(alternatives) == 1:
            chosen = alternatives[0]
            return _ThermoPhaseResolution(
                chosen.phase,
                True,
                "phase_unknown",
                chosen.symbol,
                "the engine has one compatible phase record at T",
                identity.species.phase.reason
                if identity.species is not None
                and isinstance(identity.species.phase, State)
                and identity.species.phase.is_unknown
                else "source phase is unresolved",
            )
        return _ThermoPhaseResolution(None, False, "phase_unknown")
    if phase is None and engine is Engine.VAPOROCK:
        return _ThermoPhaseResolution(
            Phase.G,
            True,
            "phase_unknown",
            basis="VapoRock selects its JANAF gas record at T",
            original_reason=(
                identity.species.phase.reason
                if identity.species is not None
                and isinstance(identity.species.phase, State)
                and identity.species.phase.is_unknown
                else "source phase is unresolved"
            ),
        )
    if phase is None and engine not in {Engine.THERMOENGINE, Engine.MAGEMIN}:
        return _ThermoPhaseResolution(None, False, "phase_unknown")
    if phase is None and engine in {Engine.THERMOENGINE, Engine.MAGEMIN}:
        # The only phase records exposed by these pure-phase engines are
        # crystals; the caller supplies Gibbs alternatives when more than one
        # formula-matched record exists.
        phase = Phase.CR
        defaulted = True
        default_reason = (
            identity.species.phase.reason
            if identity.species is not None
            and isinstance(identity.species.phase, State)
            and identity.species.phase.is_unknown
            else "source phase is unresolved"
        )
    else:
        defaulted = False
        default_reason = ""
    if phase is not Phase.CR:
        return _ThermoPhaseResolution(phase, False, "pure-phase-is-crystal-only")
    rows = _pure_phase_rows(engine)
    if rows is None:
        detail = getattr(_pure_phase_rows, "failure", "unread")
        return _ThermoPhaseResolution(
            phase, False, f"pure-phase-map-unavailable:{detail}"
        )
    _is_comp, _is_internal, _is_sf04, parse_species_formula = _score_predicates()
    target = parse_species_formula(
        identity.species.formula, species=identity.species
    )
    if target is None:
        return _ThermoPhaseResolution(phase, False, "species-formula-unparsed")
    identity_poly = _poly_name(identity)
    candidates = [
        (symbol, poly)
        for symbol, formula, poly in rows
        if parse_species_formula(formula) == target
    ]
    if not candidates:
        return _ThermoPhaseResolution(
            phase, False, "phase_unknown" if defaulted else "pure-phase-symbol-unmapped"
        )
    if defaulted:
        if len(candidates) == 1:
            return _ThermoPhaseResolution(
                Phase.CR,
                True,
                "phase_unknown",
                candidates[0][0],
                "the engine has one compatible crystal record at T",
                default_reason,
            )
        return _ThermoPhaseResolution(Phase.CR, True, default_reason)
    if identity_poly is not None:
        matched = [
            symbol
            for symbol, poly in candidates
            if poly == identity_poly or _same_mineral(poly, identity_poly)
        ]
    elif len(candidates) == 1:
        matched = [candidates[0][0]]
    else:
        matched = []
    if len(matched) == 1:
        return _ThermoPhaseResolution(
            phase,
            False,
            "source-phase-window" if source_basis is not None else "",
            matched[0],
            basis=source_basis,
            original_reason=source_reason if source_basis is not None else None,
        )
    if not matched:
        return _ThermoPhaseResolution(
            phase, False, "pure-phase-polymorph-unresolved"
        )
    return _ThermoPhaseResolution(phase, False, "pure-phase-symbol-ambiguous")


_BACKENDS: dict[Engine, object] = {}


def default_pure_phase(engine: Engine, symbol: str, temperature_K: float, pressure_bar: float):
    """Live pure-phase accessor. Raises PurePhaseAccessError when unavailable."""

    from simulator.melt_backend.pure_phase import PurePhaseAccessError

    backend = _BACKENDS.get(engine)
    if backend is None:
        if engine is Engine.MAGEMIN:
            from simulator.melt_backend.magemin import MAGEMinBackend

            backend = MAGEMinBackend()
            binary = os.environ.get("REGOLITH_MAGEMIN_BINARY")
            config = {"database": "ig", "warm_worker": False}
            if binary:
                config["binary_path"] = binary
            if not backend.initialize(config):
                raise PurePhaseAccessError(
                    backend.unavailable_reason() if hasattr(backend, "unavailable_reason") else "magemin-unavailable"
                )
        elif engine is Engine.THERMOENGINE:
            from simulator.melt_backend.thermoengine import ThermoEngineBackend

            backend = ThermoEngineBackend()
            if not backend.initialize({}):
                raise PurePhaseAccessError("thermoengine-unavailable")
        else:
            raise PurePhaseAccessError(f"no pure-phase accessor for {engine.value}")
        _BACKENDS[engine] = backend
    return backend.pure_phase_properties(  # type: ignore[attr-defined]
        symbol, temperature_K=temperature_K, pressure_bar=pressure_bar
    )


def _property_value(props: object, quantity: Quantity, temperature_K: float, second: object | None):
    """Cp and S as returned. H−H298 from two apparent enthalpies.

    Derivation: H_app(T) = ΔfH°298 + [H(T)−H(298.15)]. The formation
    term cancels in the difference, which is the printed enthalpy
    increment. ``enthalpy_increment_kJ_mol`` divides J by 1000.
    Unit check: (J/mol) / 1000 = kJ/mol. Cp and S stay J/(K·mol).
    A missing property is the engine's typed absence, never 0.
    """

    if quantity is Quantity.CP:
        return getattr(props, "Cp_J_K_mol", None), "Cp"
    if quantity is Quantity.S:
        return getattr(props, "S_J_K_mol", None), "S"
    if quantity is Quantity.H_MINUS_H298:
        if second is None:
            return None, "H"
        h_t = getattr(props, "H_J_mol", None)
        h_0 = getattr(second, "H_J_mol", None)
        if h_t is None or h_0 is None:
            return None, "H"
        from simulator.melt_backend.pure_phase_janaf_score import (
            enthalpy_increment_kJ_mol,
        )

        return enthalpy_increment_kJ_mol(h_t, h_0), "H"
    return None, quantity.value


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _same_enthalpy_reference_state(
    identity: Identity,
    reference_phase: str | None,
    reference_polymorph: str | None,
) -> bool:
    """True when a declared reference phase is the measured phase.

    The temperature correction below is H(298.15)−H(T_ref) of one phase.
    A solid reference under a liquid row is a different observable: it
    includes the phase-change enthalpy, which this correction does not.
    """

    if reference_phase is not None:
        expected = _REFERENCE_PHASE_TOKEN.get(reference_phase.casefold())
        if expected is None or phase_token(identity.species) is not expected:
            return False
    if reference_polymorph is not None:
        actual = _poly_name(identity)
        if actual is None or actual.casefold() != reference_polymorph.casefold():
            return False
    return True


def _accepted_enthalpy_anchor(
    identity: Identity,
    *,
    engine: Engine,
    quantity: Quantity,
    origin: str,
) -> tuple[Decimal, str] | ThermoAttempt:
    """Same-phase anchor within 1 K of 298.15 K, or a typed refusal.

    The refusal is returned before any engine call. An unparsed subtype
    and a cross-phase reference stay the anchor mismatch: they are not
    the temperature offset this correction predicts.
    """

    anchor = _state_value(identity.subtype)
    parsed = _parse_enthalpy_increment_subtype(anchor) if isinstance(anchor, str) else None
    mismatch = {
        "engine": engine.value,
        "expected_anchor": "H(T)-H(298.15 K)",
        "actual_anchor": anchor,
    }
    if parsed is None or not _same_enthalpy_reference_state(identity, parsed[1], parsed[2]):
        return _refuse(
            RefusalReason.UNSUPPORTED,
            "pure-phase-enthalpy-anchor-mismatch",
            quantity=quantity,
            origin=origin,
            extra=mismatch,
        )
    t_ref, _phase, _polymorph = parsed
    offset = t_ref - _ENGINE_ENTHALPY_ANCHOR_K
    if abs(offset) > _ANCHOR_OFFSET_LIMIT_K:
        return _refuse(
            RefusalReason.UNSUPPORTED,
            "pure-phase-enthalpy-anchor-outside-1k",
            quantity=quantity,
            origin=origin,
            extra={
                "engine": engine.value,
                "actual_anchor": anchor,
                "T_ref_K": format(t_ref.normalize(), "f"),
                "abs_offset_K": format(abs(offset).normalize(), "f"),
            },
        )
    return t_ref, str(anchor)


def _anchor_correction_J(
    h_29815: float | None,
    h_tref: float | None,
    cp_29815: float | None,
    t_ref_K: Decimal,
) -> tuple[Decimal, str] | None:
    """Second term H(298.15) − H(T_ref), in J/mol, and which engine term.

    Premise. Pure-phase engines emit H(T) − H(298.15 K). A printed row
    is H(T) − H(T_ref) with |T_ref − 298.15 K| ≤ 1 K, same phase.

    Algebra. H(T) − H(T_ref) = [H(T) − H(298.15)] + [H(298.15) − H(T_ref)].
    The second term is this engine's own H(298.15) − H(T_ref) when it
    exposes H at T_ref. Otherwise it is ∫ from T_ref to 298.15 of Cp dT,
    and for |ΔT| ≤ 1 K that integral is Cp(298.15) · (298.15 − T_ref).

    Units. Engine H is J/mol and Cp is J/(mol·K), so the correction is
    J/mol. The scored increment is kJ/mol; the caller divides by 1000.

    Sanity. CaSiO3 Cp(298 K) ≈ 86 J/(mol·K) × 0.15 K ≈ 13 J/mol, against
    printed increments of about 450–580 kJ/mol (3×10⁻⁵ relative).

    None means the engine has neither H at T_ref nor Cp at 298.15 K.
    """

    h_anchor = _finite_number(h_29815)
    h_ref = _finite_number(h_tref)
    if h_anchor is not None and h_ref is not None:
        from simulator.melt_backend.pure_phase_janaf_score import (
            enthalpy_increment_kJ_mol,
        )

        correction_kJ = as_decimal(str(enthalpy_increment_kJ_mol(h_anchor, h_ref)))
        return (correction_kJ * Decimal(1000)).normalize(), "engine-H"
    cp = _finite_number(cp_29815)
    if cp is None:
        return None
    delta_T = _ENGINE_ENTHALPY_ANCHOR_K - t_ref_K
    return (as_decimal(str(cp)) * delta_T).normalize(), "engine-Cp"


def _phase_default_notice(
    resolution: _ThermoPhaseResolution,
    quantity: Quantity,
    *,
    origin: str,
) -> Notice | None:
    if not resolution.defaulted or resolution.phase is None:
        return None
    basis = resolution.basis or "engine-selected stable phase record at T"
    original_reason = resolution.original_reason or resolution.reason
    return Notice(
        kind=NoticeKind.STATED_DEFAULT,
        affected_quantities=(quantity,),
        reason=(
            f"phase_unknown: assumed={resolution.phase.value}; basis={basis}; "
            f"original={original_reason}"
        ),
        origin=origin,
        stated_default=StatedDefault(
            axis="phase",
            assumed_value=resolution.phase.value,
            original_reason=original_reason,
            basis=basis,
        ),
    )


def _pure_phase_attempt(
    engine: Engine,
    identity: Identity,
    quantity: Quantity,
    temperature_K: Decimal,
    *,
    origin: str,
    source_table_id: str | None,
    invoke_pure_phase: bool,
    pure_phase: Callable | None,
) -> ThermoAttempt:
    if quantity in {Quantity.DELTA_FG, Quantity.LOG10_KF}:
        return _refuse(
            RefusalReason.UNSUPPORTED,
            "apparent-gibbs-is-not-delta-fG",
            quantity=quantity,
            origin=origin,
            extra={"engine": engine.value},
        )
    if quantity is Quantity.DELTA_FH:
        return _refuse(
            RefusalReason.UNSUPPORTED,
            "apparent-enthalpy-is-not-delta-fH",
            quantity=quantity,
            origin=origin,
            extra={"engine": engine.value},
        )
    if quantity not in _engine_thermo_quantities(engine):
        return _refuse(
            RefusalReason.UNSUPPORTED,
            "engine-thermo-does-not-emit",
            quantity=quantity,
            origin=origin,
            extra={"engine": engine.value},
        )
    per = _state_value(identity.per)
    if per is not PerBasis.MOL_SPECIES:
        return _refuse(
            RefusalReason.UNSUPPORTED,
            "pure-phase-per-basis-mismatch",
            quantity=quantity,
            origin=origin,
            extra={
                "engine": engine.value,
                "expected_per": PerBasis.MOL_SPECIES.value,
                "actual_per": getattr(per, "value", None),
            },
        )
    t_ref_K: Decimal | None = None
    declared_anchor = ""
    if quantity is Quantity.H_MINUS_H298:
        accepted = _accepted_enthalpy_anchor(
            identity, engine=engine, quantity=quantity, origin=origin
        )
        if isinstance(accepted, ThermoAttempt):
            return accepted
        t_ref_K, declared_anchor = accepted
    resolution = _resolve_symbol(
        engine,
        identity,
        origin=origin,
        source_table_id=source_table_id,
        temperature_K=temperature_K,
    )
    symbol = resolution.symbol
    if symbol is None and not resolution.defaulted:
        reason = (
            RefusalReason.IDENTITY_UNKNOWN
            if resolution.reason == "species-formula-unparsed"
            else RefusalReason.UNSUPPORTED
        )
        return _refuse(
            reason,
            resolution.reason,
            quantity=quantity,
            origin=origin,
            extra={"engine": engine.value},
        )
    if not invoke_pure_phase:
        return _refuse(
            RefusalReason.NOT_PROBED,
            "pure-phase-call-required",
            quantity=quantity,
            origin=origin,
            extra={"engine": engine.value, "symbol": symbol},
        )
    pressure_bar, pressure_reason = _standard_pressure_bar(identity)
    assumed_Pa = assumed_crystal_standard_pressure_Pa(identity)
    assumed_pressure = pressure_bar is None and assumed_Pa is not None
    if assumed_pressure:
        pressure_bar = float(assumed_Pa / PA_PER_BAR_DEC)
    elif pressure_bar is None:
        return _refuse(
            RefusalReason.IDENTITY_UNKNOWN,
            pressure_reason or "standard-pressure-unknown",
            quantity=quantity,
            origin=origin,
        )
    caller = pure_phase or default_pure_phase
    from simulator.engine_pool import _EngineSlotUnavailable
    from simulator.melt_backend.pure_phase import PurePhaseAccessError

    try:
        if symbol is None:
            rows = _pure_phase_rows(engine)
            _is_comp, _is_internal, _is_sf04, parse_species_formula = _score_predicates()
            target = parse_species_formula(
                identity.species.formula, species=identity.species
            )
            candidates = tuple(
                (candidate_symbol, formula, polymorph)
                for candidate_symbol, formula, polymorph in (rows or ())
                if parse_species_formula(formula) == target
            )
            candidate_props: dict[str, object] = {}
            alternatives: list[_ThermoPhaseAlternative] = []
            for candidate_symbol, _formula, _polymorph in candidates:
                try:
                    candidate = caller(
                        engine,
                        candidate_symbol,
                        float(temperature_K),
                        pressure_bar,
                    )
                except _EngineSlotUnavailable:
                    raise
                except (
                    PurePhaseAccessError,
                    ImportError,
                    ValueError,
                    OSError,
                    RuntimeError,
                ):
                    continue
                candidate_props[candidate_symbol] = candidate
                stable_value = _finite_number(getattr(candidate, "G_J_mol", None))
                alternatives.append(
                    _ThermoPhaseAlternative(
                        Phase.CR,
                        None if stable_value is None else as_decimal(str(stable_value)),
                        candidate_symbol,
                        entropy_J_mol_K=(
                            None
                            if _finite_number(
                                getattr(candidate, "S_J_K_mol", None)
                            )
                            is None
                            else as_decimal(
                                str(getattr(candidate, "S_J_K_mol", None))
                            )
                        ),
                    )
                )
            resolution = _resolve_symbol(
                engine,
                identity,
                origin=origin,
                source_table_id=source_table_id,
                temperature_K=temperature_K,
                alternatives=alternatives,
            )
            symbol = resolution.symbol
            if symbol is None or symbol not in candidate_props:
                return _refuse(
                    RefusalReason.UNSUPPORTED,
                    "phase_unknown",
                    quantity=quantity,
                    origin=origin,
                    extra={"engine": engine.value, "candidates": len(candidates)},
                )
            props = candidate_props[symbol]
        else:
            props = caller(engine, symbol, float(temperature_K), pressure_bar)
        second = None
        if quantity is Quantity.H_MINUS_H298 and abs(float(temperature_K) - _H298_K) > 1e-6:
            second = caller(engine, symbol, _H298_K, pressure_bar)
        elif quantity is Quantity.H_MINUS_H298:
            second = props
    except _EngineSlotUnavailable:
        raise
    except PurePhaseAccessError as exc:
        return _refuse(
            RefusalReason.ATTEMPTED_UNAVAILABLE,
            "pure-phase-unavailable",
            quantity=quantity,
            origin=origin,
            extra={"engine": engine.value, "detail": str(exc)},
        )
    except (ImportError, ValueError, OSError, RuntimeError) as exc:
        return _refuse(
            RefusalReason.ATTEMPTED_UNAVAILABLE,
            "pure-phase-unavailable",
            quantity=quantity,
            origin=origin,
            extra={"engine": engine.value, "detail": str(exc)},
        )
    returned = getattr(props, "formula", None)
    _is_comp, _is_internal, _is_sf04, parse_species_formula = _score_predicates()
    if returned and parse_species_formula(
        str(returned), species=identity.species
    ) != parse_species_formula(identity.species.formula, species=identity.species):
        return _refuse(
            RefusalReason.IDENTITY_MISMATCH,
            "pure-phase-formula-disagrees",
            quantity=quantity,
            origin=origin,
            extra={"engine": engine.value, "returned": str(returned)},
        )
    h_call_failure = None
    t_ref_props = None
    if t_ref_K is not None and t_ref_K != _ENGINE_ENTHALPY_ANCHOR_K:
        t_ref_float = float(t_ref_K)
        if abs(t_ref_float - float(temperature_K)) <= 1e-9:
            t_ref_props = props
        elif abs(t_ref_float - _H298_K) <= 1e-9:
            t_ref_props = second
        else:
            try:
                fetched = caller(engine, symbol, t_ref_float, pressure_bar)
            except _EngineSlotUnavailable:
                raise
            except (
                PurePhaseAccessError,
                ImportError,
                ValueError,
                OSError,
                RuntimeError,
            ) as exc:
                # A missing H at T_ref is still the Cp·ΔT fallback. The
                # notice has to say the H call failed, not only term=engine-Cp.
                fetched = None
                h_call_failure = f"{type(exc).__name__}: {exc}"
            fetched_formula = getattr(fetched, "formula", None) if fetched is not None else None
            if fetched_formula and parse_species_formula(str(fetched_formula)) != parse_species_formula(
                identity.species.formula
            ):
                fetched = None
            t_ref_props = fetched
    raw, prop_name = _property_value(props, quantity, float(temperature_K), second)
    if raw is None:
        absence = ""
        for item in getattr(props, "absences", ()) or ():
            if getattr(item, "property", None) == prop_name:
                absence = str(getattr(item, "reason", ""))
                break
        return _refuse(
            RefusalReason.UNSUPPORTED,
            "pure-phase-property-absent",
            quantity=quantity,
            origin=origin,
            extra={"engine": engine.value, "property": prop_name, "absence": absence},
        )
    value = as_decimal(str(raw))
    anchor_notice = None
    call_evidence = f"pure-phase:{engine.value}:{symbol}:T={temperature_K}"
    if t_ref_K is not None and t_ref_K != _ENGINE_ENTHALPY_ANCHOR_K:
        correction = _anchor_correction_J(
            getattr(second, "H_J_mol", None),
            None if t_ref_props is None else getattr(t_ref_props, "H_J_mol", None),
            getattr(second, "Cp_J_K_mol", None),
            t_ref_K,
        )
        if correction is None:
            extra = {
                "engine": engine.value,
                "actual_anchor": declared_anchor,
                "T_ref_K": format(t_ref_K.normalize(), "f"),
            }
            if h_call_failure is not None:
                extra["H_call_at_T_ref"] = "failed"
                extra["H_call_detail"] = h_call_failure
            return _refuse(
                RefusalReason.UNSUPPORTED,
                "pure-phase-enthalpy-anchor-no-H-or-Cp",
                quantity=quantity,
                origin=origin,
                extra=extra,
            )
        correction_J, term = correction
        if h_call_failure is not None and term == "engine-Cp":
            term = f"{term} after a failed H call ({h_call_failure})"
        value += correction_J / Decimal(1000)
        call_evidence += f":T_ref={format(t_ref_K.normalize(), 'f')}"
        anchor_notice = Notice(
            kind=NoticeKind.OUT_OF_CERTIFIED_BAND,
            affected_quantities=(quantity,),
            reason=(
                f"reference-anchor-offset: declared={declared_anchor}; "
                f"correction_J_mol={format(correction_J, 'f')}; "
                f"authority={Authority.BRIDGE.value}; term={term}"
            ),
            origin=origin,
            band="298.15 K",
            authority=Authority.BRIDGE,
            original=correction_J,
        )
    if not value.is_finite():
        return _refuse(
            RefusalReason.METRIC_DOMAIN,
            "nonfinite-engine-value",
            quantity=quantity,
            origin=origin,
            extra={"engine": engine.value},
        )
    notices = _unrequested_phase_notices(props, second, quantity, origin, t_ref_props)
    phase_notice = _phase_default_notice(resolution, quantity, origin=origin)
    if phase_notice is not None:
        notices = notices + (phase_notice,)
    if anchor_notice is not None:
        notices = notices + (anchor_notice,)
    if assumed_pressure:
        call_evidence += ":P_bar=1:assumed"
        if quantity is Quantity.H_MINUS_H298:
            bound_J, bound_term = _pressure_effect_bound_J(props, second, t_ref_props)
            pressure_reason = (
                "standard-pressure-assumed: declared=unknown; "
                f"pressure_bar=1; bound_J_mol_per_bar={format(bound_J, 'f')}; "
                f"authority={Authority.BRIDGE.value}; term={bound_term}"
            )
            pressure_original = bound_J
        else:
            # Enthalpy bound only. Cp and S need alpha or d²V/dT², which
            # these property objects do not carry. The value stays the
            # 1 bar engine value.
            pressure_reason = (
                "standard-pressure-assumed: declared=unknown; "
                f"pressure_bar=1; authority={Authority.BRIDGE.value}; term=omitted"
            )
            pressure_original = None
        notices = notices + (
            Notice(
                kind=NoticeKind.OUT_OF_CERTIFIED_BAND,
                affected_quantities=(quantity,),
                reason=pressure_reason,
                origin=origin,
                band="1 bar",
                authority=Authority.BRIDGE,
                original=pressure_original,
            ),
        )
    return ThermoAttempt(
        value=value,
        unit=QUANTITY_UNITS[quantity],
        authority=Authority.BRIDGE,
        notices=notices,
        refusal_reason=None,
        refusal_detail={},
        call_evidence=call_evidence,
        _phase_resolution=resolution,
    )


def _janaf_catalog_standard_pressure_Pa() -> Decimal | None:
    """Published JANAF p° from the generator that writes the catalog identity.

    None when that constant cannot be read. Callers refuse rather than
    substitute another 1 bar literal.
    """

    try:
        from simulator.battery.generators.janaf import STANDARD_PRESSURE_PA
    except Exception:  # noqa: BLE001 - catalog constant may be unimportable
        return None
    if isinstance(STANDARD_PRESSURE_PA, Decimal) and STANDARD_PRESSURE_PA > 0:
        return STANDARD_PRESSURE_PA
    return None


def _printed_entropy_shift(identity: Identity) -> tuple[Decimal | None, str | None]:
    """Catalog S moved onto the observation pressure, or a refusal detail."""

    catalog_pressure = _janaf_catalog_standard_pressure_Pa()
    if catalog_pressure is None:
        return None, "janaf-catalog-standard-pressure-unknown"
    printed = identity.standard_pressure_Pa
    if not isinstance(printed, State) or not printed.is_value or printed.value is None:
        return None, "standard-pressure-unknown"
    printed_pressure = as_decimal(printed.value)
    if printed_pressure <= 0:
        return None, "standard-pressure-transform-pressure-nonpositive"
    return (
        ideal_gas_entropy_pressure_shift_J_per_mol_K(catalog_pressure, printed_pressure),
        None,
    )


def _apply_printed_entropy_shift(
    value: Decimal,
    identity: Identity,
    *,
    quantity: Quantity,
    origin: str,
    call_evidence: str,
) -> tuple[Decimal, ThermoAttempt | None]:
    """S on the printed pressure, or a refusal. Other quantities are unchanged.

    Equal catalog and printed pressures return ``value`` itself. Adding the
    zero shift changes the Decimal exponent, and the 1 bar pins compare the
    returned object. A different printed pressure adds
    ``ideal_gas_entropy_pressure_shift_J_per_mol_K``.
    """

    if quantity is not Quantity.S:
        return value, None
    shift, why = _printed_entropy_shift(identity)
    if shift is None:
        reason = (
            RefusalReason.ATTEMPTED_UNAVAILABLE
            if why == "janaf-catalog-standard-pressure-unknown"
            else RefusalReason.IDENTITY_UNKNOWN
        )
        return value, _refuse(
            reason,
            why or "standard-pressure-unknown",
            quantity=quantity,
            origin=origin,
            extra={"engine": Engine.VAPOROCK.value},
            call_evidence=call_evidence,
        )
    if shift == 0:
        return value, None
    shifted = value + shift
    if not shifted.is_finite():
        return value, _refuse(
            RefusalReason.METRIC_DOMAIN,
            "nonfinite-engine-value",
            quantity=quantity,
            origin=origin,
            extra={"engine": Engine.VAPOROCK.value},
            call_evidence=call_evidence,
        )
    return shifted, None


def _unrequested_phase_notices(
    props: object,
    second: object | None,
    quantity: Quantity,
    origin: str,
    extra: object | None = None,
) -> tuple[Notice, ...]:
    """Carry ignored-token diagnostics onto the attempt.

    The parser owns the sentence. Stencil, status, and lambda warnings
    stay on the property result and are not scoring notices. The enthalpy
    anchor is a second property read; its diagnostics are included.
    """

    from simulator.melt_backend.magemin import _unrelated_gbase_nonfinite_notes

    texts: list[str] = []
    for source in (props, second, extra):
        if source is None:
            continue
        warnings = getattr(source, "warnings", ()) or ()
        for text in _unrelated_gbase_nonfinite_notes(tuple(warnings)):
            if text not in texts:
                texts.append(text)
    return tuple(
        Notice(
            kind=NoticeKind.UNREQUESTED_PHASE_NONFINITE,
            affected_quantities=(quantity,),
            reason=text,
            origin=origin,
        )
        for text in texts
    )


_JANAF_TABLE_NOTICE = (
    "Shomate segment does not cover T; JANAF tabulated values used"
)
_VAPOROCK_GAS_NOT_ADMISSIBLE = "vaporock-gas-thermo-not-admissible"


def _vaporock_cp_s_admissible(heat_capacity: Decimal, entropy: Decimal) -> bool:
    """Cp > 0 and S > 0. Shared by the full gate and an unverified H row."""

    return (
        heat_capacity.is_finite()
        and heat_capacity > 0
        and entropy.is_finite()
        and entropy > 0
    )


def _vaporock_gas_thermo_admissible(
    heat_capacity: Decimal,
    entropy: Decimal,
    enthalpy: Decimal,
) -> bool:
    """Cp > 0, S > 0, and a finite H−H298.

    One gate for a verified in-band Shomate row and the tabulated gas read.
    A negative enthalpy increment below 298.15 K is finite and is kept.
    An unverified Shomate H term never reaches this predicate: that H−H298
    request refuses, and Cp and S are gated by `_vaporock_cp_s_admissible`.
    """

    return _vaporock_cp_s_admissible(heat_capacity, entropy) and enthalpy.is_finite()


def _refuse_inadmissible_vaporock_gas(
    quantity: Quantity,
    *,
    origin: str,
    species_name: str,
    call_evidence: str,
) -> ThermoAttempt:
    return _refuse(
        RefusalReason.METRIC_DOMAIN,
        _VAPOROCK_GAS_NOT_ADMISSIBLE,
        quantity=quantity,
        origin=origin,
        extra={"engine": Engine.VAPOROCK.value, "species": species_name},
        call_evidence=call_evidence,
    )


def _locator_table_id(observation: Observation) -> str:
    locator = observation.locator
    if locator is None:
        return ""
    table = locator.table or locator.record
    return "" if table is None else str(table).strip()


def _b1259_element_reference_phase_refusal(
    observation: Observation,
    identity: Identity,
    quantity: Quantity,
    *,
    origin: str,
) -> ThermoAttempt | None:
    if quantity is not Quantity.S:
        return None
    phase_protocol = SOURCE_DECLARATIONS.get(observation.source_id or "", {}).get(
        "element_reference_phase_protocol"
    )
    if phase_protocol is None or phase_protocol.value != "b1259":
        return None
    from simulator.battery.generators.usgs_b1259 import (
        _is_element_reference_state_record_id,
    )

    source_record = _locator_table_id(observation)
    if not _is_element_reference_state_record_id(
        source_record, identity.species.formula
    ):
        return None
    observed_phase = phase_token(identity.species)
    if observed_phase is Phase.G:
        return None
    return _refuse(
        RefusalReason.ELEMENT_REFERENCE_STATE_PHASE_IDENTITY_MISMATCH,
        "element-reference-state-phase-identity-mismatch",
        quantity=quantity,
        origin=origin,
        extra={
            "engine": Engine.VAPOROCK.value,
            "species": identity.species.formula,
            "observation_phase": (
                None if observed_phase is None else observed_phase.value
            ),
        },
    )


_B677_H298_TEMPERATURES = (Decimal("298"), Decimal("298.15"))


@lru_cache(maxsize=None)
def _b677_printed_ideal_gas_h298(source_path: str, formula: str, table_id: str) -> bool:
    """True when this B677 record prints the ideal-gas enthalpy zero.

    Chapter 1 says a table headed as an ideal gas uses that gas as H298,
    and those tables print H°−H°298 = 0 at 298 K
    (pankratz-1984-usbm-b677-p001-p040.md:285-287). The combined K(c,l,g)
    heading does not say ideal; its 298 K zero is the crystal.
    ``table_id`` has to be the one JANAF gas table for ``formula``.
    """

    from simulator.battery.generators.janaf import _janaf_gas_table_ids

    if _janaf_gas_table_ids().get(formula, ()) != (table_id,):
        return False
    norm = source_path.replace("\\", "/")
    if f"{B677_SOURCE_ID}/records/" not in norm or not norm.endswith(".json"):
        return False
    from simulator.battery.migrate import (
        REPO_ROOT,
        compilation_column_series_from_record,
    )

    path = Path(norm)
    if not path.is_file():
        path = REPO_ROOT / norm.lstrip("/")
    if not path.is_file():
        return False
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, Mapping):
        return False
    token = loaded.get("formula_token")
    if isinstance(token, Mapping) and token.get("value") not in (None, ""):
        published = str(token["value"])
    else:
        published = str(loaded.get("formula_as_published") or "")
    if published != formula:
        return False
    heading = str(loaded.get("name_as_published") or "")
    if not heading:
        heading = str(loaded.get("name_heading_raw") or "")
    if "ideal" not in heading.casefold():
        return False
    series = next(
        (
            item
            for item in compilation_column_series_from_record(loaded)
            if item.quantity is Quantity.H_MINUS_H298
        ),
        None,
    )
    if series is None or not series.value.series:
        return False
    zeros = [
        value
        for temperature, value in series.value.series
        if as_decimal(temperature) in _B677_H298_TEMPERATURES
    ]
    return len(zeros) == 1 and zeros[0] == 0


def _tabulated_gas_basis_matches(
    observation: Observation, formula: str, table_id: str
) -> bool:
    """The gas table is this observation's own species, phase, and reference basis.

    A JANAF row matches only its own table id. Mg-001 above the boiling
    point is the gas on the condensed 298.15 K zero; Mg-005 is the ideal-gas
    zero. A non-JANAF row matches only when its source-specific reference
    owner establishes that the 298.15 K reference is this ideal gas. B1259
    matches a record whose phase string is one ideal-gas span over the whole
    grid and whose 298.15 K H−H298 cell is 0. A B677 row matches when its
    record heading prints an ideal gas, its 298 K H−H298 cell is 0, and
    ``formula`` is that one JANAF gas table. Neither predicate admits the
    combined K(c,l,g) table or a reference-state table that is crystal at
    298.15 K, including temperatures where the stable phase has become gas.
    H−H298 is the only quantity that calls this. Cp and S do not.
    """

    if _is_janaf_compilation_observation(observation, None):
        return _locator_table_id(observation) == table_id
    source_id = observation.source_id or ""
    from simulator.battery.generators.usgs_b1259 import (
        reference_enthalpy_zero_is_ideal_gas as b1259_ideal_gas,
        reference_enthalpy_zero_is_ideal_gas_span as b1259_ideal_gas_span,
    )
    from simulator.battery.generators.usgs_b1452 import (
        reference_enthalpy_zero_is_ideal_gas as b1452_ideal_gas,
    )

    enthalpy_protocol = SOURCE_DECLARATIONS.get(source_id, {}).get(
        "reference_enthalpy_zero_protocol"
    )
    if enthalpy_protocol is not None and enthalpy_protocol.value == "b1259":
        return b1259_ideal_gas(formula) or b1259_ideal_gas_span(
            _locator_table_id(observation)
        )
    if enthalpy_protocol is not None and enthalpy_protocol.value == "b1452":
        return b1452_ideal_gas(formula)
    b677_enthalpy_zero = SOURCE_DECLARATIONS.get(source_id, {}).get(
        "ideal_gas_enthalpy_zero"
    )
    if b677_enthalpy_zero is not None and b677_enthalpy_zero.value is True:
        # B677 defines H°T−H°298 as the integral of Cp° from 298.15 K, and
        # says that for a table headed ideal gas, H298 is that gas rather
        # than the stable condensed phase (p001-p040.md:223,259,285-287).
        locator = observation.locator
        source_path = (
            ""
            if locator is None or locator.source_path is None
            else str(locator.source_path)
        )
        return _b677_printed_ideal_gas_h298(source_path, formula, table_id)
    return False


# Printed H−H298 is kJ/mol. 1 kJ/mol is under the smallest stored |H| that
# separates the two candidates on this catalog (CaO, 43.9 kJ/mol) and over
# the worst residual of a row that is still that printed enthalpy (Ca(g)
# at 6000 K, 0.994 kJ/mol).
_SHOMATE_ENTHALPY_TOLERANCE_KJ = Decimal("1")
_SHOMATE_H_UNVERIFIED = "shomate_enthalpy_normalisation_unverified"
_SHOMATE_COEF_FIELDS = ("T_min", "T_max", "A", "B", "C", "D", "E", "F", "G", "H")


def _vaporock_gas_basis_refusal(
    observation: Observation,
    formula: str,
    table_id: str,
    quantity: Quantity,
    *,
    origin: str,
    species_name: str,
    call_evidence: str,
    coefficient_interval: str,
) -> ThermoAttempt | None:
    """One basis gate for the in-band row and the tabulated read.

    Species, neutral charge, declared gas phase, and mol-species basis
    are the caller's checks, before this function and before either
    branch. H−H298 still requires this observation's enthalpy zero.
    Cp does not carry that zero. S moves to the printed pressure. None means
    this quantity may be answered from the gas table.
    """

    # Cp = (dH/dT)p is independent of the H origin.
    # S is shifted onto the printed pressure after a value is read.
    # H−H298 carries the 298.15 K zero.
    if quantity is Quantity.CP or quantity is Quantity.S:
        return None
    if _tabulated_gas_basis_matches(observation, formula, table_id):
        return None
    declared = None
    if isinstance(observation.identity, Identity):
        declared = phase_token(observation.identity.species)
    return _refuse(
        RefusalReason.IDENTITY_MISMATCH,
        "tabulated_table_basis_mismatch",
        quantity=quantity,
        origin=origin,
        extra={
            "engine": Engine.VAPOROCK.value,
            "species": species_name,
            "observation_table": _locator_table_id(observation),
            "observation_phase": None if declared is None else declared.value,
            "gas_table": table_id,
            "gas_phase": Phase.G.value,
            "coefficient_interval": coefficient_interval,
            "branch": "shomate" if coefficient_interval == "inside" else "table",
        },
        call_evidence=call_evidence,
    )


def _shomate_row_key(row) -> tuple[float, ...]:
    return tuple(float(row[name]) for name in _SHOMATE_COEF_FIELDS)


_JANAF_EVALUATOR_ERRORS = frozenset(
    {
        "ArithmeticError",
        "FloatingPointError",
        "OverflowError",
        "TypeError",
        "ValueError",
        "ZeroDivisionError",
    }
)


def _classify_shomate_enthalpy_form(
    runner, species_name: str, row_number: int, row, table_id: str
) -> str:
    """``subtract_H``, ``through_F``, or ``unverified`` for one coefficient row.

    NIST Shomate, t = T/1000, with Cp and S in J/(mol·K) and H−H298 in kJ/mol:
    Cp = A + Bt + Ct² + Dt³ + E/t²,
    S = A ln t + Bt + Ct²/2 + Dt³/3 − E/(2t²) + G,
    H−H298 = At + Bt²/2 + Ct³/3 + Dt⁴/4 − E/t + F − H.
    VapoRock ``_janaf_dH`` returns that polynomial through +F and does not
    subtract the stored H. The rows do not share one meaning for H.

    Each printed ``enthalpy_increment`` node with T_min < T <= T_max is
    compared to both candidates after ``as_decimal(str(float(raw)))``.
    That is the conversion a returned value uses, and both sides are
    kJ/mol, so nothing is rescaled. ``subtract_H`` when the NIST form
    stays within 1 kJ/mol at every such node, including when both
    candidates do (the stored H does not move the value). ``through_F``
    when only the polynomial through F does. Otherwise the row's H term
    is unverified.

    K(g) on (1039.54, 1800] at 1200 K: through F is 107.74615257813333
    and minus H = 88.99996 is 18.746192578133332, against printed K-005
    18.746. O2(g) on (700, 2000] at 800 K: through F is
    15.835631675866665 against printed O-029 15.835; subtracting
    H = −48.593 yields 64.42863167586667. Co(g), Mn(g), and Ni(g) store
    H = 0 and miss the printed enthalpy by hundreds of kJ/mol.
    """

    from simulator.battery.generators.janaf import _cached_table_property_points

    try:
        points = _cached_table_property_points(table_id, "enthalpy_increment")[0]
        # A bad bound is unverified before any node. The interval test is
        # `_janaf_row_contains`; these reads only fail the row closed.
        float(row["T_min"])
        float(row["T_max"])
        h_coef = float(row["H"])
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return "unverified"
    subtract_ok = True
    through_ok = True
    saw = False
    tolerance = _SHOMATE_ENTHALPY_TOLERANCE_KJ
    for temperature, printed in points:
        node = float(temperature)
        if not _janaf_row_contains(node, row):
            continue
        saw = True
        try:
            raw = _janaf_evaluation(
                runner, species_name, row_number, node, fields=("dH",)
            )["dH"]
            through = as_decimal(str(float(raw)))
            subtract = as_decimal(str(float(raw - h_coef)))
        except NativeError as exc:
            if exc.native_type in _JANAF_EVALUATOR_ERRORS:
                return "unverified"
            raise
        except (TypeError, ValueError, ArithmeticError, OverflowError):
            return "unverified"
        if (
            not subtract.is_finite()
            or abs(subtract - printed) > tolerance
        ):
            subtract_ok = False
        if not through.is_finite() or abs(through - printed) > tolerance:
            through_ok = False
    if not saw or not (subtract_ok or through_ok):
        return "unverified"
    if subtract_ok:
        return "subtract_H"
    return "through_F"


def _shomate_enthalpy_form(
    runner, species_name: str, row_number: int, row, table_id: str
) -> str:
    """Cached row convention. The cache key is the coefficient row, not T."""

    cache = getattr(_shomate_enthalpy_form, "_cache", None)
    if cache is None:
        cache = {}
        setattr(_shomate_enthalpy_form, "_cache", cache)
    try:
        key = (table_id, _shomate_row_key(row))
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return "unverified"
    form = cache.get(key)
    if form is None:
        form = _classify_shomate_enthalpy_form(
            runner, species_name, row_number, row, table_id
        )
        cache[key] = form
    return form


def _vaporock_tabulated_gas_attempt(
    formula: str,
    quantity: Quantity,
    temperature_K: Decimal,
    *,
    observation: Observation,
    origin: str,
    species_name: str,
    call_evidence: str,
) -> ThermoAttempt:
    """Outside every Shomate row, read the neutral gas JANAF table or refuse.

    The table's in-grid value is BRIDGE, the same authority as an in-range
    JANAF fusion read in this module. The table document has no separate
    authority field. This is not an extrapolated Shomate continuation.
    The gas may be a phase-g table or a reference-phase gas already marked
    by `_FIXED_REFERENCE_PHASES` (O2 is O-029). The caller already applied
    `_vaporock_gas_basis_refusal`: Cp uses neither the enthalpy zero nor
    standard pressure, H−H298 uses the enthalpy zero, and S is not refused
    there. This function does not apply that gate again. S is then moved
    onto the printed pressure by `_apply_printed_entropy_shift`.
    `_vaporock_gas_thermo_admissible` is the same numeric gate as a
    verified in-band row, and it sees the unshifted entropy.
    """

    from simulator.battery.generators.janaf import janaf_tabulated_gas_thermo

    table_formula = formula[:-3] if formula.endswith("(g)") else formula
    try:
        sample = janaf_tabulated_gas_thermo(table_formula, temperature_K)
    except ValueError as exc:
        text = str(exc)
        extra = {"engine": Engine.VAPOROCK.value, "species": species_name}
        if text.startswith("ambiguous JANAF gas tables"):
            return _refuse(
                RefusalReason.IDENTITY_INCOMPLETE,
                "vaporock-janaf-gas-table-ambiguous",
                quantity=quantity,
                origin=origin,
                extra=extra,
                call_evidence=call_evidence,
            )
        if (
            text.startswith("no JANAF gas table")
            or "outside the JANAF table range" in text
            or "fewer than two" in text
        ):
            # Same refusal the in-band selector used when no row contained T.
            return _refuse(
                RefusalReason.UNSUPPORTED,
                "vaporock-temperature-outside-janaf-row",
                quantity=quantity,
                origin=origin,
                extra=extra,
                call_evidence=call_evidence,
            )
        if "missing grid node" in text or "duplicate temperature" in text:
            return _refuse(
                RefusalReason.UNSUPPORTED,
                "vaporock-janaf-table-gap",
                quantity=quantity,
                origin=origin,
                extra=extra,
                call_evidence=call_evidence,
            )
        return _refuse(
            RefusalReason.ATTEMPTED_UNAVAILABLE,
            "vaporock-janaf-table-unreadable",
            quantity=quantity,
            origin=origin,
            extra={**extra, "detail": text},
            call_evidence=call_evidence,
        )

    heat_capacity = sample.heat_capacity
    entropy = sample.entropy
    enthalpy = sample.enthalpy_increment
    if not _vaporock_gas_thermo_admissible(heat_capacity, entropy, enthalpy):
        return _refuse_inadmissible_vaporock_gas(
            quantity,
            origin=origin,
            species_name=species_name,
            call_evidence=call_evidence,
        )
    value = {
        Quantity.CP: heat_capacity,
        Quantity.S: entropy,
        Quantity.H_MINUS_H298: enthalpy,
    }[quantity]
    evidence = (
        f"{call_evidence}:branch=table:coefficient_interval=outside:"
        f"janaf_table_id={sample.table_id}"
    )
    if quantity is Quantity.S:
        identity = observation.identity
        if not isinstance(identity, Identity):
            return _refuse(
                RefusalReason.IDENTITY_UNKNOWN,
                "standard-pressure-unknown",
                quantity=quantity,
                origin=origin,
                extra={"engine": Engine.VAPOROCK.value, "species": species_name},
                call_evidence=evidence,
            )
        value, refusal = _apply_printed_entropy_shift(
            value,
            identity,
            quantity=quantity,
            origin=origin,
            call_evidence=evidence,
        )
        if refusal is not None:
            return refusal
    return ThermoAttempt(
        value=value,
        unit=QUANTITY_UNITS[quantity],
        authority=Authority.BRIDGE,
        notices=(
            Notice(
                kind=NoticeKind.DERIVATION_USES_COMPILATION,
                affected_quantities=(quantity,),
                reason=f"{_JANAF_TABLE_NOTICE}; table_id={sample.table_id}",
                origin=origin,
                band=(
                    f"[{_decimal_token(sample.low_K)}, "
                    f"{_decimal_token(sample.high_K)}] K"
                ),
                authority=Authority.BRIDGE,
            ),
        ),
        refusal_reason=None,
        refusal_detail={},
        call_evidence=evidence,
    )


def _vaporock_gas_phase_capability(identity: Identity) -> bool | None:
    """VapoRock's gas-only branch; None means the phase is unresolved."""

    if identity.species is None:
        return None
    phase = phase_token(identity.species)
    return None if phase is None else phase is Phase.G


def _vaporock_gas_attempt(
    observation: Observation,
    identity: Identity,
    quantity: Quantity,
    temperature_K: Decimal,
    *,
    origin: str,
) -> ThermoAttempt:
    if (
        identity.species is None
        or quantity not in _engine_thermo_quantities(Engine.VAPOROCK)
    ):
        return _refuse(
            RefusalReason.UNSUPPORTED,
            "engine-thermo-does-not-emit",
            quantity=quantity,
            origin=origin,
            extra={"engine": Engine.VAPOROCK.value},
        )
    phase_resolution = _resolve_symbol(
        Engine.VAPOROCK,
        identity,
        origin=origin,
        source_table_id=(
            observation.locator.table
            if observation.locator is not None
            and source_rule_enabled(observation.source_id, "janaf_phase_table_id")
            else None
        ),
        temperature_K=temperature_K,
    )
    if phase_resolution.defaulted and phase_resolution.phase is not Phase.G:
        return _refuse(
            RefusalReason.UNSUPPORTED,
            "engine-thermo-does-not-emit",
            quantity=quantity,
            origin=origin,
            extra={"engine": Engine.VAPOROCK.value},
        )
    phase_refusal = _b1259_element_reference_phase_refusal(
        observation, identity, quantity, origin=origin
    )
    if phase_refusal is not None:
        return phase_refusal
    if phase_resolution.phase is not Phase.G:
        return _refuse(
            RefusalReason.UNSUPPORTED,
            "engine-thermo-does-not-emit",
            quantity=quantity,
            origin=origin,
            extra={"engine": Engine.VAPOROCK.value},
        )
    if (
        not isinstance(identity.per, State)
        or not identity.per.is_value
        or identity.per.value is not PerBasis.MOL_SPECIES
    ):
        return _refuse(
            RefusalReason.IDENTITY_UNKNOWN,
            "vaporock-gas-thermo-requires-mol-species-basis",
            quantity=quantity,
            origin=origin,
        )

    charge = identity.species.charge
    if not isinstance(charge, State) or not charge.is_value:
        return _refuse(
            RefusalReason.IDENTITY_UNKNOWN,
            "vaporock-gas-charge-unknown",
            quantity=quantity,
            origin=origin,
        )
    if as_decimal(charge.value) != 0:
        return _refuse(
            RefusalReason.OUTSIDE_SUPPORTED_SPECIES,
            "vaporock-charged-species-not-in-janaf-table",
            quantity=quantity,
            origin=origin,
            extra={"engine": Engine.VAPOROCK.value, "charge": str(charge.value)},
        )

    formula = identity.species.formula
    species_name = formula if formula.endswith("(g)") else f"{formula}(g)"
    try:
        runner = _janaf_runner()
        species_rows, module_path = _janaf_species_rows(runner, species_name)
        provenance = _vaporock_gas_provenance(module_path)
    except Exception as exc:  # noqa: BLE001 - optional engine runner boundary
        return _janaf_unavailable_refusal(
            exc,
            quantity,
            origin,
            call_evidence="vaporock-janaf-provenance-unavailable",
        )

    call_evidence = (
        f"vaporock-janaf-implementation-fidelity:{species_name}:"
        f"T={temperature_K}:{provenance}"
    )
    if species_rows is None:
        return _refuse(
            RefusalReason.OUTSIDE_SUPPORTED_SPECIES,
            "vaporock-species-not-in-janaf-table",
            quantity=quantity,
            origin=origin,
            extra={"engine": Engine.VAPOROCK.value, "species": species_name},
            call_evidence=call_evidence,
        )

    temperature = float(temperature_K)
    covered, row_number = _janaf_selection(temperature, species_rows)
    # Containing-row selection is not an answer. One basis gate runs before
    # either branch returns a number, and its axes depend on the quantity.
    # Do not continue a Shomate row: Cr(g)
    # at 500 K on that polynomial is about −49 J/(mol·K); the gas table's
    # own 500 K node is 20.786.
    from simulator.battery.generators.janaf import _janaf_gas_table_ids

    table_formula = formula[:-3] if formula.endswith("(g)") else formula
    table_ids = _janaf_gas_table_ids().get(table_formula, ())
    coefficient_interval = "inside" if covered else "outside"
    if len(table_ids) != 1:
        # No Shomate number without the one gas table the basis gate names.
        if not table_ids:
            return _refuse(
                RefusalReason.UNSUPPORTED,
                "vaporock-temperature-outside-janaf-row",
                quantity=quantity,
                origin=origin,
                extra={
                    "engine": Engine.VAPOROCK.value,
                    "species": species_name,
                    "coefficient_interval": coefficient_interval,
                    "branch": "shomate" if covered else "table",
                },
                call_evidence=call_evidence,
            )
        return _refuse(
            RefusalReason.IDENTITY_INCOMPLETE,
            "vaporock-janaf-gas-table-ambiguous",
            quantity=quantity,
            origin=origin,
            extra={
                "engine": Engine.VAPOROCK.value,
                "species": species_name,
                "coefficient_interval": coefficient_interval,
                "branch": "shomate" if covered else "table",
            },
            call_evidence=call_evidence,
        )
    table_id = table_ids[0]
    basis_refusal = _vaporock_gas_basis_refusal(
        observation,
        table_formula,
        table_id,
        quantity,
        origin=origin,
        species_name=species_name,
        call_evidence=call_evidence,
        coefficient_interval=coefficient_interval,
    )
    if basis_refusal is not None:
        return basis_refusal
    if not covered:
        attempt = _vaporock_tabulated_gas_attempt(
            formula,
            quantity,
            temperature_K,
            observation=observation,
            origin=origin,
            species_name=species_name,
            call_evidence=call_evidence,
        )
        if attempt.value is None:
            return attempt
        phase_notice = _phase_default_notice(
            phase_resolution, quantity, origin=origin
        )
        return replace(
            attempt,
            notices=(
                attempt.notices
                if phase_notice is None
                else attempt.notices + (phase_notice,)
            ),
            _phase_resolution=phase_resolution,
        )
    if row_number is None:
        return _refuse(
            RefusalReason.IDENTITY_INCOMPLETE,
            "vaporock-janaf-interval-ambiguous",
            quantity=quantity,
            origin=origin,
            extra={
                "engine": Engine.VAPOROCK.value,
                "species": species_name,
                "coefficient_interval": coefficient_interval,
                "branch": "shomate",
            },
            call_evidence=call_evidence,
        )
    row = species_rows[row_number]

    # Cp uses the selected row. S uses VapoRock's 1 bar fit, then
    # `_apply_printed_entropy_shift` moves it onto the printed pressure.
    # H−H298 uses the row's verified convention
    # (`_classify_shomate_enthalpy_form`): subtract the
    # stored H, or keep the polynomial through F. A returned value is
    # as_decimal(str(float(raw))). When the convention is verified, Cp, S,
    # and H are gated together. When it is not, H−H298 refuses and Cp and
    # S are gated on their own.
    try:
        t = temperature / 1000.0
        raw_cp = (
            row["A"]
            + row["B"] * t
            + row["C"] * t**2
            + row["D"] * t**3
            + row["E"] / t**2
        )
        evaluation = _janaf_evaluation(
            runner, species_name, row_number, temperature
        )
        raw_s = evaluation["S"]
        raw_through = evaluation["dH"]
        raw_subtract = raw_through - row["H"]
        heat_capacity = as_decimal(str(float(raw_cp)))
        entropy = as_decimal(str(float(raw_s)))
        enthalpy_through = as_decimal(str(float(raw_through)))
        enthalpy_subtract = as_decimal(str(float(raw_subtract)))
        form = _shomate_enthalpy_form(
            runner, species_name, row_number, row, table_id
        )
    except RunnerError as exc:
        return _janaf_unavailable_refusal(
            exc, quantity, origin, call_evidence=call_evidence
        )
    except Exception as exc:  # noqa: BLE001 - optional engine evaluator boundary
        return _refuse(
            RefusalReason.ATTEMPTED_UNAVAILABLE,
            "vaporock-janaf-evaluation-unavailable",
            quantity=quantity,
            origin=origin,
            extra={"engine": Engine.VAPOROCK.value, "detail": str(exc)},
            call_evidence=call_evidence,
        )
    if form == "subtract_H":
        enthalpy = enthalpy_subtract
    elif form == "through_F":
        enthalpy = enthalpy_through
    else:
        enthalpy = None
    if form == "unverified":
        if not _vaporock_cp_s_admissible(heat_capacity, entropy):
            return _refuse_inadmissible_vaporock_gas(
                quantity,
                origin=origin,
                species_name=species_name,
                call_evidence=call_evidence,
            )
        if quantity is Quantity.H_MINUS_H298:
            extra = {
                "engine": Engine.VAPOROCK.value,
                "species": species_name,
                "gas_table": table_id,
                "coefficient_interval": "inside",
                "branch": "shomate",
                "enthalpy_form": "unverified",
            }
            if enthalpy_subtract.is_finite():
                extra["green_subtract_H"] = _decimal_token(enthalpy_subtract)
            return _refuse(
                RefusalReason.UNSUPPORTED,
                _SHOMATE_H_UNVERIFIED,
                quantity=quantity,
                origin=origin,
                extra=extra,
                call_evidence=call_evidence,
            )
        value = {Quantity.CP: heat_capacity, Quantity.S: entropy}[quantity]
    else:
        assert enthalpy is not None
        if not _vaporock_gas_thermo_admissible(heat_capacity, entropy, enthalpy):
            return _refuse_inadmissible_vaporock_gas(
                quantity,
                origin=origin,
                species_name=species_name,
                call_evidence=call_evidence,
            )
        value = {
            Quantity.CP: heat_capacity,
            Quantity.S: entropy,
            Quantity.H_MINUS_H298: enthalpy,
        }[quantity]
    evidence = (
        f"{call_evidence}:branch=shomate:coefficient_interval=inside:"
        f"enthalpy_form={form}:gas_table={table_id}"
    )
    if quantity is Quantity.H_MINUS_H298 and form == "through_F":
        evidence = (
            f"{evidence}:green_subtract_H={_decimal_token(enthalpy_subtract)}"
        )
    if quantity is Quantity.S:
        value, refusal = _apply_printed_entropy_shift(
            value,
            identity,
            quantity=quantity,
            origin=origin,
            call_evidence=evidence,
        )
        if refusal is not None:
            return refusal
    notices = ()
    phase_notice = _phase_default_notice(phase_resolution, quantity, origin=origin)
    if phase_notice is not None:
        notices = (phase_notice,)
    return ThermoAttempt(
        value=value,
        unit=QUANTITY_UNITS[quantity],
        authority=Authority.BRIDGE,
        notices=notices,
        refusal_reason=None,
        refusal_detail={},
        call_evidence=evidence,
        _phase_resolution=phase_resolution,
    )


def predict_thermo_attempt(
    engine: Engine,
    observation: Observation,
    *,
    invoke_pure_phase: bool = True,
    pure_phase: Callable | None = None,
) -> ThermoAttempt:
    """Thermochemistry from that engine's own thermo, or a typed refusal.

    Internal-analytical uses the Ellingham fit (JANAF-4th refit).
    ThermoEngine and MAGEMin use pure-phase Cp, S, and H−H298.
    Apparent G is not ΔfG(T) and is refused. Other engines have no
    thermochemistry branch. A refusal carries no numeric value.
    """

    identity = observation.identity
    origin = observation.observation_id
    quantity = quantity_token(identity) if isinstance(identity, Identity) else None
    try:
        refuse_proprietary_engine_use(engine, mode="surrogate_fitting")
    except ProprietaryEngineRefusal as exc:
        return _refuse(
            exc.reason,
            exc.code,
            quantity=quantity or Quantity.DELTA_FG,
            origin=origin,
            extra={"engine": engine.value},
        )
    if not isinstance(identity, Identity) or quantity is None:
        return _refuse(
            RefusalReason.IDENTITY_UNKNOWN,
            "quantity-unknown",
            quantity=Quantity.DELTA_FG,
            origin=origin,
        )
    if quantity not in _THERMO_QUANTITIES and not (
        engine is Engine.NASA_CEA_9 and quantity is Quantity.P_SAT
    ):
        return _refuse(
            RefusalReason.UNSUPPORTED,
            "quantity-not-thermochemistry",
            quantity=quantity,
            origin=origin,
        )
    temperature = identity.temperature_K
    if not isinstance(temperature, State) or not temperature.is_value or temperature.value is None:
        return _refuse(
            RefusalReason.IDENTITY_UNKNOWN,
            "temperature-unknown",
            quantity=quantity,
            origin=origin,
        )
    temperature_K = as_decimal(temperature.value)
    if temperature_K <= 0:
        return _refuse(
            RefusalReason.IDENTITY_UNKNOWN,
            "temperature-not-positive",
            quantity=quantity,
            origin=origin,
        )
    if quantity in FORMATION_QUANTITIES:
        reaction = _explicit_reaction(identity)
        if reaction is not None:
            exclusion = _definitional_identity_exclusion(
                identity,
                reaction,
                temperature_K,
                source_id=observation.source_id,
            )
            if exclusion is not None:
                return _exclude(exclusion, quantity=quantity, origin=origin)
    if quantity in {Quantity.ENTHALPY_OF_FUSION, Quantity.ENTROPY_OF_FUSION}:
        if engine is not Engine.INTERNAL_ANALYTICAL:
            return _refuse(
                RefusalReason.ENGINE_DOES_NOT_REPORT_FUSION,
                "engine-does-not-report-solid-and-liquid-endmembers-at-fixed-T",
                quantity=quantity,
                origin=origin,
                extra={"engine": engine.value},
            )
        if _state_value(identity.subtype) != "solid_to_liquid":
            return _refuse(
                RefusalReason.IDENTITY_INCOMPLETE,
                "fusion-transition-subtype-unknown",
                quantity=quantity,
                origin=origin,
            )
        phase = _state_value(identity.species.phase)
        if phase is None:
            return _refuse(
                RefusalReason.IDENTITY_INCOMPLETE,
                "fusion-solid-phase-unknown",
                quantity=quantity,
                origin=origin,
            )
        if phase is not Phase.CR:
            return _refuse(
                RefusalReason.IDENTITY_MISMATCH,
                "fusion-solid-phase-must-be-crystal",
                quantity=quantity,
                origin=origin,
                extra={"phase": str(getattr(phase, "value", phase))},
            )
        from simulator.battery.score import (
            _source_polymorph_is_rejected,
            _source_polymorph_is_unspecified,
        )

        source_polymorph = identity.species.polymorph
        if _source_polymorph_is_rejected(source_polymorph):
            assert source_polymorph is not None
            return _refuse(
                RefusalReason.IDENTITY_MISMATCH,
                "fusion-solid-polymorph-rejected",
                quantity=quantity,
                origin=origin,
                extra={
                    "formula": identity.species.formula,
                    "polymorph_reason": source_polymorph.reason,
                },
            )
        polymorph_unspecified = _source_polymorph_is_unspecified(source_polymorph)
        polymorph = _state_value(source_polymorph)
        alternatives: tuple[Polymorph, ...] = ()
        if polymorph_unspecified:
            from simulator.battery.generators.janaf import (
                JANAFFusionPolymorphUnavailable,
                _janaf_stable_fusion_polymorph,
            )

            try:
                polymorph, alternatives = _janaf_stable_fusion_polymorph(
                    identity.species.formula, temperature_K
                )
            except JANAFFusionPolymorphUnavailable as exc:
                return _refuse(
                    RefusalReason.IDENTITY_UNKNOWN,
                    "fusion-solid-polymorph-unknown",
                    quantity=quantity,
                    origin=origin,
                    extra={"detail": str(exc)},
                )
        if polymorph is None:
            return _refuse(
                RefusalReason.IDENTITY_UNKNOWN,
                "fusion-solid-polymorph-unknown",
                quantity=quantity,
                origin=origin,
            )
        if not isinstance(polymorph, Polymorph):
            return _refuse(
                RefusalReason.IDENTITY_MISMATCH,
                "fusion-solid-polymorph-not-closed",
                quantity=quantity,
                origin=origin,
                extra={"polymorph": str(polymorph)},
            )
        try:
            from simulator.battery.generators.janaf import (
                JANAFFusionPolymorphUnavailable,
                janaf_fusion_enthalpy,
                _janaf_fusion_entropy_with_crossing_reason,
            )

            enthalpy_J_mol, low, high, solid, liquid, hashes = janaf_fusion_enthalpy(
                identity.species.formula, temperature_K, polymorph
            )
        except JANAFFusionPolymorphUnavailable as exc:
            return _refuse(
                RefusalReason.IDENTITY_MISMATCH,
                "fusion-solid-polymorph-not-in-janaf",
                quantity=quantity,
                origin=origin,
                extra={"detail": str(exc), "formula": identity.species.formula},
            )
        except (KeyError, ValueError) as exc:
            return _refuse(
                RefusalReason.ENGINE_DOES_NOT_REPORT_FUSION,
                "JANAF-fusion-endmembers-unavailable",
                quantity=quantity,
                origin=origin,
                extra={"detail": str(exc), "formula": identity.species.formula},
            )
        authority = Authority.BRIDGE
        from simulator.battery.generators.janaf import _JANAF_POLYMORPH_BY_TABLE

        solid_polymorph = _JANAF_POLYMORPH_BY_TABLE.get(solid)
        observed_polymorph = polymorph_token(identity.species)
        if (
            not polymorph_unspecified
            and solid_polymorph is not None
            and observed_polymorph is not solid_polymorph
        ):
            return _refuse(
                RefusalReason.IDENTITY_MISMATCH,
                "fusion-solid-polymorph-mismatch",
                quantity=quantity,
                origin=origin,
                extra={
                    "engine_reference_table": solid,
                    "engine_reference_polymorph": solid_polymorph.value,
                    "observed_polymorph": (
                        None
                        if observed_polymorph is None
                        else observed_polymorph.value
                    ),
                },
            )
        if polymorph_unspecified:
            other_references = ", ".join(
                alternative.value for alternative in alternatives
            )
            notice_list = [
                Notice(
                    kind=NoticeKind.DERIVATION_USES_COMPILATION,
                    affected_quantities=(quantity,),
                    reason=(
                        "fusion_solid_polymorph_unspecified: source does not state "
                        f"a solid polymorph; predictor used {solid} "
                        f"({polymorph.value}); alternatives: "
                        f"{other_references or 'none defined at this temperature'}"
                    ),
                    origin=origin,
                    band=f"JANAF {solid}/{liquid} common range [{low}, {high}] K",
                    authority=authority,
                    certification="NIST-JANAF solid/liquid fusion reference",
                ),
            ]
        else:
            notice_list = []
        if temperature_K < low or temperature_K > high:
            authority = Authority.EXTRAPOLATED
            if polymorph_unspecified:
                notice_list[0] = replace(notice_list[0], authority=authority)
            notice_list.append(
                Notice(
                    kind=NoticeKind.OUT_OF_CERTIFIED_BAND,
                    affected_quantities=(quantity,),
                    reason="janaf_fusion_enthalpy_extrapolated",
                    origin=origin,
                    band=f"[{low}, {high}] K",
                    authority=Authority.EXTRAPOLATED,
                )
            )
        if quantity is Quantity.ENTHALPY_OF_FUSION:
            # JANAF formation enthalpies are kJ/mol; their endmember difference
            # cancels the elemental reference. Convert to the declared unit.
            predicted = enthalpy_J_mol / Decimal(1000)
        else:
            # At the JANAF crossing, ΔG=0 gives ΔS=ΔH/T_fus. Away from
            # that crossing, ΔS_fus(T) is the two curves' entropy difference.
            try:
                (
                    predicted,
                    fusion_verdict,
                    crossing_error,
                ) = _janaf_fusion_entropy_with_crossing_reason(
                    identity.species.formula, temperature_K, polymorph
                )
            except (KeyError, ValueError) as exc:
                return _refuse(
                    RefusalReason.ENGINE_DOES_NOT_REPORT_FUSION,
                    "JANAF-fusion-endmembers-unavailable",
                    quantity=quantity,
                    origin=origin,
                    extra={"detail": str(exc), "formula": identity.species.formula},
                )
            if crossing_error is not None:
                notice_list.append(
                    Notice(
                        kind=NoticeKind.OUT_OF_CERTIFIED_BAND,
                        affected_quantities=(quantity,),
                        reason=(
                            "janaf_fusion_crossing_undetermined: "
                            f"{crossing_error}"
                        ),
                        origin=origin,
                        authority=authority,
                    )
                )
            elif (
                fusion_verdict is not None
                and temperature_K != fusion_verdict.crossing_K
            ):
                notice_list.append(
                    Notice(
                        kind=NoticeKind.OUT_OF_CERTIFIED_BAND,
                        affected_quantities=(quantity,),
                        reason="janaf_fusion_transition_off_equilibrium",
                        origin=origin,
                        band=fusion_verdict.band_diagnostic,
                        authority=authority,
                    )
                )
        notices = tuple(notice_list)
        return ThermoAttempt(
            value=predicted,
            unit=QUANTITY_UNITS[quantity],
            authority=authority,
            notices=notices,
            refusal_reason=None,
            refusal_detail={},
            call_evidence=(
                f"janaf-fusion:{solid}/{liquid}:T={temperature_K}:"
                f"source_sha256={hashes[0]}/{hashes[1]}"
            ),
            coefficient_sources=(solid, liquid),
        )
    if engine is Engine.INTERNAL_ANALYTICAL:
        return _ellingham_attempt(identity, quantity, temperature_K, origin=origin)
    if engine is Engine.NASA_CEA_9:
        locator = observation.locator
        return _nasa_cea_9_attempt(
            identity,
            quantity,
            temperature_K,
            origin=origin,
            source_table_id=(
                locator.table
                if locator is not None
                and source_rule_enabled(observation.source_id, "nasa_cea_table_id")
                else None
            ),
            source_phase_table_id=(
                locator.table
                if locator is not None
                and source_rule_enabled(observation.source_id, "janaf_phase_table_id")
                else None
            ),
        )
    if engine is Engine.VAPOROCK:
        return _vaporock_gas_attempt(
            observation, identity, quantity, temperature_K, origin=origin
        )
    if engine in {Engine.THERMOENGINE, Engine.MAGEMIN}:
        locator = observation.locator
        return _pure_phase_attempt(
            engine,
            identity,
            quantity,
            temperature_K,
            origin=origin,
            source_table_id=(
                locator.table
                if locator is not None
                and source_rule_enabled(observation.source_id, "janaf_phase_table_id")
                else None
            ),
            invoke_pure_phase=invoke_pure_phase,
            pure_phase=pure_phase,
        )
    return _refuse(
        RefusalReason.UNSUPPORTED,
        "engine-thermo-does-not-emit",
        quantity=quantity,
        origin=origin,
        extra={"engine": engine.value},
    )


def uncertainty_text(uncertainty: Uncertainty) -> str:
    if uncertainty.verbatim is None and uncertainty.value is None:
        return uncertainty.kind.value
    return f"{uncertainty.kind.value}:{uncertainty.verbatim if uncertainty.verbatim is not None else uncertainty.value}"


def reference_observation(observations: Mapping[str, Observation], reference_id: str) -> Observation | None:
    found = observations.get(reference_id)
    if found is not None:
        return found
    return observations.get(parent_observation_id(reference_id))


def compilation_origin(
    reference_id: str, origins: Mapping[str, str] | None
) -> str | None:
    if not origins:
        return None
    return origins.get(reference_id) or origins.get(parent_observation_id(reference_id))


def compilation_row_observation(
    reference_id: str,
    observations: Mapping[str, Observation],
    origins: Mapping[str, str] | None = None,
) -> Observation | None:
    """Observation when this residual is compilation, else None.

    Assessed compilations and quoted rows stored under a compilation
    path are the same exclusion from the measured tier. Both belong in
    the compilation table.
    """

    from simulator.battery.score import is_compilation_source

    observation = reference_observation(observations, reference_id)
    if observation is None:
        return None
    origin = compilation_origin(reference_id, origins)
    if is_compilation_evidence(observation) or is_compilation_source(
        observation.source_id, origin
    ):
        return observation
    return None


def compilation_family(source_id: str | None, origin: str | None) -> str:
    if origin:
        family = origin.replace("\\", "/").split("/", 1)[0]
    else:
        family = source_id or "unknown"
    return family.removesuffix(".yaml")


def _median_abs(values: Sequence[Decimal]) -> str | None:
    if not values:
        return None
    ordered = sorted(abs(value) for value in values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return str(ordered[mid])
    return str((ordered[mid - 1] + ordered[mid]) / Decimal(2))


@dataclass(frozen=True)
class _TierCell:
    observation_id: str
    rail: str
    engine: str
    status: ResidualStatus
    relation: SourceRelation
    numeric: Decimal | None
    operation: MetricOperation | None
    unit: str
    family: str
    quantity: str
    uncertainty: str
    band_value: Decimal | str | None = None
    band_kind: str = "no_band"
    band_derived_n: int | None = None
    derive_eligible: bool = True


@dataclass
class _TierAggregate:
    count: int = 0
    refused: int = 0
    numeric_count: int = 0
    bound_count: int = 0
    numeric_values: list[Decimal] = field(default_factory=list)
    same_source_count: int = 0
    independent_count: int = 0
    matched_same_source: int = 0
    matched_independent: int = 0
    no_band: int = 0
    band_values: set[str] = field(default_factory=set)
    band_kinds: set[str] = field(default_factory=set)
    derived_ns: set[int] = field(default_factory=set)
    matches_by_kind: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    mismatches_by_kind: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    uncertainty: str | None = None
    definitional: int = 0

    def add(self, cell: _TierCell, *, keep_values: bool) -> None:
        self.definitional += cell.status is ResidualStatus.EXCLUDED
        self.count += cell.status is not ResidualStatus.EXCLUDED
        if self.uncertainty is None:
            self.uncertainty = cell.uncertainty
        self.refused += cell.status is ResidualStatus.REFUSED
        self.no_band += cell.status is ResidualStatus.NO_BAND
        if cell.numeric is None:
            return
        self.numeric_count += 1
        if not point_error_eligible(cell.status):
            self.bound_count += 1
        elif keep_values:
            self.numeric_values.append(cell.numeric)
        if cell.relation in {SourceRelation.SAME_INPUT, SourceRelation.TRAINING}:
            self.same_source_count += 1
            if cell.status is ResidualStatus.MATCH:
                self.matched_same_source += 1
        elif cell.relation is SourceRelation.INDEPENDENT:
            self.independent_count += 1
            if cell.status is ResidualStatus.MATCH:
                self.matched_independent += 1
        if cell.band_value is not None:
            self.band_values.add(str(cell.band_value))
        self.band_kinds.add(cell.band_kind)
        if cell.band_derived_n is not None:
            self.derived_ns.add(cell.band_derived_n)
        if cell.status is ResidualStatus.MATCH:
            self.matches_by_kind[cell.band_kind] += 1
        elif cell.status is ResidualStatus.MISMATCH:
            self.mismatches_by_kind[cell.band_kind] += 1


class _TierMarkdownAccumulator:
    def __init__(
        self,
        typed_band_values: Mapping[
            tuple[str, str, str, str, str, str], set[str]
        ] | None = None,
    ) -> None:
        self.typed_band_values = (
            {} if typed_band_values is None else typed_band_values
        )
        self.selected: set[str] = set()
        self.by_engine: dict[str, _TierAggregate] = defaultdict(_TierAggregate)
        self.by_source: dict[tuple[str, str], _TierAggregate] = defaultdict(_TierAggregate)
        self.by_family_rail_engine_quantity: dict[
            tuple[str, str, str, str, str, str], _TierAggregate
        ] = defaultdict(_TierAggregate)

    def add(self, cell: _TierCell) -> None:
        self.selected.add(cell.observation_id)
        self.by_engine[cell.engine].add(cell, keep_values=False)
        self.by_source[(cell.family, cell.quantity)].add(cell, keep_values=True)
        if (
            cell.numeric is not None
            and cell.operation is not None
            and cell.derive_eligible
            and point_error_eligible(cell.status)
        ):
            key = (
                cell.family,
                cell.rail,
                cell.engine,
                cell.relation.value,
                cell.quantity,
                cell.unit,
            )
            self.by_family_rail_engine_quantity[key].add(cell, keep_values=True)


def _tier_markdown(
    cells: Iterable[_TierCell],
    *,
    typed_band_values: Mapping[tuple[str, str, str, str, str, str], set[str]] | None = None,
    accumulator: _TierMarkdownAccumulator | None = None,
) -> list[str]:
    from simulator.battery.score import (
        _bias_to_scatter_ratio,
        _median,
    )

    if accumulator is None:
        accumulator = _TierMarkdownAccumulator(typed_band_values)
        for cell in cells:
            accumulator.add(cell)
    by_engine = accumulator.by_engine
    by_source = accumulator.by_source
    by_family_rail_engine_quantity = accumulator.by_family_rail_engine_quantity
    typed_band_values = accumulator.typed_band_values
    lines = [
        "## Compilation tier",
        "",
        "Compilation comparisons: assessed tables and quoted rows stored",
        "under a compilation. Not part of the measured tier and not added",
        "to it. Same-source residuals measure implementation fidelity, not",
        "independent physics; the engine coefficients resolve to this",
        "compilation (JANAF-4th refit versus JANAF; NASA CEA thermo.inp",
        "versus the Glenn coefficient database). Pending admission is",
        "unchanged. Printed uncertainty is the reference observation's",
        "uncertainty (often none on a grid). Otherwise, exact-alignment",
        "source scatter sets a 95% ticket line; membership is tested around",
        "zero: |residual| ≤ ticket line.",
        "",
        "| compilation | rail | engine | relation | quantity | unit | n | signed median residual | MAD | bias-to-scatter ratio | max |residual| | median abs residual | "
        "RMS residual | band value | band kind | band source n | no-band reason | in-band | out-of-band | n no band | n same-source |",
        "|---|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|",
    ]
    if not by_family_rail_engine_quantity:
        lines.append(
            "| (none) | (none) | (none) | (none) | (none) | (none) | 0 | — | — | — | — | "
            "— | — | — | — | — | — | — | 0 | 0 | 0 | 0 |"
        )
    for (family, rail, engine, relation, quantity, unit), bucket in sorted(
        by_family_rail_engine_quantity.items()
    ):
        values = bucket.numeric_values
        rms = (
            sum((value * value for value in values), Decimal(0))
            / Decimal(len(values))
        ).sqrt()
        display_unit = (
            "kJ/mol" if unit == "kJ_per_declared_mol_basis" else unit
        )
        center = _median(values)
        mad = None if center is None else _median([abs(value - center) for value in values])
        ratio = _bias_to_scatter_ratio(center, mad, len(values))
        band_values = sorted(
            (typed_band_values or {}).get(
                (family, rail, engine, relation, quantity, unit),
                bucket.band_values,
            )
        )
        band_kinds = sorted(bucket.band_kinds)
        source_counts = sorted(bucket.derived_ns)
        match_display = "; ".join(
            f"{kind} in-band={bucket.matches_by_kind[kind]}"
            for kind in band_kinds
        ) or "—"
        mismatch_display = "; ".join(
            f"{kind} out-of-band={bucket.mismatches_by_kind[kind]}"
            for kind in band_kinds
        ) or "—"
        no_band_reason = "—"
        lines.append(
            f"| {family} | {rail} | {engine} | {relation} | {quantity} | {display_unit} | "
            f"{len(values)} | {center} | {mad} | {ratio if ratio is not None else '—'} | "
            f"{max((abs(value) for value in values), default=None)} | "
            f"{_median_abs(values)} | {rms} | {','.join(band_values) or '—'} | {','.join(band_kinds)} | {','.join(str(value) for value in source_counts) or '—'} | {no_band_reason} | "
            f"{match_display} | {mismatch_display} | "
            f"{bucket.no_band} | "
            f"{bucket.same_source_count} |"
        )
    lines.extend(
        [
            "",
        "| engine | comparisons | definitional | refused | numeric | same-source | independent | match same-source | match independent |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    if not by_engine:
        lines.append("| (none) | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |")
    for engine, bucket in sorted(by_engine.items()):
        lines.append(
            f"| {engine} | {bucket.count} | {bucket.definitional} | {bucket.refused} | {bucket.numeric_count} | "
            f"{bucket.same_source_count} | {bucket.independent_count} | "
            f"{bucket.matched_same_source} | {bucket.matched_independent} |"
        )
    show_bounds = any(bucket.bound_count for bucket in by_source.values())
    lines.extend(
        [
            "",
            "| compilation | quantity | reachable | predicted | definitional | refused | median abs residual | uncertainty |" + (" consistent with bound |" if show_bounds else ""),
            "|---|---|---:|---:|---:|---:|---:|---|" + ("---:|" if show_bounds else ""),
        ]
    )
    if not by_source:
        lines.append("| (none) |  | 0 | 0 | 0 | 0 | — |  |")
    for (family, quantity), bucket in sorted(by_source.items()):
        numeric_values = bucket.numeric_values
        lines.append(
            f"| `{family}` | `{quantity}` | {bucket.count} | {bucket.numeric_count} | "
            f"{bucket.definitional} | {bucket.refused} | {_median_abs(numeric_values) or '—'} | "
            f"{bucket.uncertainty or ''} |"
            + (f" {bucket.bound_count} |" if show_bounds else "")
        )
    lines.append("")
    return lines


def _cell_from_observation(
    *,
    engine: str,
    status: ResidualStatus,
    relation: SourceRelation,
    numeric: Decimal | None,
    operation: MetricOperation | None,
    unit: str,
    observation: Observation,
    origin: str | None,
    decision_band=None,
    derive_eligible: bool = True,
) -> _TierCell:
    from simulator.battery.score import NO_HEADLINE_RAIL_TOKEN, _decision_band_kind

    quantity = "unknown"
    rail = NO_HEADLINE_RAIL_TOKEN
    if isinstance(observation.identity, Identity):
        token = quantity_token(observation.identity)
        quantity = token.value if token is not None else "unknown"
        from simulator.battery.score import rail_for_quantity

        headline_rail = rail_for_quantity(
            token,
            species_formula=(
                observation.identity.species.formula
                if observation.identity.species is not None
                else ""
            ),
        )
        if headline_rail is not None:
            rail = headline_rail.value
    return _TierCell(
        observation_id=observation.observation_id,
        rail=rail,
        engine=engine,
        status=status,
        relation=relation,
        numeric=numeric,
        operation=operation,
        unit=unit,
        family=compilation_family(observation.source_id, origin),
        quantity=quantity,
        uncertainty=uncertainty_text(observation.uncertainty),
        band_value=None if decision_band is None else decision_band.value,
        band_kind=_decision_band_kind(decision_band),
        band_derived_n=(
            int(decision_band.rule.rsplit("n_sources=", 1)[1].split(";", 1)[0])
            if decision_band is not None and "n_sources=" in decision_band.rule
            else None
        ),
        derive_eligible=derive_eligible,
    )


def _tier_cell_from_payload(
    row: Mapping[str, object],
    *,
    reference: str,
    observation: Observation,
    origins: Mapping[str, str] | None,
    derive_eligible: bool,
) -> _TierCell:
    from simulator.battery.score import NO_HEADLINE_RAIL_TOKEN, rail_for_quantity

    token = quantity_token(observation.identity) if isinstance(observation.identity, Identity) else None
    rail = NO_HEADLINE_RAIL_TOKEN
    if isinstance(observation.identity, Identity):
        headline_rail = rail_for_quantity(
            token,
            species_formula=(
                observation.identity.species.formula
                if observation.identity.species is not None
                else ""
            ),
        )
        if headline_rail is not None:
            rail = headline_rail.value
    return _tier_cell_from_payload_fields(
        row,
        family=compilation_family(
            observation.source_id, compilation_origin(reference, origins)
        ),
        quantity=token.value if token is not None else "unknown",
        rail=rail,
        uncertainty=uncertainty_text(observation.uncertainty),
        derive_eligible=derive_eligible,
    )


def _tier_cell_from_payload_fields(
    row: Mapping[str, object],
    *,
    family: str,
    quantity: str,
    rail: str,
    uncertainty: str,
    derive_eligible: bool,
    numeric_value: Decimal | None = None,
) -> _TierCell:
    from simulator.battery.score import _decision_band_kind, _engine_from_residual_key

    request = row.get("candidate_request")
    engine = (
        str(request["engine"])
        if isinstance(request, Mapping) and request.get("engine")
        else _engine_from_residual_key(row.get("key"))
    )
    raw_numeric = row.get("numeric")
    numeric = None
    operation = None
    if isinstance(raw_numeric, Mapping) and raw_numeric.get("value") is not None:
        numeric = (
            numeric_value
            if numeric_value is not None
            else as_decimal(raw_numeric["value"])
        )
        if raw_numeric.get("operation") is not None:
            operation = MetricOperation(str(raw_numeric["operation"]))
    unit = (
        str(raw_numeric.get("unit") or "")
        if isinstance(raw_numeric, Mapping)
        else ""
    )
    band_data = (
        raw_numeric.get("decision_band")
        if isinstance(raw_numeric, Mapping)
        else None
    )
    band = band_data if isinstance(band_data, Mapping) else None
    band_rule = "" if band is None else str(band.get("rule") or "")
    band_value = None if band is None else str(band["value"])
    return _TierCell(
        observation_id=str(row.get("reference") or ""),
        rail=rail,
        engine=engine or "unknown",
        status=ResidualStatus(str(row.get("status"))),
        relation=SourceRelation(
            str(row.get("source_relation") or SourceRelation.UNKNOWN.value)
        ),
        numeric=numeric,
        operation=operation,
        unit=unit,
        family=family,
        quantity=quantity,
        uncertainty=uncertainty,
        band_value=band_value,
        band_kind=_decision_band_kind(band),
        band_derived_n=(
            int(band_rule.rsplit("n_sources=", 1)[1].split(";", 1)[0])
            if "n_sources=" in band_rule
            else None
        ),
        derive_eligible=derive_eligible,
    )


def compilation_tier_lines(
    residuals: Iterable[object],
    observations: Mapping[str, Observation],
    origins: Mapping[str, str] | None = None,
) -> list[str]:
    """Compilation tier beside the measured tier. The two counts are not added."""

    from simulator.battery.score import (
        Residual,
        _engine_from_residual_key,
        _has_flagged_decision_notice,
    )

    def cells() -> Iterable[_TierCell]:
        for residual in residuals:
            if not isinstance(residual, Residual):
                continue
            observation = compilation_row_observation(
                residual.reference, observations, origins
            )
            if observation is None:
                continue
            yield _cell_from_observation(
                engine=_engine_from_residual_key(residual.key),
                status=residual.status,
                relation=residual.source_relation,
                numeric=None if residual.numeric is None else residual.numeric.value,
                operation=None
                if residual.numeric is None
                else residual.numeric.operation,
                unit="" if residual.numeric is None else residual.numeric.unit,
                observation=observation,
                origin=compilation_origin(residual.reference, origins),
                decision_band=None if residual.numeric is None else residual.numeric.decision_band,
                derive_eligible=not _has_flagged_decision_notice(residual),
            )

    return _tier_markdown(cells())


def compilation_tier_lines_from_payloads(
    rows: Iterable[Mapping[str, object]],
    observations: Mapping[str, Observation],
    origins: Mapping[str, str] | None = None,
) -> list[str]:
    """Same compilation table from a residuals.jsonl payload."""

    from simulator.battery.score import _flagged_payload_strata

    def cells() -> Iterable[_TierCell]:
        for row in rows:
            reference = str(row.get("reference") or "")
            observation = compilation_row_observation(reference, observations, origins)
            if observation is None:
                continue
            yield _tier_cell_from_payload(
                row,
                reference=reference,
                observation=observation,
                origins=origins,
                derive_eligible=not bool(_flagged_payload_strata(row)),
            )

    return _tier_markdown(
        cells(),
        typed_band_values=getattr(rows, "_typed_tier_band_values", None),
    )


def _compilation_tier_lines_from_accumulator(
    accumulator: _TierMarkdownAccumulator,
    observations: Mapping[str, Observation],
    origins: Mapping[str, str],
    engines: Sequence[Engine],
) -> list[str]:
    lines = _tier_markdown((), accumulator=accumulator)
    lines.extend(
        unrouted_compilation_summary_lines(
            observations,
            origins,
            engines,
            accumulator.selected,
        )
    )
    return lines


def _compilation_tier_report_lines_from_payloads(
    rows: Iterable[Mapping[str, object]],
    observations: Mapping[str, Observation],
    origins: Mapping[str, str] | None,
    engines: Sequence[Engine],
) -> list[str]:
    from simulator.battery.score import _flagged_payload_strata

    selected_reference_ids = getattr(rows, "selected_reference_ids", None)
    selected_observation_ids = set(selected_reference_ids or ())

    def selected_rows() -> Iterable[Mapping[str, object]]:
        for row in rows:
            reference = str(row.get("reference") or "")
            if reference and selected_reference_ids is None:
                selected_observation_ids.add(reference)
            if not _flagged_payload_strata(row):
                yield row

    lines = compilation_tier_lines_from_payloads(
        selected_rows(), observations, origins
    )
    lines.extend(
        unrouted_compilation_summary_lines(
            observations, origins or {}, engines, selected_observation_ids
        )
    )
    return lines


NASA9_FIT_CHANNEL_PREFIX = "nasa9_fit:"
_NASA9_FIT_TYPED_REFUSAL_DETAILS = frozenset({"fit-unavailable"})


def nasa9_fit_channel(engine: Engine | str) -> str:
    engine_token = engine.value if isinstance(engine, Engine) else str(engine)
    return f"{NASA9_FIT_CHANNEL_PREFIX}{engine_token}"


def is_nasa9_fit_row(row: object) -> bool:
    channel = row.get("comparison_channel") if isinstance(row, Mapping) else None
    return isinstance(channel, str) and channel.startswith(NASA9_FIT_CHANNEL_PREFIX)


def nasa9_fit_status(row: object) -> ResidualStatus | None:
    status = None
    if isinstance(row, Mapping):
        status = row.get("status")
        if status is None:
            status = row.get("outcome")
    return residual_status_token(status)


def _is_nasa9_fit_count_only_row(row: object) -> bool:
    """Recognize the privacy-safe count-only shape without classifying it."""

    if not isinstance(row, Mapping):
        return False
    required = {"comparison_channel", "quantity", "outcome"}
    allowed = required | {"refusal_reason"}
    if not required.issubset(row) or not set(row).issubset(allowed):
        return False
    return True


def nasa9_fit_engine(channel: object) -> str:
    if not isinstance(channel, str) or not channel.startswith(
        NASA9_FIT_CHANNEL_PREFIX
    ):
        return ""
    return channel[len(NASA9_FIT_CHANNEL_PREFIX) :]


def nasa9_fit_refusal_code(value: object) -> str:
    try:
        return RefusalReason(str(value)).value
    except ValueError:
        return "untyped"


def nasa9_fit_outcome(row: object) -> tuple[str, str | None]:
    """Return the one status and refusal code used by comparison projections."""

    status = nasa9_fit_status(row)
    refusal_reason = (
        row.get("refusal_reason") if isinstance(row, Mapping) else None
    )
    if _is_nasa9_fit_count_only_row(row):
        if status is not None and status is not ResidualStatus.REFUSED:
            if refusal_reason is not None:
                return (
                    ResidualStatus.REFUSED.value,
                    RefusalReason.CONDITIONAL_FIELD.value,
                )
            return status.value, None
        reason = nasa9_fit_refusal_code(refusal_reason)
        if reason == "untyped":
            reason = RefusalReason.NOT_PROBED.value
        return ResidualStatus.REFUSED.value, reason
    if status is ResidualStatus.EXCLUDED:
        if isinstance(row, Mapping) and (
            row.get("value") is not None or refusal_reason is not None
        ):
            return ResidualStatus.REFUSED.value, RefusalReason.CONDITIONAL_FIELD.value
        return status.value, None
    value = row.get("value") if isinstance(row, Mapping) else None
    try:
        finite_value = (
            Decimal(str(value)).is_finite() if value is not None else False
        )
    except (ArithmeticError, TypeError, ValueError):
        finite_value = False
    if (
        status is not None
        and status is not ResidualStatus.REFUSED
        and finite_value
    ):
        return status.value, None

    reason = nasa9_fit_refusal_code(refusal_reason)
    if reason == "untyped":
        reason = RefusalReason.NOT_PROBED.value
    return ResidualStatus.REFUSED.value, reason


def nasa9_fit_refusal_detail(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    reason = value.get("reason")
    if isinstance(reason, str) and reason in _NASA9_FIT_TYPED_REFUSAL_DETAILS:
        return {"reason": reason}
    return {}


def write_compilation_comparisons_jsonl(context, path: Path) -> int:
    """Write per-point NASA-9 and Ellingham comparisons from their tier scores.

    The legacy channel scorers own the comparison arithmetic, status, and
    band. This writer streams those score objects to an additive JSONL file;
    it does not derive a second residual or decision.
    """

    from simulator.battery.score import SCORE_ENGINE_SET

    return _write_compilation_comparisons_jsonl(
        context,
        path,
        engines=SCORE_ENGINE_SET,
        invoke_pure_phase=True,
    )


def _write_compilation_comparisons_jsonl(
    context,
    path: Path,
    *,
    engines: Sequence[Engine],
    invoke_pure_phase: bool,
    work_id: str | None = None,
    rail: Rail | None = None,
    observation_filter: Callable[[Observation], bool] | None = None,
) -> int:
    """Write comparison rows for the selected engine execution policy."""

    from simulator.battery.score import (
        _observation_matches_run_filters,
        to_plain,
    )

    from simulator.diagnostic_helpers.species_rail_differential import (
        COMPILATION_JANAF,
        KeyedTablePoint,
        _compilation_comparison_key,
        classify_phase_token,
        score_cea_point,
        score_ellingham_point,
    )

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    written = 0
    source_cells: dict[
        str, dict[tuple[str, str, str, Decimal], Observation | _CompilationSeriesCell]
    ] = {}
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=f".{path.name}-",
            dir=path.parent,
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            for observation in context.observations.values():
                if not _observation_matches_run_filters(
                    context,
                    observation,
                    work_id=work_id,
                    rail=rail,
                    observation_filter=observation_filter,
                ):
                    continue
                origin = context.origins.get(observation.observation_id)
                if not _is_janaf_compilation_observation(observation, origin):
                    continue

                for point in _iter_compilation_series_cells(observation, origin):
                    _index_nasa9_fit_source_cell(source_cells, point)
                    identity = point.identity
                    if not isinstance(identity, Identity):
                        continue
                    quantity = quantity_token(identity)
                    if quantity is not Quantity.DELTA_FG:
                        continue
                    temperature = identity.temperature_K
                    if (
                        not isinstance(temperature, State)
                        or not temperature.is_value
                        or temperature.value is None
                        or point.value.kind is not ValueKind.POINT
                        or point.value.point is None
                    ):
                        continue
                    phase = phase_token(identity.species)
                    phase_text = phase.value if isinstance(phase, Phase) else None
                    if phase_text is None:
                        continue
                    phase_kind = classify_phase_token(phase_text)
                    if phase_kind in {"prose", "mixed"}:
                        continue
                    record_id = (
                        None
                        if point.locator is None
                        else point.locator.record
                    )
                    if not record_id:
                        parent_id = parent_observation_id(point.observation_id)
                        _source, separator, record_id = parent_id.partition("::")
                        if not separator:
                            continue
                    temperature_K = float(as_decimal(temperature.value))
                    comparison_point = KeyedTablePoint(
                        compilation_id=COMPILATION_JANAF,
                        record_id=record_id,
                        formula=identity.species.formula,
                        phase=phase_text,
                        phase_kind=phase_kind,
                        T_K=temperature_K,
                        delta_fG_kJ_mol=float(as_decimal(point.value.point)),
                        log10_Kf=None,
                        log10_Kf_as_published=None,
                        printed_page=None,
                        note="JANAF compilation point",
                    )
                    scores = (
                        score_cea_point(comparison_point),
                        score_ellingham_point(comparison_point),
                    )
                    for score in scores:
                        if score is None:
                            continue
                        payload = {
                            "reference_id": point.observation_id,
                            "quantity": quantity.value,
                            "comparison_channel": score.engine_channel,
                            "comparison_key": _compilation_comparison_key(
                                COMPILATION_JANAF,
                                record_id,
                                temperature_K,
                                score.engine_channel,
                                score.comparison_quantity,
                            ),
                            "comparison_quantity": score.comparison_quantity,
                            "status": score.status,
                            "value": (
                                None
                                if score.residual_kJ_mol is None
                                else str(score.residual_kJ_mol)
                            ),
                            "band": str(score.band_kJ_mol),
                        }
                        stream.write(
                            json.dumps(
                                payload,
                                sort_keys=True,
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                            + "\n"
                        )
                        written += 1
            nasa9_kwargs = {}
            if work_id is not None:
                nasa9_kwargs["work_id"] = work_id
            if rail is not None:
                nasa9_kwargs["rail"] = rail
            if observation_filter is not None:
                nasa9_kwargs["observation_filter"] = observation_filter
            for comparison in _nasa9_fit_comparisons(
                context,
                engines=engines,
                invoke_pure_phase=invoke_pure_phase,
                _source_cells=source_cells,
                **nasa9_kwargs,
            ):
                residual = comparison.residual
                numeric = residual.numeric
                refusal = residual.refusal
                record = comparison.record
                payload = {
                    "reference_id": comparison.reference.observation_id,
                    "quantity": comparison.quantity.value,
                    "comparison_channel": nasa9_fit_channel(comparison.engine),
                    "comparison_key": (
                        f"nasa9-fit::{record.get('record_id')}::"
                        f"{comparison.quantity.value}::T="
                        f"{_decimal_token(comparison.temperature_K)}::"
                        f"{comparison.engine.value}"
                    ),
                    "comparison_quantity": comparison.quantity.value,
                    "status": residual.status.value,
                    "value": None if numeric is None else str(numeric.value),
                    "band": (
                        None
                        if numeric is None or numeric.decision_band is None
                        else str(numeric.decision_band.value)
                    ),
                    "refusal_reason": (
                        None if refusal is None else refusal.reason.value
                    ),
                    "refusal_detail": (
                        {} if refusal is None else dict(refusal.detail)
                    ),
                    **(
                        {}
                        if residual.exclusion is None
                        else {"exclusion": to_plain(residual.exclusion)}
                    ),
                    "notices": [to_plain(notice) for notice in residual.notices],
                }
                stream.write(
                    json.dumps(
                        payload,
                        sort_keys=True,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    + "\n"
                )
                written += 1
            stream.flush()
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return written


def iter_compilation_comparisons_jsonl(path: Path) -> Iterable[dict[str, object]]:
    """Read a compilation comparison sidecar one record at a time."""

    if not path.is_file():
        return
    with path.open(encoding="utf-8") as stream:
        yield from _iter_compilation_comparisons_jsonl(stream)


@lru_cache(maxsize=2)
def _cached_compilation_comparison_rows(
    path: Path,
    size: int,
    mtime_ns: int,
) -> tuple[dict[str, object], ...]:
    return tuple(iter_compilation_comparisons_jsonl(path))


def _load_compilation_comparison_rows(path: Path) -> tuple[dict[str, object], ...]:
    """Load one committed comparison sidecar for report-only consumers."""

    try:
        stat = path.stat()
    except FileNotFoundError:
        return ()
    return _cached_compilation_comparison_rows(path, stat.st_size, stat.st_mtime_ns)


def _load_battery_compilation_comparisons(
    battery_directory: Path,
) -> tuple[dict[str, object], ...]:
    """Load the comparison sidecar owned by one battery output directory."""

    return _load_compilation_comparison_rows(
        battery_directory / "compilation-comparisons.jsonl"
    )


def _iter_compilation_comparisons_jsonl(
    lines: Iterable[str | bytes],
) -> Iterable[dict[str, object]]:
    """Decode sidecar lines from a file or an already-open archive member."""

    for line in lines:
        if not line.strip():
            continue
        payload = json.loads(line)
        if isinstance(payload, dict):
            yield payload


def _prediction_from_attempt(engine: Engine, observation: Observation, attempt: ThermoAttempt):
    from simulator.battery.score import (
        ENGINE_CHANNELS,
        EnginePrediction,
        Execution,
        ExecutionState,
        _attempt_coefficient_sources,
    )

    if attempt.value is not None:
        state = ExecutionState.PRODUCED
    elif attempt.refusal_reason is RefusalReason.ATTEMPTED_UNAVAILABLE:
        state = ExecutionState.ATTEMPTED_UNAVAILABLE
    elif attempt.refusal_reason in {
        RefusalReason.UNSUPPORTED,
        RefusalReason.ENGINE_DOES_NOT_REPORT_FUSION,
    }:
        state = ExecutionState.UNSUPPORTED
    else:
        state = ExecutionState.NOT_PROBED
    identity = observation.identity if isinstance(observation.identity, Identity) else None
    resolution = attempt._phase_resolution
    if (
        identity is not None
        and identity.species is not None
        and phase_token(identity.species) is None
        and resolution is not None
        and resolution.phase is not None
    ):
        source_table = getattr(observation.locator, "table", None)
        source_record = getattr(observation.locator, "record", None)
        locator = "/".join(
            str(value)
            for value in (source_table, source_record)
            if value is not None
        ) or "unspecified"
        basis = resolution.basis or resolution.reason
        phase_state = State.of(resolution.phase)
        if not resolution.defaulted:
            reason = (
                f"{SOURCE_PHASE_BINDING_PREFIX} phase={resolution.phase.value}; "
                f"basis={basis}; source_id={observation.source_id or 'unspecified'}; "
                f"locator={locator}; origin={observation.observation_id}"
            )
            phase_state = State(
                StateTag.VALUE, value=resolution.phase, reason=reason
            )
        identity = replace(
            identity,
            species=replace(identity.species, phase=phase_state),
        )
    return EnginePrediction(
        engine=engine,
        channel=ENGINE_CHANNELS[engine],
        execution=Execution(state=state, call_evidence=attempt.call_evidence),
        value=attempt.value,
        unit=attempt.unit,
        authority=attempt.authority,
        notices=attempt.notices,
        coefficient_sources=_attempt_coefficient_sources(
            engine, attempt.coefficient_sources
        ),
        lineage_complete=False,
        refusal_reason=attempt.refusal_reason,
        refusal_detail=attempt.refusal_detail,
        exclusion=attempt.exclusion,
        identity=identity,
    )


def _refusal_key(reason: RefusalReason, detail: Mapping[str, object]) -> str:
    token = detail.get("reason")
    if isinstance(token, str) and token:
        return f"{reason.value}:{token}"
    return reason.value


def _nasa9_fit_phase_label(identity: Identity) -> str | None:
    if identity.species is None:
        return None
    phase = phase_token(identity.species)
    if not isinstance(phase, Phase):
        return None
    label = phase.value
    polymorph = polymorph_token(identity.species)
    if isinstance(polymorph, Polymorph):
        label += f":{polymorph.value}"
    elif isinstance(polymorph, str) and polymorph:
        label += f":{polymorph}"
    return label


def _index_nasa9_fit_source_cell(
    source_cells: dict[
        str, dict[tuple[str, str, str, Decimal], Observation | _CompilationSeriesCell]
    ],
    point: Observation | _CompilationSeriesCell,
) -> None:
    observation = point.parent if isinstance(point, _CompilationSeriesCell) else point
    locator = observation.locator
    table_id = None if locator is None else locator.record or locator.table
    identity = point.identity
    if not table_id or not isinstance(identity, Identity):
        return
    quantity = quantity_token(identity)
    temperature = identity.temperature_K
    phase_label = _nasa9_fit_phase_label(identity)
    if (
        quantity is None
        or not isinstance(temperature, State)
        or not temperature.is_value
        or temperature.value is None
        or phase_label is None
    ):
        return
    key = (
        identity.species.formula,
        phase_label,
        quantity.value,
        as_decimal(temperature.value),
    )
    source_cells.setdefault(str(table_id), {}).setdefault(key, point)


def _nasa9_fit_comparisons(
    context,
    *,
    engines: Sequence[Engine],
    invoke_pure_phase: bool,
    fit_records: Sequence[Mapping[str, object]] | None = None,
    work_id: str | None = None,
    rail: Rail | None = None,
    observation_filter: Callable[[Observation], bool] | None = None,
    _validation_indexes=None,
    _source_cells: dict[
        str, dict[tuple[str, str, str, Decimal], Observation | _CompilationSeriesCell]
    ] | None = None,
) -> list[_Nasa9FitComparison]:
    """Score NASA-9 cells with one lineage index for this store snapshot."""

    from simulator.battery.validate import (
        _bound_work_inputs,
        _build_validation_indexes,
    )

    indexes = _validation_indexes or _build_validation_indexes(
        context.works, context.observations, context.experiments
    )
    with _bound_work_inputs(
        context.works,
        context.observations,
        context.experiments,
        _indexes=indexes,
    ):
        return _nasa9_fit_comparisons_with_bound_lineage(
            context,
            engines=engines,
            invoke_pure_phase=invoke_pure_phase,
            fit_records=fit_records,
            work_id=work_id,
            rail=rail,
            observation_filter=observation_filter,
            _validation_indexes=indexes,
            _source_cells=_source_cells,
        )


def _nasa9_fit_comparisons_with_bound_lineage(
    context,
    *,
    engines: Sequence[Engine],
    invoke_pure_phase: bool,
    fit_records: Sequence[Mapping[str, object]] | None = None,
    work_id: str | None = None,
    rail: Rail | None = None,
    observation_filter: Callable[[Observation], bool] | None = None,
    _validation_indexes=None,
    _source_cells: dict[
        str, dict[tuple[str, str, str, Decimal], Observation | _CompilationSeriesCell]
    ] | None = None,
) -> list[_Nasa9FitComparison]:
    """Score precision-qualified NASA-9 grid points with the shared residual owner."""

    from simulator.battery.generators.compilation_thermo_fits import (
        _sidecar_fit_segments,
        evaluate_sidecar_fit,
        load_sidecar,
        sidecar_element_reference_curves,
    )
    from simulator.battery.generators.janaf import _formation_basis_at_temperature
    from simulator.battery.score import (
        _compile_residual_with_lineage,
        _observation_matches_run_filters,
    )

    records = list(load_sidecar() if fit_records is None else fit_records)
    reference_curves = sidecar_element_reference_curves(records)
    source_cells: dict[
        str, dict[tuple[str, str, str, Decimal], Observation | _CompilationSeriesCell]
    ] = {} if _source_cells is None else _source_cells
    if _source_cells is None:
        for observation in context.observations.values():
            if not _observation_matches_run_filters(
                context,
                observation,
                work_id=work_id,
                rail=rail,
                observation_filter=observation_filter,
            ):
                continue
            origin = context.origins.get(observation.observation_id)
            if not _is_janaf_compilation_observation(observation, origin):
                continue
            for point in _iter_compilation_series_cells(observation, origin):
                _index_nasa9_fit_source_cell(source_cells, point)

    comparisons: list[_Nasa9FitComparison] = []
    fit_quantities = (
        Quantity.CP,
        Quantity.H_MINUS_H298,
        Quantity.S,
        Quantity.DELTA_FH,
        Quantity.DELTA_FG,
    )
    fit_evaluation_cache: dict[
        tuple[object, ...], tuple[float | None, str | None]
    ] = {}

    def evaluate_cached_fit(
        record: Mapping[str, object],
        quantity: Quantity,
        temperature_K: float,
        fit_settings: tuple[object, ...] | None,
        h_anchor_kJ_mol: float | None,
    ) -> tuple[float | None, str | None]:
        evaluation_key = (
            fit_settings,
            quantity,
            temperature_K,
            h_anchor_kJ_mol,
        )
        if evaluation_key not in fit_evaluation_cache:
            # ``reference_curves`` and accepted status are fixed for this
            # invocation; the key carries every other evaluator input.
            fit_evaluation_cache[evaluation_key] = evaluate_sidecar_fit(
                record,
                quantity,
                temperature_K,
                reference_curves=reference_curves,
                formation_enthalpy_anchor_kJ_mol=h_anchor_kJ_mol,
            )
        return fit_evaluation_cache[evaluation_key]

    for record in records:
        if record.get("status") != "accepted":
            continue
        record_id = str(record.get("record_id") or "")
        table_id = str(record.get("source_record_id") or "")
        formula = str(record.get("formula") or "")
        phase = str(record.get("phase") or "")
        table_points = source_cells.get(table_id, {})
        h_anchor_points = [
            point
            for (point_formula, _point_phase, point_quantity, temperature), point
            in table_points.items()
            if point_formula == formula
            and point_quantity == Quantity.DELTA_FH.value
            and temperature == Decimal("298.15")
        ]
        h_anchor_point = h_anchor_points[0] if len(h_anchor_points) == 1 else None
        if (
            h_anchor_point is not None
            and h_anchor_point.value.kind is ValueKind.POINT
            and h_anchor_point.value.point is not None
        ):
            # The source table owns ΔfH°(298.15 K), which is the integration
            # constant carried by the high-temperature NASA-9 H coefficients.
            h_anchor_kJ_mol: float | None = float(
                as_decimal(h_anchor_point.value.point)
            )
        elif record.get("is_element_reference") or record.get(
            "formation_reason_code"
        ) == "missing_formation_h_anchor":
            # The generator uses a zero integration constant for these records.
            h_anchor_kJ_mol = 0.0
        else:
            h_anchor_kJ_mol = None
        validity = record.get("validity")
        summary = record.get("residual_summary")
        if not isinstance(validity, Mapping) or not isinstance(summary, Mapping):
            continue
        try:
            valid_min = float(validity["T_min_K"])
            valid_max = float(validity["T_max_K"])
        except (KeyError, TypeError, ValueError):
            continue
        fit_settings: tuple[object, ...] | None = None

        for quantity in fit_quantities:
            if quantity in {Quantity.DELTA_FH, Quantity.DELTA_FG} and not record.get(
                "formation_capable"
            ):
                continue
            stats = summary.get(quantity.value)
            if not isinstance(stats, Mapping):
                continue
            try:
                n = int(stats["n"])
                max_abs = float(stats["max_abs"])
                gate_tolerance = float(stats["gate_tolerance"])
            except (KeyError, TypeError, ValueError):
                continue
            if (
                n <= 0
                or not math.isfinite(max_abs)
                or not math.isfinite(gate_tolerance)
                or gate_tolerance < 0.0
                or max_abs > gate_tolerance
            ):
                continue

            fit_points: list[tuple[Decimal, Observation | _CompilationSeriesCell]] = []
            if quantity in {Quantity.DELTA_FH, Quantity.DELTA_FG}:
                refs = record.get("printed_formation_cells")
                if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes)):
                    continue
                requested = [
                    (str(reference["table_id"]), temperature)
                    for reference in refs
                    if isinstance(reference, Mapping)
                    and reference.get("quantity") == quantity.value
                    and reference.get("table_id")
                    and isinstance(reference.get("T_K"), Sequence)
                    and not isinstance(reference.get("T_K"), (str, bytes))
                    for temperature in reference["T_K"]
                ]
                for ref_table_id, raw_temperature in requested:
                    try:
                        temperature = as_decimal(raw_temperature)
                    except (TypeError, ValueError):
                        continue
                    point = source_cells.get(ref_table_id, {}).get(
                        (formula, phase, quantity.value, temperature)
                    )
                    if point is not None:
                        fit_points.append((temperature, point))
            else:
                fit_points = [
                    (temperature, point)
                    for (point_formula, point_phase, point_quantity, temperature), point
                    in table_points.items()
                    if point_formula == formula
                    and point_phase == phase
                    and point_quantity == quantity.value
                ]

            passing_points: list[
                tuple[Decimal, Observation | _CompilationSeriesCell]
            ] = []
            for temperature, point in sorted(fit_points, key=lambda item: item[0]):
                temperature_K = float(temperature)
                if temperature_K < valid_min or temperature_K > valid_max:
                    continue
                if point.value.kind is not ValueKind.POINT or point.value.point is None:
                    continue
                if fit_settings is None:
                    thermo_record = record.get("thermo_record")
                    if isinstance(thermo_record, Mapping):
                        segment_settings = _sidecar_fit_segments(thermo_record)
                    else:
                        segment_settings = None
                    fit_settings = (
                        str(record.get("formula") or ""),
                        str(record.get("phase") or ""),
                        valid_min,
                        valid_max,
                        segment_settings,
                        bool(record.get("formation_capable")),
                        str(record.get("formation_reason_code") or ""),
                        bool(record.get("is_element_reference")),
                        repr(record.get("reference_pressure_Pa")),
                    )
                fit_value, refusal = evaluate_cached_fit(
                    record,
                    quantity,
                    temperature_K,
                    fit_settings,
                    h_anchor_kJ_mol,
                )
                if refusal is not None or fit_value is None:
                    continue
                printed_value = float(as_decimal(point.value.point))
                # gate_tolerance is the generator's least precise cell allowance;
                # applying it to the accepted observation here verifies the fit
                # still reproduces the value resolved from JANAF at read time.
                if abs(fit_value - printed_value) > gate_tolerance:
                    continue
                passing_points.append((temperature, point))

            if not passing_points:
                continue
            anchor = passing_points[0][1]
            source_observation = (
                anchor.parent if isinstance(anchor, _CompilationSeriesCell) else anchor
            )
            grid = _nasa9_fit_temperature_grid(
                as_decimal(validity["T_min_K"]), as_decimal(validity["T_max_K"])
            )
            if not grid:
                continue
            formation_frames: dict[
                Decimal, tuple[object, Observation]
            ] = {}
            if quantity in {Quantity.DELTA_FH, Quantity.DELTA_FG}:
                product = source_observation.identity.species
                if product is None:
                    continue
                for temperature in grid:
                    basis = _formation_basis_at_temperature(
                        formula, product, temperature
                    )
                    frame_points = [
                        (source_temperature, source_point)
                        for (
                            source_formula,
                            source_phase,
                            source_quantity,
                            source_temperature,
                        ), source_point in table_points.items()
                        if source_formula == formula
                        and source_phase == phase
                        and source_quantity == quantity.value
                        and source_point.identity.reaction == basis.reaction
                        and source_point.identity.formation_elements
                        == basis.formation_elements
                    ]
                    if not frame_points:
                        formation_frames.clear()
                        break
                    _source_temperature, source_point = min(
                        frame_points,
                        key=lambda item: (
                            abs(item[0] - temperature),
                            item[0],
                        ),
                    )
                    frame_observation = (
                        source_point.parent
                        if isinstance(source_point, _CompilationSeriesCell)
                        else source_point
                    )
                    formation_frames[temperature] = (basis, frame_observation)
                if len(formation_frames) != len(grid):
                    continue
            fit_series_id = f"nasa9-fit::{record_id}::{quantity.value}"
            grid_values: list[tuple[Decimal, Decimal]] = []
            for temperature in grid:
                temperature_K = float(temperature)
                if temperature_K < valid_min or temperature_K > valid_max:
                    continue
                fit_value, refusal = evaluate_cached_fit(
                    record,
                    quantity,
                    temperature_K,
                    fit_settings,
                    h_anchor_kJ_mol,
                )
                if refusal is not None or fit_value is None:
                    continue
                grid_values.append((temperature, as_decimal(fit_value)))
            if len(grid_values) != len(grid):
                continue

            fit_notice = Notice(
                kind=NoticeKind.EVALUATED_FROM_FIT_ON_DECLARED_GRID,
                affected_quantities=(quantity,),
                reason=(
                    f"fit_record_id={record_id}; validity_range_K="
                    f"[{_decimal_token(as_decimal(validity['T_min_K']))}, "
                    f"{_decimal_token(as_decimal(validity['T_max_K']))}]; "
                    f"grid_rule={_NASA9_FIT_GRID_RULE}"
                ),
                origin=record_id,
            )
            fit_series = replace(
                source_observation,
                observation_id=fit_series_id,
                identity=anchor.identity,
                value=Value(kind=ValueKind.SERIES, series=tuple(grid_values)),
                notices=source_observation.notices + (fit_notice,),
            )
            for point in _iter_compilation_series_cells(fit_series):
                if not isinstance(point, _CompilationSeriesCell):
                    continue
                temperature = point.identity.temperature_K
                if not isinstance(temperature, State) or not temperature.is_value:
                    continue
                if temperature.value is None or point.value.point is None:
                    continue
                frame_observation = source_observation
                identity = point.identity
                if quantity in {Quantity.DELTA_FH, Quantity.DELTA_FG}:
                    basis, frame_observation = formation_frames[
                        as_decimal(temperature.value)
                    ]
                    identity = replace(
                        frame_observation.identity,
                        temperature_K=State.of(as_decimal(temperature.value)),
                        reaction=basis.reaction,
                        formation_elements=basis.formation_elements,
                    )
                fit_reference = replace(
                    frame_observation,
                    observation_id=point.observation_id,
                    identity=identity,
                    value=point.value,
                    notices=frame_observation.notices + (fit_notice,),
                )
                for engine in _compilation_engines_for_pair(engines, point.identity):
                    attempt = predict_thermo_attempt(
                        engine,
                        fit_reference,
                        invoke_pure_phase=invoke_pure_phase,
                    )
                    prediction = _prediction_from_attempt(
                        engine, fit_reference, attempt
                    )
                    residual, _candidate = _compile_residual_with_lineage(
                        fit_reference,
                        engine,
                        context=context,
                        prediction=prediction,
                        comparison_ids={frame_observation.observation_id},
                        lineage_observation_id=frame_observation.observation_id,
                        _validation_indexes=_validation_indexes,
                    )
                    comparisons.append(
                        _Nasa9FitComparison(
                            record=record,
                            quantity=quantity,
                            temperature_K=as_decimal(temperature.value),
                            engine=engine,
                            reference=fit_reference,
                            residual=residual,
                        )
                    )
    return comparisons


def compilation_tier_census(
    context,
    *,
    engines: Sequence[Engine] | None = None,
    invoke_pure_phase: bool = False,
    audit_compile_residual: bool = True,
) -> dict[str, object]:
    """Per compilation, per quantity, aggregated from scorer decisions.

    ``invoke_pure_phase`` controls whether the scorer attempts MAGEMin or
    ThermoEngine calls. ``audit_compile_residual`` checks a sample of returned
    band/status decisions without rebuilding residuals.
    """

    from simulator.battery.score import (
        ENGINE_CHANNELS,
        ENGINE_COEFFICIENT_SOURCES,
        SCORE_ENGINE_SET,
        EnginePrediction,
        Execution,
        _has_flagged_decision_notice,
        _score_store_with_decisions,
        _validated_score_engines,
        match_status,
        comparison_candidates,
        counts_as_constraint,
        is_compilation_source,
        is_internal_consistency,
        is_sf04_workbook,
        _score_predict_with_engine,
        rail_for_quantity,
        NO_HEADLINE_RAIL_TOKEN,
    )
    from simulator.battery.enums import ExecutionState

    engine_set = (
        _validated_score_engines(tuple(engines))
        if engines is not None
        else SCORE_ENGINE_SET
    )
    buckets: dict[tuple[str, str], dict[str, object]] = {}
    measured: dict[str, int] = defaultdict(int)
    for obs in filter(counts_as_constraint, comparison_candidates(context)):
        quantity = quantity_token(obs.identity) if isinstance(obs.identity, Identity) else None
        formula = (
            obs.identity.species.formula
            if isinstance(obs.identity, Identity)
            and obs.identity.species is not None
            else ""
        )
        rail = rail_for_quantity(quantity, species_formula=formula)
        measured[NO_HEADLINE_RAIL_TOKEN if rail is None else rail.value] += 1

    series_cells = 0
    banded_series_cells = 0
    transition_series_cells = 0
    reachable = 0
    walked = 0

    def bucket(family: str, quantity: str) -> dict[str, object]:
        key = (family, quantity)
        found = buckets.get(key)
        if found is None:
            found = {
                "reachable": 0,
                "engine_values": 0,
                "numeric": 0,
                "definitional": 0,
                "same_source": 0,
                "independent": 0,
                "unknown": 0,
                "match_same_source": 0,
                "match_independent": 0,
                "no_band": 0,
                "residuals": [],
                "decision_strata": [],
                "refused": defaultdict(int),
            }
            buckets[key] = found
        return found

    reused_attempts: dict[tuple[str, Engine], ThermoAttempt] = {}

    def census_predict(engine, observation, **kwargs):
        origin = context.origins.get(observation.observation_id)
        if not (
            is_compilation_evidence(observation)
            or is_compilation_source(observation.source_id, origin)
        ):
            return EnginePrediction(
                engine=engine,
                channel=ENGINE_CHANNELS[engine],
                execution=Execution(state=ExecutionState.NOT_PROBED),
                coefficient_sources=ENGINE_COEFFICIENT_SOURCES[engine],
                lineage_complete=False,
                refusal_reason=RefusalReason.UNSUPPORTED,
                refusal_detail={"reason": "census-non-compilation"},
                identity=observation.identity if isinstance(observation.identity, Identity) else None,
            )
        temperature = (
            observation.identity.temperature_K
            if isinstance(observation.identity, Identity)
            else None
        )
        nonpositive = (
            isinstance(temperature, State)
            and temperature.is_value
            and temperature.value is not None
            and as_decimal(temperature.value) <= 0
        )
        quantity = (
            quantity_token(observation.identity)
            if isinstance(observation.identity, Identity)
            else None
        )
        if (
            engine is Engine.VAPOROCK
            and quantity is Quantity.S
            and isinstance(observation.identity, Identity)
        ):
            phase_refusal = _b1259_element_reference_phase_refusal(
                observation,
                observation.identity,
                quantity,
                origin=observation.observation_id,
            )
            if phase_refusal is not None:
                return _prediction_from_attempt(
                    engine, observation, phase_refusal
                )
        if not nonpositive and quantity in _THERMO_QUANTITIES and isinstance(
            observation.identity, Identity
        ):
            identity_outcome = identity_equal(
                observation.identity, observation.identity
            )
            if identity_outcome.kind is not IdentityEqualKind.EQUAL:
                kind = identity_outcome.kind
                reason = (
                    RefusalReason.IDENTITY_MISMATCH
                    if kind is IdentityEqualKind.IDENTITY_MISMATCH
                    else RefusalReason.INVALID_IDENTITY
                    if kind is IdentityEqualKind.INVALID_IDENTITY
                    else RefusalReason.IDENTITY_UNKNOWN
                )
                attempt = _refuse(
                    reason,
                    "identity_equal",
                    quantity=quantity,
                    origin=observation.observation_id,
                    extra={
                        "fields": list(identity_outcome.fields),
                        "detail": identity_outcome.detail,
                    },
                )
                return _prediction_from_attempt(engine, observation, attempt)
        if engine is Engine.INTERNAL_ANALYTICAL:
            return _score_predict_with_engine(engine, observation, **kwargs)
        cache_key = (parent_observation_id(observation.observation_id), engine)
        vaporock_gas_table = (
            engine is Engine.VAPOROCK
            and isinstance(observation.identity, Identity)
            and observation.identity.species is not None
            and isinstance(observation.identity.species.phase, State)
            and observation.identity.species.phase.is_value
            and observation.identity.species.phase.value is Phase.G
        )
        reuse = (
            engine is not Engine.INTERNAL_ANALYTICAL
            and not invoke_pure_phase
            and not nonpositive
            and not vaporock_gas_table
        )
        attempt = reused_attempts.get(cache_key) if reuse else None
        if attempt is None:
            attempt = predict_thermo_attempt(
                engine,
                observation,
                invoke_pure_phase=invoke_pure_phase,
            )
            if reuse:
                reused_attempts[cache_key] = attempt
        return _prediction_from_attempt(engine, observation, attempt)

    scored_residuals, _candidates, decision_strata = _score_store_with_decisions(
        context,
        engines=engine_set,
        include_diagnostics=True,
        predict=census_predict,
    )

    for obs in context.observations.values():
        origin = context.origins.get(obs.observation_id)
        if is_internal_consistency(origin) or is_sf04_workbook(obs):
            continue
        if not (
            is_compilation_evidence(obs)
            or is_compilation_source(obs.source_id, origin)
        ):
            continue
        quantity = quantity_token(obs.identity) if isinstance(obs.identity, Identity) else None
        if (
            obs.value.kind is ValueKind.SERIES
            and obs.value.series
            and quantity is Quantity.TRANSITION_TEMPERATURE
        ):
            transition_series_cells += len(obs.value.series)
            continue
        expanded = _compilation_series_pairs(obs, origin) is not None
        if expanded:
            point_count = _compilation_series_point_count(obs, origin)
            series_cells += point_count
            if quantity in _THERMO_QUANTITIES:
                banded_series_cells += point_count
        family = compilation_family(obs.source_id, origin)
        walked += 1
        if walked % 2000 == 0:
            print(
                f"compilation census observations={walked} points={reachable}",
                flush=True,
            )
        for point in _iter_compilation_series_cells(obs, origin):
            if point.value.kind is not ValueKind.POINT or point.value.point is None:
                continue
            token = quantity_token(point.identity) if isinstance(point.identity, Identity) else None
            row = bucket(family, token.value if token is not None else "unknown")
            row["reachable"] += 1
            reachable += 1
            if isinstance(point.identity, Identity) and _point_is_definitional(
                point.identity, source_id=point.source_id
            ):
                row["definitional"] += 1

    for residual in scored_residuals:
        observation = reference_observation(context.observations, residual.reference)
        if observation is None:
            continue
        origin = compilation_origin(residual.reference, context.origins)
        if not (
            is_compilation_evidence(observation)
            or is_compilation_source(observation.source_id, origin)
        ):
            continue
        quantity = quantity_token(observation.identity) if isinstance(observation.identity, Identity) else None
        if quantity is None:
            continue
        family = compilation_family(observation.source_id, origin)
        row = bucket(family, quantity.value)
        if residual.execution.state is ExecutionState.PRODUCED:
            row["engine_values"] += 1
        if residual.status is ResidualStatus.EXCLUDED:
            continue
        if residual.numeric is None or residual.status is ResidualStatus.REFUSED:
            if residual.refusal is not None:
                key = _refusal_key(residual.refusal.reason, residual.refusal.detail)
                row["refused"][key] += 1
            continue
        row["numeric"] += 1
        if point_error_eligible(residual.status) and not _has_flagged_decision_notice(residual):
            row["residuals"].append(residual.numeric.value)
        # An unbanded decision is the more specific bucket and owns same-source rows.
        if residual.status is ResidualStatus.NO_BAND:
            row["no_band"] += 1
        elif residual.source_relation in {SourceRelation.SAME_INPUT, SourceRelation.TRAINING}:
            row["same_source"] += 1
        elif residual.source_relation is SourceRelation.INDEPENDENT:
            row["independent"] += 1
        else:
            row["unknown"] += 1
        if residual.status is ResidualStatus.MATCH:
            if residual.source_relation in {SourceRelation.SAME_INPUT, SourceRelation.TRAINING}:
                row["match_same_source"] += 1
            elif residual.source_relation is SourceRelation.INDEPENDENT:
                row["match_independent"] += 1

    if audit_compile_residual:
        audited = 0
        for residual in scored_residuals:
            observation = reference_observation(context.observations, residual.reference)
            origin = compilation_origin(residual.reference, context.origins)
            if observation is None or not (
                is_compilation_evidence(observation)
                or is_compilation_source(observation.source_id, origin)
            ):
                continue
            if residual.numeric is None or residual.numeric.decision_band is None:
                continue
            if residual.status not in {ResidualStatus.MATCH, ResidualStatus.MISMATCH}:
                continue
            # An explicit compiler verdict takes precedence over a retained
            # uncertainty band. Audit ordinary comparisons with the metric owner.
            expected = residual.numeric.verdict or match_status(residual.numeric).value
            if expected != residual.status.value:
                raise RuntimeError(
                    f"scored compilation status/band mismatch {residual.reference}"
                )
            audited += 1
            if audited == 3:
                break

    for stratum in decision_strata:
        row = bucket(str(stratum["family"]), str(stratum["quantity"]))
        row["decision_strata"].append(stratum)
    fit_comparisons = _nasa9_fit_comparisons(
        context,
        engines=engine_set,
        invoke_pure_phase=invoke_pure_phase,
    )
    fit_buckets: dict[tuple[str, str, str, str], dict[str, object]] = {}
    for comparison in fit_comparisons:
        record = comparison.record
        residual = comparison.residual
        key = (
            str(record.get("formula") or "unknown"),
            str(record.get("phase") or "unknown"),
            comparison.quantity.value,
            comparison.engine.value,
        )
        row = fit_buckets.setdefault(
            key,
            {
                "reachable": 0,
                "numeric": 0,
                "definitional": 0,
                "refused": defaultdict(int),
            },
        )
        row["reachable"] += 1
        if residual.status is ResidualStatus.EXCLUDED:
            row["definitional"] += 1
            continue
        if residual.numeric is None or residual.status is ResidualStatus.REFUSED:
            refusal_key = (
                _refusal_key(residual.refusal.reason, residual.refusal.detail)
                if residual.refusal is not None
                else residual.status.value
            )
            row["refused"][refusal_key] += 1
        else:
            row["numeric"] += 1
    fit_rows = [
        {
            "formula": formula,
            "phase": phase,
            "quantity": quantity,
            "engine": engine,
            "reachable": row["reachable"] - row["definitional"],
            "definitional": row["definitional"],
            "numeric": row["numeric"],
            "refused": dict(sorted(row["refused"].items())),
        }
        for (formula, phase, quantity, engine), row in sorted(fit_buckets.items())
    ]
    from simulator.reference_data.janaf import formula_composition

    regolith_elements = {"Na", "K", "Mg", "Fe", "Si", "Ca", "Al", "Ti", "Mn", "Cr"}
    regolith_fit_rows = []
    for row in fit_rows:
        composition = formula_composition(str(row["formula"])) or ()
        elements = {element for element, _count in composition}
        phase = str(row["phase"]).split(":", 1)[0].lower()
        is_regolith_oxide = "O" in elements and bool(elements & regolith_elements)
        is_regolith_gas = phase in {"g", "gas"} and (
            bool(elements & regolith_elements) or str(row["formula"]) in {"O", "O2"}
        )
        if is_regolith_oxide or is_regolith_gas:
            regolith_fit_rows.append(row)
    rendered = []
    for (family, quantity), row in sorted(buckets.items()):
        rendered.append(
            {
                "family": family,
                "quantity": quantity,
                "reachable": row["reachable"] - row["definitional"],
                "definitional": row["definitional"],
                "engine_values": row["engine_values"],
                "numeric": row["numeric"],
                "same_source": row["same_source"],
                "independent": row["independent"],
                "unknown": row["unknown"],
                "match_same_source": row["match_same_source"],
                "match_independent": row["match_independent"],
                "no_band": row["no_band"],
                "median_abs_residual": _median_abs(row["residuals"]),
                "decision_strata": row["decision_strata"],
                "refused": dict(sorted(row["refused"].items())),
            }
        )
    return {
        "measured_candidates_by_rail": dict(sorted(measured.items())),
        "comparison_candidates": sum(measured.values()),
        "reachable_points": reachable,
        "series_cells_expanded": series_cells,
        "banded_series_cells_expanded": banded_series_cells,
        "transition_temperature_series_cells_left": transition_series_cells,
        "rows": rendered,
        "fit_rows": fit_rows,
        "fit_comparison_points": len(fit_comparisons),
        "regolith_species_table": {
            "elements": sorted(regolith_elements),
            "rows": regolith_fit_rows,
        },
    }
