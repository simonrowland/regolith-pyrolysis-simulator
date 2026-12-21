"""Content-stable observation / point id fragments (F4 / S15 R-ord).

Durable ids must not embed list ordinals (segment-N, row=N, ::point:N).
Key by published temperature, column/field name, or closed T-bounds instead.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, Mapping

from simulator.battery.enums import Engine, Quantity, Rail
from simulator.battery.records import INITIAL_CHARGE_ONLY_PROXY_FLAG


_ENGINE_ID_VALUES = frozenset(item.value for item in Engine)
_QUANTITY_ID_VALUES = frozenset(item.value for item in Quantity)
_RAIL_ID_VALUES = frozenset(item.value for item in Rail)


class PinChannel(StrEnum):
    INTERNAL_ANALYTICAL = "internal-analytical"
    NASA_CEA_9 = "nasa_cea_9"
    VAPOUR_RAIL_PSAT = "vapour_rail_psat"
    ELLINGHAM = "ellingham"
    NASA_CEA_VS_ELLINGHAM = "nasa_cea_vs_ellingham"
    VAPOROCK = "vaporock"
    MASS_SPEC = "mass_spec"
    MELTS = "melts"
    ALPHAMELTS = "alphamelts"
    THERMOENGINE = "thermoengine"
    MAGEMIN = "magemin"
    OPENIMCC = "openimcc"
    TABLE_SELF_CHECK = "table_self_check"


CHANNEL_NASA_CEA = PinChannel.NASA_CEA_9.value
CHANNEL_ELLINGHAM = PinChannel.ELLINGHAM.value
CHANNEL_CEA_VS_ELLINGHAM = PinChannel.NASA_CEA_VS_ELLINGHAM.value
CHANNEL_VAPOUR_RAIL_PSAT = PinChannel.VAPOUR_RAIL_PSAT.value
CHANNEL_TABLE_SELF_CHECK = PinChannel.TABLE_SELF_CHECK.value
QUANTITY_DELTA_FG_KJ_MOL = "delta_fG_kJ_mol"
QUANTITY_DELTA_FG_KJ_PER_MOL_O2 = "delta_fG_kJ_per_mol_O2"
QUANTITY_LOG10_KF = "log10_Kf"
QUANTITY_LOG10_PSAT = "log10_Psat_over_P0"

_COMPILATION_COMPARISON_CHANNELS = frozenset(
    {
        CHANNEL_NASA_CEA,
        CHANNEL_ELLINGHAM,
        CHANNEL_CEA_VS_ELLINGHAM,
        CHANNEL_VAPOUR_RAIL_PSAT,
        PinChannel.TABLE_SELF_CHECK.value,
    }
)
_COMPILATION_COMPARISON_QUANTITIES = frozenset(
    {
        QUANTITY_DELTA_FG_KJ_MOL,
        QUANTITY_DELTA_FG_KJ_PER_MOL_O2,
        QUANTITY_LOG10_KF,
        QUANTITY_LOG10_PSAT,
    }
)
_SERIES_POINT_SUFFIX_PATTERN = re.compile(
    r"^(?P<temperature>[^:]+)(?::row=(?P<row>[^:]*))?"
    r"(?::h=(?P<digest>[^:]+))?$"
)
_LEGACY_WRAPPED_REFERENCE_PATTERN = re.compile(
    r"^(?P<prefix>[^:]+)::(?P<reference>.+)::(?P<engine>"
    + "|".join(re.escape(engine.value) for engine in Engine)
    + r")$"
)
SeriesPointIdParts = tuple[str, str, str, str, str]


@dataclass(frozen=True)
class AmbiguousSeriesPointId:
    """Possible parses when a source prefix cannot be distinguished from a record."""

    candidates: tuple[SeriesPointIdParts, ...]


def parse_series_point_id(
    value: object,
) -> SeriesPointIdParts | AmbiguousSeriesPointId | None:
    """Parse a stored point id without guessing whether its prefix is a source."""

    if not isinstance(value, str):
        return None
    record_prefix, marker, suffix = value.partition("::T=")
    if not marker:
        return None
    match = _SERIES_POINT_SUFFIX_PATTERN.fullmatch(suffix)
    if match is None:
        return None
    tail = (
        match.group("temperature"),
        match.group("row") or "",
        match.group("digest") or "",
    )
    source_stripped = ("", record_prefix, *tail)
    source, separator, record = record_prefix.partition("::")
    if not separator or not source or not record:
        return source_stripped
    source_prefixed = (source, record, *tail)
    return AmbiguousSeriesPointId((source_stripped, source_prefixed))


def _identity_interpretations(value: object) -> tuple[str, ...]:
    """Return identities carried by scorer, compilation, and legacy keys."""

    if not isinstance(value, str):
        return ()
    from simulator.battery.score import _residual_key_parts

    identities: list[str] = []
    pending = [value]
    visited: set[str] = set()
    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        if current.startswith("engine:"):
            marker, separator, suffix = current.partition(":")
            engine, separator, reference = suffix.partition(":")
            if marker == "engine" and separator and engine and reference:
                if reference not in identities:
                    identities.append(reference)
                pending.append(reference)

        # Compilation comparison keys put the referenced observation in
        # field two; residual keys put it in the head. Recognize the former
        # before the generic four-field residual grammar so the compilation
        # id cannot be mistaken for the observation identity.
        comparison_fields = current.rsplit("::", 2)
        if len(comparison_fields) == 3:
            comparison_prefix, comparison_channel, comparison_quantity = (
                comparison_fields
            )
            _compilation_id, separator, reference = comparison_prefix.partition(
                "::"
            )
            if (
                separator
                and _compilation_id
                and reference
                and comparison_channel in _COMPILATION_COMPARISON_CHANNELS
                and comparison_quantity
                in _COMPILATION_COMPARISON_QUANTITIES
                and (
                    _residual_temperature_parts(reference) is not None
                    or parse_series_point_id(reference) is not None
                )
            ):
                if reference not in identities:
                    identities.append(reference)
                pending.append(reference)
                continue

        legacy_fields = current.split("::")
        if len(legacy_fields) in {4, 7}:
            source, record_temperature, engine, quantity = legacy_fields[:4]
            temperature_parts = _residual_temperature_parts(record_temperature)
            has_pin_suffix = len(legacy_fields) == 4 or (
                all(legacy_fields[4:6])
                and legacy_fields[6] in _ENGINE_ID_VALUES
            )
            if (
                source
                and quantity
                and (quantity in _QUANTITY_ID_VALUES or len(legacy_fields) == 7)
                and temperature_parts is not None
                and engine in _ENGINE_ID_VALUES
                and has_pin_suffix
            ):
                record, _temperature = temperature_parts
                for identity in (
                    f"{source}::{record_temperature}",
                    f"{source}::{record}",
                    record,
                ):
                    if identity not in identities:
                        identities.append(identity)
                    pending.append(identity)
                continue

        residual_parts = _residual_key_parts(current)
        point_id = current
        is_residual_key = (
            residual_parts is not None
            and residual_parts[1] in _QUANTITY_ID_VALUES | {"quantity_unknown"}
            and residual_parts[2] in _RAIL_ID_VALUES
        )
        if is_residual_key and residual_parts is not None:
            head, _quantity, _rail, _engine = residual_parts
            if head and head not in identities:
                identities.append(head)
            if head != current:
                pending.append(head)
            point_id = head
        else:
            wrapped = _LEGACY_WRAPPED_REFERENCE_PATTERN.fullmatch(current)
            if wrapped is not None:
                reference = wrapped.group("reference")
                if reference not in identities:
                    identities.append(reference)
                pending.append(reference)
        temperature_reference = temperature_identity_parts(point_id)
        if temperature_reference is not None:
            identity = temperature_reference[0]
            if identity and identity not in identities:
                identities.append(identity)
        temperature_parts = _residual_temperature_parts(point_id)
        if temperature_parts is not None:
            point_id = temperature_parts[0]
        parsed = parse_series_point_id(point_id)
        if isinstance(parsed, AmbiguousSeriesPointId):
            candidates = parsed.candidates
        elif parsed is not None:
            candidates = (parsed,)
        else:
            continue
        for source, record, _temperature, _row, _digest in candidates:
            for identity in (f"{source}::{record}" if source else record, record):
                if identity and identity not in identities:
                    identities.append(identity)
    return tuple(identities)


def temperature_identity_parts(value: str) -> tuple[str, str] | None:
    """Return the record and temperature from a point id or legacy ``record:T=`` id."""

    point = parse_series_point_id(value)
    if isinstance(point, tuple):
        source, record, temperature, _row, _digest = point
        return (f"{source}::{record}" if source else record, temperature)
    if isinstance(point, AmbiguousSeriesPointId):
        return None
    parts = _residual_temperature_parts(value)
    if parts is None:
        return None
    prefix, temperature = parts
    return (prefix, str(temperature))


def residual_temperature(value: object) -> Decimal | None:
    """Read a residual ``:T=`` suffix without consuming a stored point suffix."""

    parts = _residual_temperature_parts(value)
    return None if parts is None else parts[1]


def _residual_temperature_parts(value: object) -> tuple[str, Decimal] | None:
    """Split one numeric residual temperature suffix from its identity."""

    if not isinstance(value, str):
        return None
    index = value.rfind(":T=")
    if index <= 0 or value[index - 1] == ":":
        return None
    token = value[index + 3 :]
    if not token or ":" in token:
        return None
    try:
        temperature = Decimal(token)
    except InvalidOperation:
        return None
    return (value[:index], temperature) if temperature.is_finite() else None


def temperature_token(value: Any) -> str:
    """Canonical temperature fragment for an id (as-published when given a str)."""

    if value is None:
        raise ValueError("temperature token is required for a content-stable id")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("temperature token is empty")
        return text
    if isinstance(value, Decimal):
        return format(value, "f")
    return format(Decimal(str(value)), "f")


def phase_window_suffix(
    quantity: str,
    *,
    lower_K: Any = None,
    upper_K: Any = None,
) -> str:
    """JANAF series segment key from closed T-bounds, not ordinal segment index."""

    lo = "open" if lower_K is None else temperature_token(lower_K)
    hi = "open" if upper_K is None else temperature_token(upper_K)
    if lo == "open" and hi == "open":
        return f"{quantity}:phase-window:whole"
    return f"{quantity}:phase-window:T={lo}..{hi}"


def _name_slug(name: str) -> str:
    return "-".join(str(name).strip().lower().split())


def tabulated_cell_suffix(
    quantity: str,
    *,
    temperature: Any,
    column: str,
    basis: str | None = None,
    name: str | None = None,
    extra: str | None = None,
) -> str:
    """USGS (and peers) cell key: quantity + T + column (+ printed name) — no row ordinal."""

    mid = f"{basis}:" if basis else ""
    suffix = f"{quantity}:{mid}T={temperature_token(temperature)}:col={column}"
    if name:
        suffix = f"{suffix}:name={_name_slug(name)}"
    if extra:
        suffix = f"{suffix}:{extra}"
    return suffix


def series_row_extra(
    raw_item: Any,
    *,
    parent_id: str | None = None,
    include_locator: bool = True,
) -> str | None:
    """Content suffix for a series row when T alone is not unique.

    Prefer a printed row label (run / sample / locator.paragraph) plus a
    short sha1 of the row payload with temperature fields removed. Distinct
    printed rows rematerialize to distinct ids without encounter ordinals.
    New row/point containers can retain the full printed locator in that
    payload; legacy series children leave it out to preserve their ids.
    """

    if not isinstance(raw_item, Mapping):
        return None
    parts: list[str] = []
    label = raw_item.get("run")
    if label is None:
        label = raw_item.get("sample")
    if label is None:
        loc = raw_item.get("locator")
        if isinstance(loc, Mapping):
            label = loc.get("paragraph") or loc.get("row")
    if label is not None and str(label).strip():
        parts.append(f"row={_name_slug(str(label))}")
    point_conditions = raw_item.get("point_conditions")
    recorded_run_id = (
        point_conditions.get("run_id")
        if isinstance(point_conditions, Mapping)
        else None
    )
    run_state = (
        recorded_run_id.get("state")
        if isinstance(recorded_run_id, Mapping)
        else None
    )
    if isinstance(run_state, Mapping) and run_state.get("tag") == "value":
        recorded_run_id = run_state.get("value")
    is_demaria_derived_step = (
        isinstance(recorded_run_id, str)
        and recorded_run_id.startswith("demaria-1973:")
    )
    is_legacy_demaria_quoted_na_row = (
        isinstance(parent_id, str)
        and parent_id.endswith(
            "demaria_1973_na_psat_table1_quoted_demaria_1971"
        )
        and (
            raw_item.get("sample") == "12022"
            and raw_item.get("T_K") in (1300, 1400)
            or (
                raw_item.get("sample") == "12065"
                and raw_item.get("T_K") in (1300, 1400, 1500)
            )
        )
    )
    # These fields annotate a row's identity or provenance without changing
    # De Maria 1973's printed content, so declaring them must not rename its
    # point id. Other sources keep their existing hash inputs.
    skip = {
        "T_K",
        "T_C",
        "temperature_K",
        "temperature_quote",
        "quote",
        "composition_role",
        "derived_from",
        "duplicate_of_observation_id",
    }
    if is_demaria_derived_step and is_legacy_demaria_quoted_na_row:
        # These five quoted Na points already hashed source-composition
        # metadata in green. Ignore only fields added since then; retain the
        # original sample, composition, source text, and basis in the digest.
        skip.update(
            {
                "admission_status",
                "composition_source_kind",
                "composition_source_locator",
                "printed_composition_source_locator",
                "smales_method_by_oxide",
                "composition_overlay_wt_pct",
                "point_conditions",
            }
        )
        if raw_item.get("sample") == "12065":
            # This field was added to 12065 after green; 12022 had it already.
            skip.add("composition_basis")
    elif is_demaria_derived_step:
        # De Maria's row label already contains the sample token, and these
        # source annotations are carried beside the printed point data.
        skip.update(
            {
                "admission_status",
                "composition_from_sample_catalog",
                "composition_source_kind",
                "composition_source_observation_id",
                "composition_basis",
                "printed_composition",
                "printed_composition_source",
                "printed_composition_source_locator",
                "composition_source",
                "composition_source_locator",
                "sample_oxide_composition_wt_pct",
                "composition_overlay_wt_pct",
                "smales_method_by_oxide",
            }
        )
        if (
            not is_legacy_demaria_quoted_na_row
            and label is not None
            and raw_item.get("sample") == label
        ):
            skip.add("sample")
    printed_species = raw_item.get("species_as_printed")
    if isinstance(printed_species, str) and printed_species in (
        raw_item.get("sample"),
        raw_item.get("formula"),
    ):
        # Repeating the row's sample/formula must not change its stable id.
        skip.add("species_as_printed")
    if not include_locator:
        skip.add("locator")
    residual = {k: raw_item[k] for k in raw_item if k not in skip}
    point_conditions = residual.get("point_conditions")
    if isinstance(point_conditions, Mapping):
        # Keep measured conditions in the hash; only discard De Maria's
        # derived join key, evidence reference, and typed unknown oxygen
        # placeholder.
        ignored_conditions: set[str] = set()
        if is_demaria_derived_step:
            ignored_conditions.update(
                {"run_id", "phase_evidence", "cell_material"}
            )
        oxygen = point_conditions.get("fO2_log")
        oxygen_state = oxygen.get("state") if isinstance(oxygen, Mapping) else None
        if (
            is_demaria_derived_step
            and isinstance(oxygen_state, Mapping)
            and oxygen_state.get("tag") == "unknown"
        ):
            ignored_conditions.add("fO2_log")
        retained_conditions = {
            key: value
            for key, value in point_conditions.items()
            if key not in ignored_conditions
        }
        # d89649a90c hashed an unknown join composition for Shornikov,
        # a source gap for De Maria and no composition for Piacente. Restore
        # those inputs only in this hash copy. Keep measured x and marker data.
        match retained_conditions.get("composition"):
            case {"state": {"value": {"basis": basis}}}:
                if basis == "figure_read_join_mole_percent" and parent_id in (
                    "shornikov-2016-cao-mgo-silicate::shornikov_2016_fig1a_SiO2_rein1965_activity",
                    "shornikov-2016-cao-mgo-silicate::shornikov_2016_fig1b_SiO2_rein1965_activity",
                ) and "x_mole_pct_read" in residual:
                    reason = (
                        "Printed composition is mole percent. AmountBasis has no mole-percent "
                        "token, so these mole percents are not stored as a mole fraction."
                    )
                    retained_conditions["composition"] = {
                        "state": {"tag": "unknown", "reason": reason},
                        "locator": {"page": 2, "pdf_page_index": 1, "figure": "1", "note": reason},
                    }
                elif raw_item.get("composition_role") == INITIAL_CHARGE_ONLY_PROXY_FLAG:
                    piacente = (
                        parent_id == "kems-007-costa-2015::costa_2015_mg_partial_pressure_re_piacente_comparator"
                        and basis == "oxide_mole_fraction_from_assumed_Fo90Fa10"
                    )
                    demaria = (
                        parent_id == "kems-022-demaria-1971::demaria_1971_k_psat_figure2_digitized"
                        and residual.get("series") == "sample_12065_square_line"
                        and basis == "natural_bulk_oxide_mass_percent"
                    )
                    if piacente or demaria:
                        residual.pop("flag", None)
                        del retained_conditions["composition"]
                    if demaria:
                        residual["composition_source_gap"] = (
                            "DeMaria 1971 does not print a bulk composition for sample 12065. "
                            "The p. 1375 section reports differences in chemical composition "
                            "without tabulating the charge oxides; no external composition is imported."
                        )
        if retained_conditions:
            residual["point_conditions"] = retained_conditions
        elif is_demaria_derived_step or point_conditions:
            # Preserve originally empty maps, but omit newly emptied ones.
            residual.pop("point_conditions")
    if residual:
        blob = json.dumps(residual, sort_keys=True, default=str, separators=(",", ":"))
        digest = hashlib.sha1(blob.encode("utf-8")).hexdigest()[:12]
        parts.append(f"h={digest}")
    return ":".join(parts) if parts else None



def series_point_id(
    parent_id: str,
    *,
    temperature: Any = None,
    field: str | None = None,
    extra: str | None = None,
) -> str:
    """Exploded series / multi-field child id without an encounter-order index."""

    if field:
        base = f"{parent_id}::field:{field}"
        return f"{base}:{extra}" if extra else base
    if temperature is not None:
        base = f"{parent_id}::T={temperature_token(temperature)}"
        return f"{base}:{extra}" if extra else base
    # No temperature: the printed row/content suffix is the identity.
    # An encounter index would rename the row when the table is reordered.
    if extra:
        return f"{parent_id}::{extra}"
    raise ValueError(
        "series point id requires a temperature, field name, or printed-row identity (no ordinal index)"
    )


def cao_raw_pca_id(*, temperature: Any) -> str:
    return f"cao_raw_pCa:T={temperature_token(temperature)}"
