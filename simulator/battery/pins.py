"""v2.1 pin_band_records: independent baseline, never regenerated from residuals.

never_widen: a live residual outside its pin_band is a pin FAILURE, never a
re-centre. Changed identity preserves the old pin as a tombstone. Missing
live result is a coverage failure.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from simulator.battery.enums import (
    Engine,
    MetricOperation,
    Quantity,
    ResidualStatus,
    residual_status_token,
)
from simulator.battery.compilation_tier import parent_observation_id
from simulator.battery.migrate import REPO_ROOT, load_yaml
from simulator.battery.records import Residual, as_decimal

PINS_PATH = REPO_ROOT / "data" / "battery" / "pins.yaml"
GIBBS_LEDGER = REPO_ROOT / "data" / "literature" / "gibbs_battery_residual_ledger.yaml"
DIFFERENTIAL_LEDGER = (
    REPO_ROOT / "data" / "literature" / "species_rail_differential_ledger.yaml"
)
VAPOUR_PINS = REPO_ROOT / "data" / "vapour_rail_validation_pins.yaml"

_UNATTRIBUTED_PIN_COUNT_FIELD = "unattributed_unmatched_count"


class PinWidenError(ValueError):
    """Raised when a pin_band would widen relative to the committed baseline."""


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


# Legacy residual channel map used by battery score reporting. Compilation pin
# checks use the explicit per-reference sidecar channel map below.
PIN_CHANNEL_ENGINES: Mapping[PinChannel, Engine] = {
    PinChannel.INTERNAL_ANALYTICAL: Engine.INTERNAL_ANALYTICAL,
    PinChannel.NASA_CEA_9: Engine.INTERNAL_ANALYTICAL,
    PinChannel.ELLINGHAM: Engine.INTERNAL_ANALYTICAL,
    PinChannel.VAPOROCK: Engine.VAPOROCK,
    PinChannel.ALPHAMELTS: Engine.ALPHAMELTS,
    PinChannel.THERMOENGINE: Engine.THERMOENGINE,
    PinChannel.MAGEMIN: Engine.MAGEMIN,
    PinChannel.OPENIMCC: Engine.OPENIMCC,
}
PIN_COMPILATION_CHANNEL_ENGINES: Mapping[PinChannel, Engine] = {
    PinChannel.NASA_CEA_9: Engine.NASA_CEA_9,
    PinChannel.ELLINGHAM: Engine.ELLINGHAM,
}


@dataclass(frozen=True)
class PinBandRecord:
    key: str
    expected_outcome: str
    evidence: str
    aliases: tuple[str, ...] = ()
    centre: Decimal | None = None
    metric_operation: str | None = None
    metric_unit: str | None = None
    pin_band_value: Decimal | None = None
    pin_band_unit: str | None = None
    expected_admission: str | None = None
    tombstone: bool = False
    old_key: str | None = None

    def width(self) -> Decimal | None:
        return self.pin_band_value


def _dec(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return as_decimal(value)
    except (TypeError, ValueError, ArithmeticError):
        return None


def pin_from_plain(payload: Mapping[str, Any]) -> PinBandRecord:
    metric = payload.get("metric") or {}
    band = payload.get("pin_band") or {}
    aliases = payload.get("aliases") or ()
    return PinBandRecord(
        key=str(payload["key"]),
        expected_outcome=str(payload["expected_outcome"]),
        evidence=str(payload["evidence"]),
        aliases=tuple(str(a) for a in aliases),
        centre=_dec(payload.get("centre")),
        metric_operation=None if not metric else str(metric.get("operation")),
        metric_unit=None if not metric else str(metric.get("unit")),
        pin_band_value=_dec(band.get("value") if isinstance(band, Mapping) else None),
        pin_band_unit=None if not isinstance(band, Mapping) else str(band.get("unit") or ""),
        expected_admission=(
            None if payload.get("expected_admission") is None else str(payload["expected_admission"])
        ),
        tombstone=bool(payload.get("tombstone")),
        old_key=None if payload.get("old_key") is None else str(payload["old_key"]),
    )


def pin_to_plain(record: PinBandRecord) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "key": record.key,
        "expected_outcome": record.expected_outcome,
        "evidence": record.evidence,
    }
    if record.aliases:
        payload["aliases"] = list(record.aliases)
    if record.centre is not None:
        payload["centre"] = str(record.centre)
    if record.metric_operation and record.metric_unit:
        payload["metric"] = {
            "operation": record.metric_operation,
            "unit": record.metric_unit,
        }
    if record.pin_band_value is not None:
        payload["pin_band"] = {
            "value": str(record.pin_band_value),
            "unit": record.pin_band_unit or "",
        }
    if record.expected_admission is not None:
        payload["expected_admission"] = record.expected_admission
    if record.tombstone:
        payload["tombstone"] = True
    if record.old_key:
        payload["old_key"] = record.old_key
    return payload


def _pin_reference_identities(record: PinBandRecord | str) -> tuple[str, ...]:
    """Return the identity and parsed reference for one pin key or record."""

    from simulator.battery.score import _residual_key_parts
    from simulator.battery.stable_ids import (
        _identity_interpretations,
        temperature_identity_parts,
    )

    keys = (
        (record,)
        if isinstance(record, str)
        else (record.key, *record.aliases, record.old_key)
    )
    identities: list[str] = []
    for key in keys:
        if not key:
            continue
        if key not in identities:
            identities.append(key)
        for identity in _identity_interpretations(key):
            if identity and identity not in identities:
                identities.append(identity)
        parsed = _residual_key_parts(key)
        if parsed is None:
            continue
        reference = parsed[1] if _pin_comparison_key(key) is not None else parsed[0]
        if reference and reference not in identities:
            identities.append(reference)
        temperature_parts = temperature_identity_parts(reference)
        if temperature_parts is not None:
            record_reference = temperature_parts[0]
            if record_reference and record_reference not in identities:
                identities.append(record_reference)
    return tuple(identities)


def _pin_exact_reference_identities(record: PinBandRecord) -> tuple[str, ...]:
    """Return only the references used by exact live-value pin matching."""

    from simulator.battery.score import _residual_key_parts

    keys = (record.key, *record.aliases, record.old_key)
    references: list[str] = []
    for key in keys:
        if not key:
            continue
        parsed = _residual_key_parts(key)
        if parsed is None:
            reference = key
        elif _pin_comparison_key(key) is not None:
            reference = parsed[1]
        else:
            reference = parsed[0]
        if reference and reference not in references:
            references.append(reference)
    return tuple(references)


def load_pins(path: Path | None = None) -> dict[str, Any]:
    target = path or PINS_PATH
    doc = load_yaml(target)
    if not isinstance(doc, Mapping):
        raise ValueError(f"{target} is not a mapping")
    records = [pin_from_plain(row) for row in doc.get("pin_band_records") or [] if isinstance(row, Mapping)]
    key_map = {str(k): str(v) for k, v in (doc.get("key_map") or {}).items()}
    for record in records:
        if record.old_key:
            key_map.setdefault(record.old_key, record.key)
        for alias in record.aliases:
            key_map.setdefault(alias, record.key)
    return {
        "never_widen": bool(doc.get("never_widen", True)),
        "pin_band_records": records,
        "key_map": key_map,
        "raw": doc,
    }


def assert_never_widen(
    proposed: Sequence[PinBandRecord],
    baseline: Sequence[PinBandRecord],
) -> None:
    """Existing widths may shrink only. A wider band is a pin failure."""

    by_key = {row.key: row for row in baseline}
    for alias_row in baseline:
        for alias in alias_row.aliases:
            by_key.setdefault(alias, alias_row)
    for row in proposed:
        prior = by_key.get(row.key)
        if prior is None:
            for alias in row.aliases:
                prior = by_key.get(alias)
                if prior is not None:
                    break
        if prior is None or prior.width() is None or row.width() is None:
            continue
        if row.width() > prior.width():
            raise PinWidenError(
                f"pin {row.key} widened {prior.width()} → {row.width()}"
            )


def live_numeric(residual: Residual) -> Decimal | None:
    if residual.numeric is None:
        return None
    return residual.numeric.value


def pin_failures(
    residuals: Sequence[Residual],
    records: Sequence[PinBandRecord],
    *,
    compilation_comparisons: Iterable[Mapping[str, object]] | None = None,
    observations: Mapping[str, object] | None = None,
    catalog: Mapping[str, object] | None = None,
    resolver=None,
    comparisons: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Check residual pins and optional compilation-comparison sidecar pins.

    A live value outside its pin_band is a FAILURE, never a re-centre.
    """

    return _pin_failures_from_live(
        records,
        residuals,
        compilation_comparisons=compilation_comparisons,
        observations=observations,
        catalog=catalog,
        resolver=resolver,
        comparisons=comparisons,
    )


@dataclass(frozen=True)
class _PinLiveResidual:
    key: str
    reference: str
    quantity: Quantity | None
    engine: Engine | None
    status: ResidualStatus
    value: Decimal | None
    source_relation: str | None
    call_evidence: str | None
    identity_row: Any


@dataclass(frozen=True)
class _PinLiveComparison:
    key: str
    reference: str
    quantity: Quantity
    engine: Engine
    status: ResidualStatus
    value: Decimal | None
    band: Decimal | None
    source_relation: str = "compilation_comparison"
    call_evidence: str | None = None
    identity_row: Any = None


def _pin_live_residual(row: Residual | Mapping[str, object]) -> _PinLiveResidual | None:
    if isinstance(row, Residual):
        key = row.key
        reference = row.reference
        status = row.status
        value = live_numeric(row)
        request = row.candidate_request
        quantity_fallback = None if request is None else request.quantity
        engine_fallback = None if request is None else request.engine
        source_relation = row.source_relation.value
        call_evidence = row.execution.call_evidence
    else:
        key = str(row.get("key") or "")
        reference = str(row.get("reference") or "")
        if not key or not reference:
            return None
        status = ResidualStatus(str(row.get("status") or ""))
        numeric = row.get("numeric")
        value = None
        if isinstance(numeric, Mapping) and numeric.get("value") is not None:
            try:
                value = as_decimal(numeric["value"])
            except (ArithmeticError, TypeError, ValueError):
                pass
        request = row.get("candidate_request")
        quantity_fallback = None
        engine_fallback = None
        if isinstance(request, Mapping):
            try:
                quantity_fallback = Quantity(str(request.get("quantity") or ""))
            except ValueError:
                pass
            try:
                engine_fallback = Engine(str(request.get("engine") or ""))
            except ValueError:
                pass
        relation = row.get("source_relation")
        source_relation = None if relation is None else str(relation)
        execution = row.get("execution")
        evidence = execution.get("call_evidence") if isinstance(execution, Mapping) else None
        call_evidence = None if evidence is None else str(evidence)

    from simulator.battery.score import _engine_from_residual_key, _residual_key_parts

    parsed = _residual_key_parts(key)
    quantity: Quantity | None = None
    engine: Engine | None = None
    if parsed is not None:
        _head, quantity_token, _rail, engine_token = parsed
        try:
            quantity = Quantity(quantity_token)
        except ValueError:
            pass
        try:
            engine = Engine(engine_token)
        except ValueError:
            pass
    else:
        # Not a four-field residual key. A short key still names its engine
        # or channel in the last field, including a key with no separator.
        engine_token = _engine_from_residual_key(key) if key else ""
        if engine_token:
            try:
                engine = Engine(engine_token)
            except ValueError:
                pass
    return _PinLiveResidual(
        key=key,
        reference=reference,
        quantity=quantity or quantity_fallback,
        engine=engine or engine_fallback,
        status=status,
        value=value,
        source_relation=source_relation,
        call_evidence=call_evidence,
        identity_row=row,
    )


def _pin_live_comparison(row: Mapping[str, object]) -> _PinLiveComparison | None:
    reference = parent_observation_id(str(row.get("reference_id") or ""))
    key = str(row.get("comparison_key") or "")
    try:
        quantity = Quantity(str(row.get("quantity") or ""))
        engine = Engine(str(row.get("comparison_channel") or ""))
    except ValueError:
        return None
    status = residual_status_token(row.get("status")) or ResidualStatus.REFUSED
    if not reference or not key or engine not in {
        Engine.NASA_CEA_9,
        Engine.ELLINGHAM,
    }:
        return None
    value = _dec(row.get("value"))
    return _PinLiveComparison(
        key=key,
        reference=reference,
        quantity=quantity,
        engine=engine,
        status=status,
        value=value,
        band=_dec(row.get("band")),
        identity_row=row,
    )


def _pin_comparison_key(key: str) -> str | None:
    from simulator.battery.score import _residual_key_parts
    from simulator.battery.stable_ids import (
        AmbiguousSeriesPointId,
        parse_series_point_id,
        residual_temperature,
        temperature_identity_parts,
    )

    parts = _residual_key_parts(key)
    if parts is None:
        return None
    compilation_id, point, channel, quantity = parts
    temperature_parts = temperature_identity_parts(point)
    store_parts = parse_series_point_id(point)
    if isinstance(store_parts, AmbiguousSeriesPointId):
        return None
    temperature_K = residual_temperature(point)
    if temperature_K is None and store_parts is not None:
        temperature_K = _dec(store_parts[2])
    if temperature_K is None or temperature_parts is None:
        return None
    record_id = store_parts[1] if store_parts is not None else temperature_parts[0]
    if not record_id:
        return None
    from simulator.diagnostic_helpers.species_rail_differential import (
        _compilation_comparison_key,
    )

    return _compilation_comparison_key(
        compilation_id,
        record_id,
        float(temperature_K),
        channel,
        quantity,
    )


def _pin_channel_engine(token: str | None) -> Engine | None:
    if token is None:
        return None
    try:
        channel = PinChannel(token)
    except ValueError:
        return None
    return PIN_CHANNEL_ENGINES.get(channel)


def _pin_compilation_engine(token: str | None) -> Engine | None:
    if token is None:
        return None
    try:
        channel = PinChannel(token)
    except ValueError:
        return None
    return PIN_COMPILATION_CHANNEL_ENGINES.get(channel)


def _pin_failures_from_payloads(
    rows: Iterable[Mapping[str, object]],
    records: Sequence[PinBandRecord],
    *,
    compilation_comparisons: Iterable[Mapping[str, object]] | None = None,
    observations: Mapping[str, object] | None = None,
    catalog: Mapping[str, object] | None = None,
    resolver=None,
    comparisons: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Check streamed residual payloads without requiring a score rerun."""

    return _pin_failures_from_live(
        records,
        rows,
        compilation_comparisons=compilation_comparisons,
        observations=observations,
        catalog=catalog,
        resolver=resolver,
        comparisons=comparisons,
    )


def _pin_failures_from_live(
    records: Sequence[PinBandRecord],
    rows: Iterable[Residual | Mapping[str, object]],
    *,
    compilation_comparisons: Iterable[Mapping[str, object]] | None = None,
    observations: Mapping[str, object] | None = None,
    catalog: Mapping[str, object] | None = None,
    resolver=None,
    comparisons: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Join pins by reference, quantity, and their typed comparison channel."""

    from simulator.battery.reality_panel import (
        _build_identity_resolver,
        _observation_source_index,
        partition_panel_rows,
    )
    from simulator.battery.score import _residual_key_parts

    comparison_rows = (
        None
        if compilation_comparisons is None
        else tuple(compilation_comparisons)
    )
    identity_resolver = resolver or _build_identity_resolver(
        observations,
        comparison_rows=comparison_rows,
        identity_index=_observation_source_index(observations or {}),
    )
    residual_rows = tuple(rows)
    if comparison_rows is None:
        held_out_comparisons = ()
    else:
        _public_comparisons, held_out_comparisons = partition_panel_rows(
            comparison_rows, resolver=identity_resolver, catalog=catalog
        )
    _public_residuals, held_out_residuals = partition_panel_rows(
        residual_rows, resolver=identity_resolver, catalog=catalog
    )

    def pin_keys(record: PinBandRecord) -> frozenset[str]:
        keys = {key for key in (record.key, *record.aliases, record.old_key) if key}
        keys.update(
            canonical
            for key in tuple(keys)
            if (canonical := _pin_comparison_key(key)) is not None
        )
        return frozenset(keys)

    def pin_details(
        record: PinBandRecord,
    ) -> tuple[frozenset[str], Quantity | None, str | None, Engine | None]:
        parsed = _residual_key_parts(record.key)
        if parsed is not None:
            _reference, quantity_token, _rail, channel = parsed
            try:
                quantity = Quantity(quantity_token)
            except ValueError:
                quantity = None
        else:
            quantity = None
            channel = record.key.rsplit("::", 1)[-1] if "::" in record.key else None
        return (
            frozenset(_pin_exact_reference_identities(record)),
            quantity,
            channel,
            _pin_channel_engine(channel),
        )

    pin_resolutions: dict[str, Any] = {}

    def pin_withheld_reason(record: PinBandRecord) -> str | None:
        references, quantity, channel, engine = pin_details(record)
        pin_resolution = identity_resolver.resolve(record)
        pin_resolutions[record.key] = pin_resolution
        source_class = pin_resolution.source_class
        if source_class == "held-out":
            return "held_out_panel_pin"
        keys = pin_keys(record)
        comparison_engine = _pin_compilation_engine(channel)
        for comparison in held_out_comparisons:
            live = _pin_live_comparison(comparison)
            if live is None:
                continue
            live_keys = {live.key}
            canonical = _pin_comparison_key(live.key)
            if canonical:
                live_keys.add(canonical)
            if live_keys.intersection(keys) or (
                comparison_engine is not None
                and quantity is live.quantity
                and comparison_engine is live.engine
                and live.reference in references
            ):
                comparison_class = identity_resolver.source_class(comparison)
                if comparison_class == "held-out":
                    return "held_out_panel_pin"
        for row in held_out_residuals:
            live = _pin_live_residual(row)
            if live is None:
                continue
            if live.key in keys or (
                live.reference in references
                and (quantity is None or live.quantity is quantity)
                and (engine is None or live.engine is engine)
            ):
                residual_class = identity_resolver.source_class(row)
                if residual_class == "held-out":
                    return "held_out_panel_pin"
        return None

    withheld_pin_counts: dict[str, int] = {}
    visible_records: list[PinBandRecord] = []
    for record in records:
        if record.tombstone:
            continue
        reason = pin_withheld_reason(record)
        if reason is not None:
            withheld_pin_counts[reason] = withheld_pin_counts.get(reason, 0) + 1
        else:
            visible_records.append(record)
    records = tuple(visible_records)
    pins: list[
        tuple[
            PinBandRecord,
            frozenset[str],
            Quantity | None,
            str | None,
            Engine | None,
            str | None,
        ]
    ] = []
    wanted_references: set[str] = set()
    wanted_keys: set[str] = set()
    wanted_comparison_identities: set[tuple[str, Quantity, Engine]] = set()
    for record in records:
        if record.tombstone:
            continue
        parsed = _residual_key_parts(record.key)
        if parsed is not None:
            reference, quantity_token, _rail, channel = parsed
            try:
                quantity = Quantity(quantity_token)
            except ValueError:
                quantity = None
        else:
            reference = ""
            quantity = None
            # A short pin key is not a residual key. Its channel is the last
            # field only when the key actually has a separator.
            channel = record.key.rsplit("::", 1)[-1] if "::" in record.key else None
        references = frozenset(_pin_exact_reference_identities(record))
        engine = _pin_channel_engine(channel)
        pins.append((record, references, quantity, channel, engine, reference or None))
        wanted_references.update(references)
        wanted_keys.update(item for item in (record.key, *record.aliases, record.old_key) if item)
        comparison_engine = _pin_compilation_engine(channel)
        if quantity is not None and comparison_engine is not None:
            wanted_comparison_identities.update(
                (item, quantity, comparison_engine) for item in references
            )

    by_reference: dict[str, int] = {}
    by_identity: dict[tuple[str, Quantity, Engine], list[_PinLiveResidual]] = {}
    by_key: dict[str, list[_PinLiveResidual]] = {}
    by_comparison_identity: dict[
        tuple[str, Quantity, Engine], list[_PinLiveComparison]
    ] = {}
    by_comparison_key: dict[str, list[_PinLiveComparison]] = {}
    by_comparison_reference: dict[str, int] = {}
    for row in residual_rows:
        live = _pin_live_residual(row)
        if live is None:
            continue
        if live.key in wanted_keys:
            by_key.setdefault(live.key, []).append(live)
        if live.reference not in wanted_references:
            continue
        by_reference[live.reference] = by_reference.get(live.reference, 0) + 1
        if live.quantity is None or live.engine is None:
            continue
        by_identity.setdefault((live.reference, live.quantity, live.engine), []).append(live)

    if comparison_rows is not None:
        for row in comparison_rows or ():
            live = _pin_live_comparison(row)
            if live is None:
                continue
            if live.reference in wanted_references:
                by_comparison_reference[live.reference] = (
                    by_comparison_reference.get(live.reference, 0) + 1
                )
            identity = (live.reference, live.quantity, live.engine)
            if identity in wanted_comparison_identities:
                by_comparison_identity.setdefault(identity, []).append(live)
            if live.key in wanted_keys:
                by_comparison_key.setdefault(live.key, []).append(live)

    failures: list[tuple[dict[str, Any], Any | None]] = []
    matched_comparisons: list[
        tuple[dict[str, str], PinBandRecord, str, Any]
    ] = []

    def add_failure(
        failure: dict[str, Any], *, matched_row: Any | None = None
    ) -> None:
        failures.append((failure, matched_row))
    for record, references, quantity, channel, engine, reference in pins:
        base = {
            "key": record.key,
            "reference": reference,
            "aliases": list(record.aliases),
            "old_key": record.old_key,
            "centre": None if record.centre is None else str(record.centre),
            "pin_band": None
            if record.pin_band_value is None
            else str(record.pin_band_value),
            "channel": channel,
            "quantity": None if quantity is None else quantity.value,
        }
        if channel is not None and engine is None:
            add_failure(
                {
                    **base,
                    "reason": "unmapped_pin_channel",
                    "channel_status": "unmapped pin channel",
                    "live": None,
                }
            )
            continue
        comparison_engine = _pin_compilation_engine(channel)
        is_compilation_comparison = (
            compilation_comparisons is not None and comparison_engine is not None
        )
        if is_compilation_comparison:
            comparison_matches: list[_PinLiveComparison] = []
            comparison_keys = list(
                dict.fromkeys((record.key, *record.aliases, record.old_key))
            )
            for key in tuple(comparison_keys):
                canonical = _pin_comparison_key(key) if key else None
                if canonical and canonical not in comparison_keys:
                    comparison_keys.append(canonical)
            for key in comparison_keys:
                if key:
                    comparison_matches.extend(
                        live
                        for live in by_comparison_key.get(key, ())
                        if live.quantity is quantity
                        and live.engine is comparison_engine
                    )
            if not comparison_matches and quantity is not None:
                for item in sorted(references, key=str):
                    comparison_matches.extend(
                        by_comparison_identity.get(
                            (item, quantity, comparison_engine), ()
                        )
                    )
            if not comparison_matches:
                add_failure(
                    {
                        **base,
                        "reason": "no_compilation_comparison_for_reference",
                        "channel_status": "mapped",
                        "reference_present": any(
                            by_comparison_reference.get(item, 0)
                            for item in references
                        ),
                        "live": None,
                    }
                )
                continue
            if len(comparison_matches) != 1:
                add_failure(
                    {
                        **base,
                        "reason": "ambiguous_compilation_comparison",
                        "channel_status": "mapped",
                        "live": None,
                        "candidate_keys": [live.key for live in comparison_matches],
                    }
                )
                continue
            live: _PinLiveResidual | _PinLiveComparison = comparison_matches[0]
        else:
            matches: list[_PinLiveResidual] = []
            for key in dict.fromkeys((record.key, *record.aliases, record.old_key)):
                if key:
                    matches.extend(by_key.get(key, ()))
            reference_present = bool(matches) or any(
                by_reference.get(item, 0) for item in references
            )
            if not reference_present:
                add_failure(
                    {
                        **base,
                        "reason": "no_live_residual_for_reference",
                        "channel_status": (
                            "unmapped pin channel" if engine is None else "mapped"
                        ),
                        "reference_present": False,
                        "live": None,
                    }
                )
                continue
            if engine is None:
                add_failure(
                    {
                        **base,
                        "reason": "unmapped_pin_channel",
                        "channel_status": "unmapped pin channel",
                        "live": None,
                    }
                )
                continue
            if not matches and quantity is None:
                add_failure(
                    {
                        **base,
                        "reason": "no_live_residual_for_reference",
                        "channel_status": "mapped",
                        "match_detail": "unrecognized_pin_quantity",
                        "live": None,
                    }
                )
                continue
            if not matches:
                for item in sorted(references, key=str):
                    matches.extend(by_identity.get((item, quantity, engine), ()))
            if not matches:
                add_failure(
                    {
                        **base,
                        "reason": "no_live_residual_for_reference",
                        "channel_status": "mapped",
                        "reference_present": True,
                        "live": None,
                    }
                )
                continue
            if len(matches) != 1:
                add_failure(
                    {
                        **base,
                        "reason": "ambiguous_live_residual",
                        "channel_status": "mapped",
                        "live": None,
                        "candidate_keys": [live.key for live in matches],
                    }
                )
                continue
            live = matches[0]
        source_engine = live.engine or engine
        source = "unknown" if source_engine is None else source_engine.value
        if live.status.value != record.expected_outcome:
            if record.expected_outcome == ResidualStatus.REFUSED.value:
                if live.status is ResidualStatus.REFUSED:
                    continue
                add_failure(
                    {
                        **base,
                        "reason": "expected_refusal_resurrected",
                        "live": live.status.value,
                        "source": source,
                    },
                    matched_row=live.identity_row,
                )
                continue
        if record.centre is None or record.pin_band_value is None:
            continue
        if live.value is None:
            add_failure(
                {
                    **base,
                    "reason": "coverage_failure",
                    "coverage_reason": "live_numeric_missing",
                    "live": live.status.value,
                    "source": source,
                },
                matched_row=live.identity_row,
            )
            continue
        comparison = {
            "key": record.key,
            "centre": str(record.centre),
            "pin_band": str(record.pin_band_value),
            "live": str(live.value),
            "source": source,
            "source_relation": (
                live.source_relation
                if is_compilation_comparison
                else live.source_relation or "unknown"
            ),
            "call_evidence": live.call_evidence or "",
        }
        delta = abs(live.value - record.centre)
        if is_compilation_comparison:
            comparison.update(
                {
                    "delta": str(delta),
                    "within_pin_band": str(
                        delta <= record.pin_band_value
                    ).lower(),
                    "comparison_band": (
                        ""
                        if live.band is None
                        else str(live.band)
                    ),
                }
            )
        matched_comparisons.append(
            (comparison, record, reference, live.identity_row)
        )
        if delta > record.pin_band_value:
            add_failure(
                {
                    **base,
                    "reason": "outside_pin_band",
                    **{key: value for key, value in comparison.items() if key != "key"},
                },
                matched_row=live.identity_row,
            )
    visible_failures: list[dict[str, Any]] = []
    counts_by_reason: dict[str, int] = dict(withheld_pin_counts)

    for failure, matched_row in failures:
        failure_resolution = identity_resolver.resolve(failure)
        matched_resolution = (
            None if matched_row is None else identity_resolver.resolve(matched_row)
        )
        if failure_resolution.source_class == "held-out" or (
            matched_resolution is not None
            and matched_resolution.source_class == "held-out"
        ):
            continue
        pin_resolution = pin_resolutions.get(str(failure.get("key") or ""))
        if (
            matched_row is None
            and pin_resolution is not None
            and pin_resolution.source_class == "unresolvable"
        ):
            reason = str(failure.get("reason") or "unresolved_pin_failure")
            counts_by_reason[reason] = counts_by_reason.get(reason, 0) + 1
            continue
        attribution = matched_resolution or failure_resolution
        if attribution.source_class == "unresolvable":
            references: list[str] = []
            if matched_row is not None:
                reference = (
                    matched_row.get("reference_id") or matched_row.get("reference")
                    if isinstance(matched_row, Mapping)
                    else getattr(matched_row, "reference", None)
                )
                if isinstance(reference, str) and reference:
                    references.append(reference)
            failure_reference = failure.get("reference")
            if isinstance(failure_reference, str) and failure_reference:
                references.append(failure_reference)
            reference_resolutions = tuple(
                identity_resolver.resolve({"reference": reference})
                for reference in dict.fromkeys(references)
            )
            if any(
                resolution.source_class == "held-out"
                for resolution in reference_resolutions
            ):
                continue
            attribution = next(
                (
                    resolution
                    for resolution in reference_resolutions
                    if resolution.source_class == "public"
                ),
                attribution,
            )
        if attribution.source_class != "public":
            reason = str(failure.get("reason") or "unresolved_pin_failure")
            counts_by_reason[reason] = counts_by_reason.get(reason, 0) + 1
            continue
        visible_failures.append(failure)

    if comparisons is not None:
        for comparison, record, reference, matched_row in matched_comparisons:
            pin_resolution = identity_resolver.resolve(
                {
                    "key": record.key,
                    "aliases": record.aliases,
                    "old_key": record.old_key,
                    "reference": reference,
                }
            )
            comparison_resolution = identity_resolver.resolve(matched_row)
            source_classes = (
                pin_resolution.source_class,
                comparison_resolution.source_class,
            )
            if "held-out" in source_classes:
                continue
            if comparison_resolution.source_class == "unresolvable":
                comparison_resolution = identity_resolver.resolve(
                    {"reference": reference}
                )
                if comparison_resolution.source_class == "held-out":
                    continue
            if comparison_resolution.source_class != "public":
                reason = (
                    "unbanded_comparison"
                    if comparison.get("within_pin_band") not in {"true", "false"}
                    else "unresolved_pin_comparison"
                )
                counts_by_reason[reason] = counts_by_reason.get(reason, 0) + 1
                continue
            comparisons.append(comparison)

    visible_failures.extend(
        {
            "reason": reason,
            _UNATTRIBUTED_PIN_COUNT_FIELD: count,
        }
        for reason, count in sorted(counts_by_reason.items())
    )
    return visible_failures


def tombstone_for_changed_identity(old: PinBandRecord, *, new_key: str) -> PinBandRecord:
    """Preserve the old pin as a tombstone. Do not re-centre or mint a replacement."""

    aliases = tuple(dict.fromkeys([*old.aliases, old.key]))
    return PinBandRecord(
        key=old.key,
        expected_outcome=old.expected_outcome,
        evidence=old.evidence,
        aliases=aliases,
        centre=old.centre,
        metric_operation=old.metric_operation,
        metric_unit=old.metric_unit,
        pin_band_value=old.pin_band_value,
        pin_band_unit=old.pin_band_unit,
        expected_admission=old.expected_admission,
        tombstone=True,
        old_key=old.old_key or old.key,
    )


def migrate_pin_records(root: Path | None = None) -> dict[str, Any]:
    """Lift existing pin sets into pin_band_records + exhaustive key_map."""

    root = root or REPO_ROOT
    records: list[PinBandRecord] = []
    key_map: dict[str, str] = {}

    gibbs = load_yaml(root / "data" / "literature" / "gibbs_battery_residual_ledger.yaml")
    if isinstance(gibbs, Mapping):
        for point in gibbs.get("points") or []:
            if not isinstance(point, Mapping):
                continue
            old_key = str(point.get("key") or "")
            if not old_key:
                continue
            engine = str(point.get("engine_channel") or "nasa_cea_9")
            new_key = f"{old_key}::delta_fG::thermochemistry::{engine}"
            key_map[old_key] = new_key
            residual = _dec(point.get("residual_kJ_mol"))
            records.append(
                PinBandRecord(
                    key=new_key,
                    expected_outcome=(
                        residual_status_token(point.get("status"))
                        or ResidualStatus.REFUSED
                    ).value,
                    evidence="data/literature/gibbs_battery_residual_ledger.yaml",
                    aliases=(old_key,),
                    centre=residual,
                    metric_operation=MetricOperation.ABSOLUTE.value,
                    metric_unit="kJ_per_declared_mol_basis",
                    pin_band_value=_dec(point.get("band_kJ_mol")) or Decimal("0.05"),
                    pin_band_unit="kJ_per_declared_mol_basis",
                    expected_admission=None,
                    old_key=old_key,
                )
            )

    differential = load_yaml(
        root / "data" / "literature" / "species_rail_differential_ledger.yaml"
    )
    if isinstance(differential, Mapping):
        for point in differential.get("points") or []:
            if not isinstance(point, Mapping):
                continue
            old_key = str(point.get("key") or "")
            if not old_key:
                continue
            engine = str(point.get("engine_channel") or "nasa_cea_9")
            new_key = f"{old_key}::delta_fG::thermochemistry::{engine}"
            key_map[old_key] = new_key
            residual = _dec(point.get("residual_kJ_mol"))
            records.append(
                PinBandRecord(
                    key=new_key,
                    expected_outcome=(
                        residual_status_token(point.get("status"))
                        or ResidualStatus.REFUSED
                    ).value,
                    evidence="data/literature/species_rail_differential_ledger.yaml",
                    aliases=(old_key,),
                    centre=residual,
                    metric_operation=MetricOperation.ABSOLUTE.value,
                    metric_unit="kJ_per_declared_mol_basis",
                    pin_band_value=_dec(point.get("band_kJ_mol")) or Decimal("0.05"),
                    pin_band_unit="kJ_per_declared_mol_basis",
                    old_key=old_key,
                )
            )

    vapour = load_yaml(root / "data" / "vapour_rail_validation_pins.yaml")
    margin = Decimal("0.01")
    if isinstance(vapour, Mapping):
        policy = vapour.get("policy") or {}
        if isinstance(policy, Mapping) and policy.get("margin_dex") is not None:
            margin = as_decimal(policy["margin_dex"])
        species_block = vapour.get("species") or {}
        if isinstance(species_block, Mapping):
            for species, body in species_block.items():
                if not isinstance(body, Mapping):
                    continue
                validations = body.get("validations") or {}
                if not isinstance(validations, Mapping):
                    continue
                for engine, payload in validations.items():
                    if not isinstance(payload, Mapping):
                        continue
                    pinned = _dec(payload.get("pinned_residual_dex"))
                    if pinned is None:
                        continue
                    old_key = f"vapour_rail_validation_pins::{species}::{engine}"
                    new_key = f"{old_key}::p_sat::vapour::{engine}"
                    key_map[old_key] = new_key
                    records.append(
                        PinBandRecord(
                            key=new_key,
                            expected_outcome=ResidualStatus.MATCH.value,
                            evidence="data/vapour_rail_validation_pins.yaml",
                            aliases=(old_key,),
                            centre=Decimal("0"),
                            metric_operation=MetricOperation.DEX.value,
                            metric_unit="dimensionless",
                            pin_band_value=pinned,
                            pin_band_unit="dimensionless",
                            old_key=old_key,
                        )
                    )

    records.sort(key=lambda row: row.key)
    return {
        "schema_version": "battery_pins.v2.1",
        "never_widen": True,
        "generators": [
            "simulator/battery/pins.py",
            "scripts/battery_score.py",
        ],
        "legacy_pin_sources": [
            "data/literature/gibbs_battery_residual_ledger.yaml",
            "data/literature/species_rail_differential_ledger.yaml",
            "data/vapour_rail_validation_pins.yaml",
        ],
        "key_map": dict(sorted(key_map.items())),
        "pin_band_records": [pin_to_plain(row) for row in records],
    }


def write_pins(payload: Mapping[str, Any], path: Path | None = None) -> Path:
    from simulator.battery.migrate import dump_yaml

    target = path or PINS_PATH
    dump_yaml(dict(payload), target)
    return target
