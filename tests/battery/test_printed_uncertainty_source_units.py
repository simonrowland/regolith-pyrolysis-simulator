from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from simulator.battery.enums import MetricOperation, Quantity, UncertaintyKind
from simulator.battery.score import (
    QUANTITY_UNITS,
    _convert_uncertainty_width,
    _metric_uncertainty_width,
    _printed_uncertainty_band,
)
from simulator.battery.records import Uncertainty


def _stored_row(source_id: str, id_part: str):
    from simulator.battery.migrate import REPO_ROOT, load_migrated_store

    _works, _experiments, observations = load_migrated_store(
        REPO_ROOT,
        sources=(source_id,),
    )
    return next(
        observation
        for observation in observations.values()
        if id_part in observation.observation_id
    )


def _band(observation):
    assert observation.value.point is not None
    return _printed_uncertainty_band(
        Quantity.P_PARTIAL,
        observation.uncertainty,
        observation.value.point,
        source_observation=observation,
    )


def _legacy_unit_fallback(quantity, uncertainty, observation, mapped_unit, source_value, raw_text):
    if mapped_unit:
        return mapped_unit
    if observation is not None and observation.derivation is not None:
        return observation.derivation.output_unit
    return QUANTITY_UNITS[quantity]


def test_mathieu_nested_basis_and_shornikov_point_derivation_keep_printed_atm() -> None:
    mathieu = _stored_row(
        "mathieu-2009-sodium-solubility-thesis",
        "mathieu_2009_t1_acms13_cms8_na2o_analysed",
    )
    shornikov = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )

    for observation in (mathieu, shornikov):
        explicit = replace(
            observation,
            uncertainty=replace(observation.uncertainty, basis="atm"),
        )
        actual_band = _band(observation)
        assert actual_band.refusal is None
        assert actual_band.band == _band(explicit).band


def test_band_dex_is_invariant_for_supported_pressure_and_energy_units() -> None:
    pressure_units = (
        "Pa", "pascal", "pascals", "kPa", "GPa", "MPa", "kbar",
        "kilobar", "bar", "atm", "atmosphere", "atmospheres", "torr",
        "mmHg", "mbar", "millibar",
    )
    delta_g_units = (
        "kcal/mol", "kcal/mole", "kcalgfw^-1", "kcalgfw-1",
        "cal15mole−1", "cal15mol−1", "calit/mol", "calit/mole",
        "calitmol^-1", "cal/mol", "cal/mole", "calgfw^-1", "calgfw-1",
        "j/mol", "j/mole", "kj/mol", "kj/mole", "kjpermol", "kjmol^-1",
        "kj/molcasio3", "kjmol−1casio3",
    )
    heat_capacity_units = (
        "cal15mole−1°C−1", "cal15mole−1C−1", "cal15mole−1K−1",
        "cal15mol−1°C−1", "cal15mol−1C−1", "cal15mol−1K−1",
        "cal/mol/K", "cal/molk", "cal/deg-mole", "cal/degmole",
        "calmol^-1k^-1", "caldeg^-1gfw^-1",
        "j/mol/k", "j/molk", "j/deg-mole", "j/degmole", "jk^-1mol^-1",
        "jmol^-1k^-1", "kJmol−1K−1CaSiO3",
    )

    cases = (
        (Quantity.P_PARTIAL, pressure_units),
        (Quantity.DELTA_FG, delta_g_units),
        (Quantity.CP, heat_capacity_units),
    )
    reference = Decimal("4.07")
    width = Decimal("0.15")
    # Decimal's 28-digit context rounds 101325 / 760; permit only the final
    # converted DEX digits to vary. This remains 14 orders tighter than the
    # 1e-12 relative error expected from even a small unit-factor mistake.
    relative_tolerance = Decimal("1e-26")
    for quantity, units in cases:
        bands = []
        for unit in units:
            converted_reference, canonical_unit = _convert_uncertainty_width(
                quantity, reference, unit
            )
            converted_width, width_unit = _convert_uncertainty_width(
                quantity, width, unit
            )
            assert converted_reference is not None
            assert converted_width is not None
            assert canonical_unit == width_unit
            band = _metric_uncertainty_width(
                MetricOperation.DEX,
                quantity,
                converted_reference,
                converted_width,
                canonical_unit,
            )
            assert band is not None
            bands.append(band)
        assert all(
            abs(band - bands[0]) <= abs(bands[0]) * relative_tolerance
            for band in bands
        )


def test_unconverted_canonical_u4_point_keeps_the_canonical_fallback() -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    # This u4 fixture represents a width already expressed in the unchanged
    # canonical point unit; it deliberately carries no conversion derivation.
    u4 = replace(
        source,
        derivation=None,
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim={"sigma": "0.0000015"},
        ),
    )
    explicit = replace(
        u4,
        uncertainty=replace(u4.uncertainty, basis="Pa"),
    )
    assert _band(u4).refusal is None
    assert _band(u4).band == _band(explicit).band


def test_relative_width_remains_relative() -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    relative = replace(
        source,
        derivation=None,
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="0.15 relative",
            value=Decimal("0.15"),
            basis="relative",
        ),
    )
    fraction = replace(
        relative,
        uncertainty=replace(relative.uncertainty, basis="fraction"),
    )
    assert _band(relative).band == _band(fraction).band


def test_unknown_converted_point_unit_refuses_the_band_with_a_typed_reason() -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    unknown = replace(
        source,
        derivation=replace(source.derivation, relation="unmapped_to_Pa"),
    )
    result = _band(unknown)
    assert result.band is None
    assert result.refusal is not None
    assert result.refusal["reason"] == "printed_uncertainty_source_unit_missing"
    assert result.refusal["missing_field"] == (
        "uncertainty unit or observation.derivation.relation"
    )


def test_mutation_dropping_nested_basis_read_is_caught(monkeypatch) -> None:
    source = _stored_row(
        "mathieu-2009-sodium-solubility-thesis",
        "mathieu_2009_t1_acms13_cms8_na2o_analysed",
    )
    without_conversion = replace(source, derivation=None)
    explicit = replace(
        without_conversion,
        uncertainty=replace(without_conversion.uncertainty, basis="atm"),
    )
    expected = _band(explicit).band
    with monkeypatch.context() as patch:
        patch.setattr(
            "simulator.battery.score._uncertainty_unit", _legacy_unit_fallback
        )
        with pytest.raises(AssertionError):
            assert _band(without_conversion).band == expected


def test_mutation_restoring_canonical_fallback_is_caught(monkeypatch) -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    unknown = replace(
        source,
        derivation=replace(source.derivation, relation="unmapped_to_Pa"),
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            "simulator.battery.score._uncertainty_unit", _legacy_unit_fallback
        )
        with pytest.raises(AssertionError):
            assert _band(unknown).refusal is not None


def test_mutation_converting_the_width_twice_is_caught(monkeypatch) -> None:
    source = _stored_row(
        "shornikov-1994-mullite-kems",
        "shornikov_1994_sio_partial_pressure_1933k",
    )
    expected = _band(source).band
    convert_once = _convert_uncertainty_width

    def convert_twice(quantity, width, source_unit, *, source_observation=None):
        first, converted_unit = convert_once(
            quantity,
            width,
            source_unit,
            source_observation=source_observation,
        )
        if first is None:
            return None, converted_unit
        second, second_unit = convert_once(
            quantity,
            first,
            source_unit,
            source_observation=source_observation,
        )
        return second, second_unit

    with monkeypatch.context() as patch:
        patch.setattr(
            "simulator.battery.score._convert_uncertainty_width", convert_twice
        )
        with pytest.raises(AssertionError):
            assert _band(source).band == expected
