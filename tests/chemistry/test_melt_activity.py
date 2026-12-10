"""Fail-closed and prose-contract tests for simulator.chemistry.melt_activity."""

from __future__ import annotations

import math
from dataclasses import replace

import pytest

from simulator.chemistry.melt_activity import (
    MELT_OXIDE_ACTIVITY_COEFFICIENTS,
    MELT_OXIDE_ACTIVITY_LIMITATION,
    P2O5_ACTIVITY_COEFFICIENT,
    melt_oxide_activity,
    melt_oxide_gamma_domain_authority,
    na_reductant_activity_shift_kj_per_mol_o2,
    single_cation_mole_fractions,
    table_gamma_effective,
)


# Sossi & Fegley 2018 Table 2 printed envelopes, as transcribed in
# data/literature/extracts/kems-041-sossi-fegley-2018.yaml and
# tests/fixtures/corpus/sossi-fegley-2018-volatility/benchmark-fixture.yaml.
_TABLE2_RANGE = {
    "CaO": (0.001, 0.15),
    "Al2O3": (0.28, 0.37),
    "SiO2": (0.9, 1.1),
    "TiO2": (1.5, 1.7),
    "Cr2O3": (23.0, 42.0),
    "MgO": (0.25, 4.0),
    "MnO": (0.5, 7.2),  # CAS row (Ohta & Suito 1995), not FCMS(P)
}
_TABLE2_TEMP_BAND_K = {
    "CaO": (1873.0, 1873.0),
    "Al2O3": (1573.0, 1773.0),
    "SiO2": (1573.0, 1773.0),
    "TiO2": (1573.0, 1773.0),
    "Cr2O3": (1773.0, 1773.0),
    "MgO": (1873.0, 1873.0),
    "MnO": (1873.0, 1873.0),
}


def test_limitation_does_not_claim_cited_point_or_universal_domain_status() -> None:
    text = MELT_OXIDE_ACTIVITY_LIMITATION
    assert "cited table coefficient" not in text
    assert "geometric midpoint" in text
    assert "valid_range_K is unset" in text
    assert "status-bearing" in text


def test_table2_range_rows_remain_geometric_midpoints_with_source_bands() -> None:
    for parent, (low, high) in _TABLE2_RANGE.items():
        coeff = MELT_OXIDE_ACTIVITY_COEFFICIENTS[parent]
        geometric = math.sqrt(low * high)
        assert coeff.gamma == pytest.approx(geometric, rel=0.03)
        assert coeff.valid_range_K == _TABLE2_TEMP_BAND_K[parent]
        assert "geometric midpoint" in coeff.citation
        assert "DOI" in coeff.citation


@pytest.mark.parametrize(("parent", "band_K"), _TABLE2_TEMP_BAND_K.items())
def test_table2_temperature_band_edges_flag_without_changing_activity(
    parent, band_K
) -> None:
    source_low, source_high = band_K
    resolution = MELT_OXIDE_ACTIVITY_COEFFICIENTS[parent].printed_resolution_K
    low = source_low - resolution / 2.0
    high = source_high + resolution / 2.0
    temperatures = {
        source_low,
        source_high,
        low,
        high,
        (low + high) / 2.0,
        low - 0.001,
        high + 0.001,
    }
    previous_activity = None
    for temperature_K in sorted(temperatures):
        activity = melt_oxide_activity(
            parent,
            {},
            cation_mol_fraction={parent: 0.01},
            temperature_K=temperature_K,
        )
        assert activity is not None
        assert activity.valid_range_K == (low, high)
        if previous_activity is None:
            previous_activity = activity.activity
        assert activity.gamma == MELT_OXIDE_ACTIVITY_COEFFICIENTS[parent].gamma
        assert activity.activity == pytest.approx(previous_activity)
        notice = activity.provenance()["gamma_domain_authority"]
        assert notice["gamma_domain_K"] == (low, high)
        if low <= temperature_K <= high:
            assert notice["authority_status"] == "in_domain"
            assert activity.warning is None
        else:
            assert notice["authority_status"] == "out_of_gamma_domain"
            assert activity.warning is not None
            assert f"valid_range_K=[{low:.12g}, {high:.12g}]" in activity.warning


def test_na_and_k_remain_cited_point_anchors_with_domains() -> None:
    na = MELT_OXIDE_ACTIVITY_COEFFICIENTS["Na2O"]
    k = MELT_OXIDE_ACTIVITY_COEFFICIENTS["K2O"]
    assert na.gamma == pytest.approx(1.0e-3)
    assert k.gamma == pytest.approx(3.5e-5)
    assert na.valid_range_K == (1673.15, 1673.15)
    assert na.printed_resolution_K == 0.01
    assert na.comparison_range_K == pytest.approx((1673.145, 1673.155))
    assert k.valid_range_K == (1500.0, 1500.0)
    assert k.printed_resolution_K == 1.0
    assert k.comparison_range_K == (1499.5, 1500.5)
    assert P2O5_ACTIVITY_COEFFICIENT.valid_range_K == (1823.0, 1923.0)


def test_lunar_ca_mid_range_activity_is_unchanged() -> None:
    activity = melt_oxide_activity(
        "CaO", {}, cation_mol_fraction={"CaO": 0.1156}
    )
    assert activity is not None
    assert activity.effective_gamma == pytest.approx(0.012)
    assert activity.activity == pytest.approx(0.012 * 0.1156)


@pytest.mark.parametrize("temperature_K", [float("nan"), float("inf"), 0.0, -1.0])
def test_gamma_domain_authority_refuses_nonphysical_temperature(temperature_K):
    with pytest.raises(ValueError, match="temperature_K must be finite and positive"):
        melt_oxide_gamma_domain_authority("Na2O", temperature_K)


@pytest.mark.parametrize("gamma", [float("nan"), float("inf"), 0.0, -1.0])
def test_gamma_domain_authority_refuses_nonphysical_gamma(gamma):
    with pytest.raises(ValueError, match="gamma must be finite and positive"):
        melt_oxide_gamma_domain_authority("Na2O", 1673.15, gamma=gamma)


def test_gamma_domain_authority_in_domain_anchor_still_labels_na() -> None:
    payload = melt_oxide_gamma_domain_authority("Na2O", 1673.15)
    assert payload is not None
    assert payload["authority_status"] == "in_domain"
    assert payload["gamma"] == pytest.approx(1.0e-3)
    assert payload["gamma_domain_K"] == pytest.approx((1673.145, 1673.155))
    for parent in ("CaO", "MgO"):
        payload = melt_oxide_gamma_domain_authority(parent, 1873.15)
        assert payload is not None
        assert payload["authority_status"] == "in_domain"
        assert payload["gamma_domain_K"] == (1872.5, 1873.5)
        outside = melt_oxide_gamma_domain_authority(parent, 1874.0)
        assert outside is not None
        assert outside["authority_status"] == "out_of_gamma_domain"


@pytest.mark.parametrize(
    ("parent", "temperature_K", "authority_status"),
    (
        ("Na2O", 1673.145, "in_domain"),
        ("Na2O", 1673.155, "in_domain"),
        ("Na2O", 1673.144, "out_of_gamma_domain"),
        ("Na2O", 1673.156, "out_of_gamma_domain"),
        ("K2O", 1499.5, "in_domain"),
        ("K2O", 1500.5, "in_domain"),
        ("K2O", 1499.499, "out_of_gamma_domain"),
        ("K2O", 1500.501, "out_of_gamma_domain"),
    ),
)
def test_point_band_printed_resolution_controls_domain_edges(
    parent, temperature_K, authority_status
):
    payload = melt_oxide_gamma_domain_authority(parent, temperature_K)

    assert payload is not None
    assert payload["authority_status"] == authority_status
    assert payload["gamma_domain_K"] == pytest.approx(
        MELT_OXIDE_ACTIVITY_COEFFICIENTS[parent].comparison_range_K
    )


def test_undeclared_temperature_band_emits_band_unknown_and_keeps_value(
    monkeypatch,
) -> None:
    coefficient = MELT_OXIDE_ACTIVITY_COEFFICIENTS["CaO"]
    monkeypatch.setitem(
        MELT_OXIDE_ACTIVITY_COEFFICIENTS,
        "CaO",
        replace(coefficient, valid_range_K=None),
    )

    activity = melt_oxide_activity(
        "CaO",
        {},
        cation_mol_fraction={"CaO": 0.01},
        temperature_K=2000.0,
    )

    assert activity is not None
    assert activity.activity == pytest.approx(1.2e-4)
    assert activity.valid_range_K is None
    assert activity.authority_status == (
        "gamma_band_unknown_status_bearing_non_authoritative"
    )
    assert activity.warning is not None
    assert activity.warning.startswith("band_unknown:")
    authority = activity.provenance()["gamma_domain_authority"]
    assert authority["authority_status"] == "band_unknown"
    assert "gamma_domain_K" not in authority


@pytest.mark.parametrize("temperature_K", [1672.999, 1673.001, 2473.0])
def test_na_outside_single_point_band_still_predicts_and_flags(temperature_K):
    activity = melt_oxide_activity(
        "Na2O",
        {},
        cation_mol_fraction={"Na2O": 0.01},
        temperature_K=temperature_K,
    )
    assert activity is not None
    assert activity.gamma == pytest.approx(1.0e-3)
    assert activity.activity == pytest.approx(1.0e-5)
    assert activity.valid_range_K == pytest.approx((1673.145, 1673.155))
    assert activity.authority_status == (
        "out_of_gamma_domain_status_bearing_non_authoritative"
    )
    assert activity.warning is not None
    assert "constant_gamma_extrapolated_out_of_domain" in activity.warning
    assert "valid_range_K=[1673.145, 1673.155]" in activity.warning


@pytest.mark.parametrize("x_value", [-0.1, float("nan"), float("inf"), 1.5])
def test_melt_oxide_activity_refuses_degenerate_supplied_mole_fraction(x_value):
    with pytest.raises(ValueError, match="must be finite and within \\[0, 1\\]"):
        melt_oxide_activity(
            "Na2O",
            {},
            cation_mol_fraction={"Na2O": x_value},
            temperature_K=1673.15,
        )


def test_zero_supplied_mole_fraction_remains_zero_activity() -> None:
    activity = melt_oxide_activity(
        "Na2O",
        {},
        cation_mol_fraction={"Na2O": 0.0},
        temperature_K=1673.15,
    )
    assert activity is not None
    assert activity.x_single_cation == 0.0
    assert activity.activity == 0.0
    assert activity.authority_status == "in_gamma_domain"


def test_na_reductant_shift_none_path_stays_table_gamma() -> None:
    temperature_K = 1500.0
    gamma = MELT_OXIDE_ACTIVITY_COEFFICIENTS["Na2O"].gamma
    expected = 4.0 * 8.31446261815324e-3 * temperature_K * math.log(gamma)
    assert na_reductant_activity_shift_kj_per_mol_o2(temperature_K) == pytest.approx(
        expected
    )
    assert expected == pytest.approx(-344.60563825468614)


def test_na_reductant_shift_na_free_melt_is_negative_inf() -> None:
    assert na_reductant_activity_shift_kj_per_mol_o2(
        1500.0, {"SiO2": 1.0}
    ) == float("-inf")


@pytest.mark.parametrize("account_mol", [{}, {"unknown": 1.0}])
def test_na_reductant_shift_refuses_unresolved_explicit_inventory(account_mol):
    with pytest.raises(ValueError, match="did not resolve a Na2O activity"):
        na_reductant_activity_shift_kj_per_mol_o2(1500.0, account_mol)


def test_single_cation_overflow_refuses_nonfinite_projection() -> None:
    with pytest.raises(ValueError, match="overflowed"):
        single_cation_mole_fractions({"Al2O3": 1e308})
    with pytest.raises(ValueError, match="overflowed"):
        single_cation_mole_fractions({"SiO2": 1e308, "Al2O3": 1e308})


def test_single_cation_finite_inventory_still_normalizes() -> None:
    fractions = single_cation_mole_fractions({"SiO2": 1.0, "Al2O3": 1.0})
    assert fractions["SiO2"] == pytest.approx(1.0 / 3.0)
    assert fractions["Al2O3"] == pytest.approx(2.0 / 3.0)


def test_openimcc_request_uses_formula_owner_and_keeps_admitted_oxides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace
    from decimal import Decimal
    from pathlib import Path

    from simulator.battery.enums import Engine
    from simulator.battery.generators import bench
    from simulator.battery.records import State
    from simulator.battery.score import (
        _eliezer_howald_liquid_silica_reference_default,
    )
    from tests.battery.factories import migrate_one_extract

    root = Path(__file__).resolve().parents[2]
    extract = (
        root
        / "data/literature/extracts/eliezer-howald-1978-potassium-silicate-vapor-pressure.yaml"
    )
    migrator = migrate_one_extract(root, extract, index=None, aliases={})
    migrator.finalize()
    observation = next(
        row
        for row in migrator.result.observations.values()
        if row.observation_id.endswith("phase_diagram_x0102_sio2_activity")
    )
    experiment = migrator.result.experiments[observation.experiment_id]
    point_composition = observation.point_conditions["composition"]
    printed = point_composition.state.value
    moles = {name: float(amount) for name, amount in printed.as_map().items()}
    # The request builder selects point_conditions.composition. Move 0.001
    # mol from SiO2 to V2O5 on that route so this exercises the same input it
    # would receive in production.
    moles["SiO2"] -= 0.001
    moles["V2O5"] = 0.001
    composition = replace(
        printed,
        components=tuple(
            (name, Decimal(str(amount))) for name, amount in moles.items()
        ),
    )
    observation = replace(
        observation,
        point_conditions={
            **observation.point_conditions,
            "composition": replace(
                point_composition, state=State.of(composition)
            ),
        },
    )
    observation, notice = _eliezer_howald_liquid_silica_reference_default(
        observation
    )
    assert notice is not None

    monkeypatch.setattr(bench, "multivalent_components", lambda *_a, **_kw: ())
    request = bench.activity_request_for_engine(
        experiment, observation, Engine.OPENIMCC.value
    )
    assert request is not None and request.payload is not None
    # KO0.5 is two formula units per K2O, so 0.102 / 2 = 0.051 K2O;
    # the point silica is 0.898 before moving 0.001 mol into V2O5.
    assert request.payload["composition_mol"] == pytest.approx(
        {"K2O": 0.051, "SiO2": 0.897, "V2O5": 0.001}
    )


def test_signed_dust_floor_is_unchanged() -> None:
    assert single_cation_mole_fractions({"Cr2O3": -1.76e-15}) == {}
    assert single_cation_mole_fractions({"Cr2O3": -1.0e-12}) == {}
    with pytest.raises(ValueError, match="non-negative"):
        single_cation_mole_fractions({"Cr2O3": -1.0001e-12})


def test_blend_start_seam_is_still_the_shipped_0_99_cutoff() -> None:
    gamma = 31.1
    assert table_gamma_effective(gamma, 0.99) == pytest.approx(31.1)
    assert table_gamma_effective(gamma, 0.99, blend_start=0.99) == pytest.approx(31.1)
    near_unity = table_gamma_effective(gamma, 1.0 - 1.0e-9)
    assert near_unity * (1.0 - 1.0e-9) == pytest.approx(1.0, abs=2.0e-9)
