"""Structured in-process physics trace for optimizer scoring."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from types import MappingProxyType
from typing import Any, Mapping

from simulator.account_ids import ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT, CROWN_ACCOUNT
from simulator.accounting.queries import AccountingQueries, stage_purity
from simulator.accounting.yield_disposition import (
    build_yield_disposition,
    ledger_snapshots_from_sim,
)
from simulator.diagnostics import wall_deposit_sticking_authority_status
from simulator.state import (
    PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNT_PREFIX,
    HourSnapshot,
)


def _freeze_mapping(values: Mapping[Any, Any]) -> Mapping[Any, Any]:
    return MappingProxyType(dict(values))


def _freeze_nested_mapping(
    values: Mapping[Any, Mapping[Any, Any]],
) -> Mapping[Any, Mapping[Any, Any]]:
    return MappingProxyType({
        key: _freeze_mapping(inner)
        for key, inner in values.items()
    })


def _freeze_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({
            key: _freeze_value(item)
            for key, item in value.items()
        })
    if isinstance(value, tuple):
        return tuple(_freeze_value(item) for item in value)
    if isinstance(value, list):
        return tuple(_freeze_value(item) for item in value)
    return value


def _thaw_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return tuple(_thaw_value(item) for item in value)
    if isinstance(value, list):
        return [_thaw_value(item) for item in value]
    return value


@dataclass(frozen=True)
class PhysicsTrace:
    """Read-only scoring surface.

    Snapshot delta maps are per tick. Cumulative maps are running sums of those
    deltas or final ledger projections; gates consume deltas when timing matters.
    """

    snapshots: tuple[HourSnapshot, ...] = ()
    product_ledger_kg: Mapping[str, float] = field(default_factory=dict)
    terminal_rump_by_species_kg: Mapping[str, float] = field(default_factory=dict)
    terminal_rump_by_class_kg: Mapping[str, float] = field(default_factory=dict)
    oxygen_terminal_partition_kg: Mapping[str, float] = field(default_factory=dict)
    condensation_totals_kg: Mapping[str, float] = field(default_factory=dict)
    wall_deposit_by_segment_species_kg: Mapping[
        tuple[str, str], float] = field(default_factory=dict)
    wall_deposit_sticking_authority: Mapping[str, Any] = field(
        default_factory=dict)
    wall_zone_by_segment: Mapping[str, str] = field(default_factory=dict)
    stage_purity_pct: Mapping[str, Mapping[str, float]] = field(
        default_factory=dict)
    condensed_by_stage_species_delta: tuple[
        Mapping[tuple[int, str], float], ...] = ()
    wall_deposit_by_segment_species_delta: tuple[
        Mapping[tuple[str, str], float], ...] = ()
    impurity_delta: tuple[Mapping[tuple[int, str], float], ...] = ()
    extraction_completeness_by_target: Mapping[str, Mapping[str, Any]] = field(
        default_factory=dict
    )
    # Species kilograms on process.alkali_cartridge_solid_residue.
    # Not part of product_ledger_kg: that map is separated products, and
    # merging residue metal into it made readers treat it as an ingot.
    # Extraction completeness adds this map when it counts captured mass.
    alkali_cartridge_solid_residue_kg: Mapping[str, float] = field(
        default_factory=dict
    )
    yield_disposition_fraction_table_rows: tuple[Mapping[str, Any], ...] = ()
    yield_disposition_fraction_table_error: str = ""

    @classmethod
    def from_simulator(cls, sim: Any) -> "PhysicsTrace":
        queries = AccountingQueries(sim)
        snapshots = tuple(getattr(sim.record, "snapshots", ()))
        condensation_totals = dict(
            queries.condensation_totals_with_terminal_oxygen()
        )
        snapshot_condensation = condensed_by_species_from_snapshots(snapshots)
        snapshot_condensation.pop("O2", None)
        # Stage deltas replace train balances only. The removable
        # crown has no stage and its stock can fall during C4.
        crown = sim.atom_ledger.project_account_kg(CROWN_ACCOUNT)
        for species, amount in snapshot_condensation.items():
            condensation_totals[species] = amount + crown.get(species, 0.0)
        purity = stage_purity(sim.train)
        crown_total = sum(crown.values())
        if crown_total > 0:
            purity["mg_crown"] = {
                species: 100 * amount / crown_total for species, amount in crown.items()
            }
        wall_deposit_by_segment = wall_deposit_by_segment_species_kg(
            sim.atom_ledger)
        condensation_model = getattr(sim, "condensation_model", None)
        sticking_notice = getattr(
            condensation_model,
            "last_sticking_alpha_provenance_notice",
            {},
        ) or {}
        extraction_diag = (
            getattr(sim, "_last_extraction_completeness_diagnostic", {}) or {}
        )
        extraction_by_target = extraction_diag.get("detail_by_target_species", {})
        if not isinstance(extraction_by_target, Mapping):
            extraction_by_target = {}
        # The diagnostic stores the per-target fraction in the SIBLING
        # completeness_by_target_species dict; the provenance-aware optimizer
        # gate reads completeness_fraction from each per-target entry, so the
        # two must be merged here or every real-trace eval fail-closes
        # (grok S2C-FOLDCHECK: legacy feasible=True 0.99 vs provenance-path
        # feasible=False on the same healthy run).
        completeness_by_target = extraction_diag.get(
            "completeness_by_target_species", {}
        )
        if not isinstance(completeness_by_target, Mapping):
            completeness_by_target = {}
        extraction_by_target = {
            str(target): {
                **dict(entry),
                "completeness_fraction": completeness_by_target.get(target),
            }
            for target, entry in extraction_by_target.items()
            if isinstance(entry, Mapping)
        }
        residue_kg = queries.species_kg_by_accounts(
            (ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT,)
        )
        try:
            yield_disposition = build_yield_disposition(
                sim,
                ledger_snapshots_from_sim(sim),
            )
            fraction_table = yield_disposition.get("fraction_table", {})
            rows = fraction_table.get("rows", ())
            if not isinstance(rows, (tuple, list)):
                raise TypeError("yield-disposition fraction-table rows are malformed")
            fraction_rows = tuple(
                _freeze_value(row) for row in rows if isinstance(row, Mapping)
            )
            if len(fraction_rows) != len(rows):
                raise TypeError("yield-disposition fraction-table row is malformed")
            fraction_table_error = ""
        except Exception as exc:  # noqa: BLE001 -- scoring fails closed below
            fraction_rows = ()
            fraction_table_error = str(exc)
        return cls(
            snapshots=snapshots,
            product_ledger_kg=_freeze_mapping(queries.product_ledger()),
            terminal_rump_by_species_kg=_freeze_mapping(
                queries.terminal_rump_by_species()),
            terminal_rump_by_class_kg=_freeze_mapping(
                queries.terminal_rump_by_class()),
            oxygen_terminal_partition_kg=_freeze_mapping(
                queries.oxygen_terminal_partition_kg()),
            condensation_totals_kg=_freeze_mapping(condensation_totals),
            wall_deposit_by_segment_species_kg=(
                _freeze_mapping(wall_deposit_by_segment)),
            wall_deposit_sticking_authority=wall_deposit_sticking_authority_status(
                wall_deposit_by_segment,
                sticking_notice,
            ),
            wall_zone_by_segment=_freeze_mapping(wall_zone_by_segment(sim)),
            stage_purity_pct=_freeze_nested_mapping(purity),
            condensed_by_stage_species_delta=tuple(
                _freeze_mapping(snapshot.condensed_by_stage_species_delta)
                for snapshot in snapshots
            ),
            wall_deposit_by_segment_species_delta=tuple(
                _freeze_mapping(
                    snapshot.wall_deposit_by_segment_species_delta)
                for snapshot in snapshots
            ),
            impurity_delta=tuple(
                _freeze_mapping(snapshot.impurity_delta)
                for snapshot in snapshots
            ),
            extraction_completeness_by_target=_freeze_nested_mapping(
                extraction_by_target
            ),
            alkali_cartridge_solid_residue_kg=_freeze_mapping(residue_kg),
            yield_disposition_fraction_table_rows=fraction_rows,
            yield_disposition_fraction_table_error=fraction_table_error,
        )

    def __reduce__(self) -> tuple[Any, tuple[Any, ...]]:
        return (
            type(self),
            (
                self.snapshots,
                _thaw_value(self.product_ledger_kg),
                _thaw_value(self.terminal_rump_by_species_kg),
                _thaw_value(self.terminal_rump_by_class_kg),
                _thaw_value(self.oxygen_terminal_partition_kg),
                _thaw_value(self.condensation_totals_kg),
                _thaw_value(self.wall_deposit_by_segment_species_kg),
                _thaw_value(self.wall_deposit_sticking_authority),
                _thaw_value(self.wall_zone_by_segment),
                _thaw_value(self.stage_purity_pct),
                _thaw_value(self.condensed_by_stage_species_delta),
                _thaw_value(self.wall_deposit_by_segment_species_delta),
                _thaw_value(self.impurity_delta),
                _thaw_value(self.extraction_completeness_by_target),
                _thaw_value(self.alkali_cartridge_solid_residue_kg),
                _thaw_value(self.yield_disposition_fraction_table_rows),
                self.yield_disposition_fraction_table_error,
            ),
        )


def wall_deposit_by_segment_species_kg(ledger: Any) -> dict[tuple[str, str], float]:
    result: dict[tuple[str, str], float] = {}
    for account in ledger.kg_by_account():
        if not str(account).startswith(PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNT_PREFIX):
            continue
        species_kg = ledger.project_account_kg(str(account))
        segment = str(account)[len(PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNT_PREFIX):]
        for species, kg in species_kg.items():
            amount = float(kg)
            result[(segment, species)] = amount
    return result


def condensed_by_species_from_snapshots(
    snapshots: tuple[HourSnapshot, ...],
) -> dict[str, float]:
    result: dict[str, float] = {}
    for snapshot in snapshots:
        for (_stage, species), kg in (
            snapshot.condensed_by_stage_species_delta.items()
        ):
            amount = float(kg)
            if amount:
                key = str(species)
                result[key] = result.get(key, 0.0) + amount
    return result


WALL_DEPOSIT_REPORT_EPSILON_KG = 1.0e-12
WALL_DEPOSIT_ZONE_NAMES = ("Hottest", "Hot", "Rest")


def wall_zone_by_segment(sim: Any) -> dict[str, str]:
    return bucket_wall_segments_by_temperature(wall_temperature_by_segment_C(sim))


def wall_temperature_by_segment_C(sim: Any) -> dict[str, float]:
    """Maximum observed wall temperature, with the static segment fallback."""

    model = getattr(sim, "condensation_model", None)
    temperatures: dict[str, float] = {}
    for entry in tuple(getattr(model, "operating_history", ()) or ()):
        if not isinstance(entry, Mapping):
            continue
        segment_temperatures = entry.get("pipe_segment_temperatures_C", {}) or {}
        if not isinstance(segment_temperatures, Mapping):
            continue
        for segment, value in segment_temperatures.items():
            try:
                temperature = float(value)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(temperature):
                continue
            name = str(segment)
            temperatures[name] = max(temperature, temperatures.get(name, -math.inf))
    segments = tuple(getattr(model, "pipe_segments", ()) or ())
    for segment in segments:
        name = str(getattr(segment, "name", "") or "")
        if not name:
            continue
        if name in temperatures:
            continue
        try:
            temperature = float(getattr(segment, "wall_temperature_C"))
        except (TypeError, ValueError):
            continue
        if math.isfinite(temperature):
            temperatures[name] = temperature
    # An isolated bypass is still a declared possible wall for an unlocated
    # supply bound. Its own configured temperature is evidence, not a duct alias.
    if model is not None and getattr(model, "lab_geometry", None) is None:
        from simulator.condensation_routing import STAGE3_BYPASS_SEGMENT_NAME

        bypass = getattr(model, "stage3_bypass", {})
        if STAGE3_BYPASS_SEGMENT_NAME not in temperatures and bypass:
            temperatures[STAGE3_BYPASS_SEGMENT_NAME] = float(bypass["wall_temperature_C"])
    return temperatures


def nested_wall_deposit_by_segment_species(
    values: Mapping[tuple[str, str], float],
) -> dict[str, dict[str, float]]:
    """Project the trace's tuple-keyed wall mass into segment/species maps."""

    nested: dict[str, dict[str, float]] = {}
    for key, raw_kg in values.items():
        if not isinstance(key, tuple) or len(key) != 2:
            raise ValueError(f"wall deposit key must be (segment, species): {key!r}")
        try:
            mass_kg = float(raw_kg)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"non-numeric wall deposit kg: {raw_kg!r}") from exc
        if not math.isfinite(mass_kg):
            raise ValueError(f"non-finite wall deposit kg: {raw_kg!r}")
        if mass_kg == 0.0:
            continue
        segment, species = (str(value) for value in key)
        nested.setdefault(segment, {})[species] = mass_kg
    return {
        segment: dict(sorted(species_kg.items()))
        for segment, species_kg in sorted(nested.items())
    }


def bucket_wall_segments_by_temperature(
    temperatures_C: Mapping[str, float],
) -> dict[str, str]:
    finite: dict[str, float] = {}
    for segment, value in temperatures_C.items():
        try:
            temperature = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(temperature):
            finite[str(segment)] = temperature
    if not finite:
        return {}
    hottest = max(finite.values())
    coolest = min(finite.values())
    zones: dict[str, str] = {}
    for segment, temperature in finite.items():
        if temperature == hottest:
            zones[segment] = "Hottest"
        elif temperature == coolest:
            zones[segment] = "Rest"
        else:
            zones[segment] = "Hot"
    return zones


def _priced_wall_deposit_kg(amount: float) -> float | None:
    """Positive wall kilograms that scoring must keep.

    Ledger resolution is applied once, when a refused vapour supply is
    classified. A positive kilogram already on the deposit map is that
    classification, or a measured deposit. Replacing it with zero because
    it is at or below 1e-12 kg reports a booked supply as no mass and an
    infinite lifetime. Zero and negative amounts are not positive deposits.
    """

    if amount <= 0.0:
        return None
    return float(amount)


def wall_deposit_kg_by_zone_species(
    wall_deposit_by_segment_species: Mapping[tuple[str, str], float],
    zone_by_segment: Mapping[str, str],
) -> dict[str, dict[str, float]]:
    zone_totals: dict[str, dict[str, float]] = {
        zone: {} for zone in WALL_DEPOSIT_ZONE_NAMES
    }
    for key, kg in wall_deposit_by_segment_species.items():
        if not isinstance(key, tuple) or len(key) != 2:
            raise ValueError("wall deposit key must be (segment, species)")
        segment, species = str(key[0]), str(key[1])
        if segment not in zone_by_segment:
            raise ValueError(f"missing wall zone for segment {segment}")
        zone = str(zone_by_segment[segment])
        if zone not in zone_totals:
            raise ValueError(f"unknown wall zone {zone!r} for segment {segment}")
        priced = _priced_wall_deposit_kg(float(kg))
        if priced is None:
            continue
        species_totals = zone_totals[zone]
        species_totals[species] = species_totals.get(species, 0.0) + priced
    return {
        zone: dict(sorted(species_totals.items()))
        for zone, species_totals in zone_totals.items()
    }
