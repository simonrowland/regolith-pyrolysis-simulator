"""d-460 oxide-activity vapour bridge for bulks MELTS refuses before launch.

The bridge is predict-and-flag. These tests pin the notice, the typed
refusals, the single-cation activity basis, the catalog temperature
notice, and the mutations (dropped notice, re-refusal, MELTS launch,
cation-power restored). Residuals are printed and not tuned.
"""

from __future__ import annotations

from dataclasses import replace
import math
from pathlib import Path
import warnings

import pytest

from engines.alphamelts.domain import DEFAULT_SILICATE_NETWORK_BAND_WT_PCT
from simulator.accounting.formulas import project_oxide_composition
from simulator.battery.composition import composition_wt_pct
from simulator.battery.enums import Authority, Engine, ExecutionState, RefusalReason
from simulator.battery.score import (
    EnginePrediction,
    _bench_for_score,
    _comparison_identity,
    _pressure_independent_comparison,
    load_score_context,
    predict_with_engine,
    temperature_of,
)
from simulator.chemistry.ellingham_graph import (
    _load_default_vapor_pressure_data,
    effective_equilibrium_pressure_Pa,
)
from simulator.chemistry.melt_activity import (
    MELT_OXIDE_IDEAL_SOLUTION_MODEL,
    melt_oxide_activity,
    oxide_activity_vapour_bridge_reason,
    predict_oxide_activity_vapour,
    single_cation_mole_fractions,
)

ROOT = Path(__file__).resolve().parents[2]
SHORNIKOV_CAO = (
    "shornikov-2020-cao-tio2-melts::"
    "shornikov_2020_table3_cao_gas_partial_pressure_2278k_x75_18"
)
STOLYAROVA_AL2O = (
    "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement::"
    "stolyarova_2023_s5_sample3_al2o_partial_pressure::T=2533:h=beeaeb1532b7"
)
STOLYAROVA_SR = (
    "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement::"
    "stolyarova_2023_s1_sample1_sr_partial_pressure::T=2437:h=3718547bf48f"
)
_BRIDGE_REASONS = (
    "silicate_window",
    "forbidden_species",
    "subprocess_cao_sio2_binary_crash",
)


@pytest.fixture(scope="module")
def bridge_context():
    return load_score_context(
        ROOT,
        sources=(
            "shornikov-2020-cao-tio2-melts",
            "mathieu-2009-sodium-solubility-thesis",
            "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement",
        ),
    )


def _row(context, observation_id: str):
    rows = [
        row
        for row in context.observations.values()
        if observation_id in row.observation_id
    ]
    assert len(rows) >= 1
    exact = [row for row in rows if row.observation_id == observation_id]
    assert len(exact) == 1
    return exact[0]


def _predict(context, row):
    experiment = context.experiments[row.experiment_id]
    bench = _bench_for_score(experiment, context.benches)
    return predict_with_engine(
        Engine.ALPHAMELTS,
        row,
        experiment=experiment,
        bench=bench,
    )


def _notice_text(prediction) -> str:
    return "\n".join(notice.reason for notice in prediction.notices)


def _certified_band_text() -> str:
    low, high = DEFAULT_SILICATE_NETWORK_BAND_WT_PCT
    return f"SiO2 [{low:g}, {high:g}] wt%"


def test_shornikov_cao_tio2_row_is_a_flagged_extrapolated_pressure(bridge_context):
    prediction = _predict(bridge_context, _row(bridge_context, SHORNIKOV_CAO))
    text = _notice_text(prediction)
    band = _certified_band_text()

    assert prediction.value is not None and prediction.value > 0
    assert prediction.unit == "Pa"
    assert prediction.authority is Authority.EXTRAPOLATED
    assert prediction.execution.state is ExecutionState.PRODUCED
    assert prediction.execution.call_evidence == (
        "oxide_activity_vapour_bridge:silicate_window"
    )
    assert "original_reason=silicate_window" in text
    assert "authority=extrapolated" in text
    assert f"certified_band={band}" in text
    assert "activity is not a MELTS activity" in text
    assert "ideal (gamma=1)" not in text
    bridge = [
        notice
        for notice in prediction.notices
        if notice.origin
        == "simulator.chemistry.melt_activity.predict_oxide_activity_vapour"
    ]
    sentence = [notice for notice in bridge if notice.band == band]
    assert len(sentence) == 1
    assert sentence[0].band == band
    temperature = [
        notice
        for notice in bridge
        if notice.reason == "catalog_temperature_extrapolated"
    ]
    assert len(temperature) == 1
    assert temperature[0].band == "[1757, 2273.15] K"
    assert temperature[0].authority is Authority.EXTRAPOLATED
    assert "ideal (gamma=1)" not in temperature[0].reason
    stored = prediction.certified_band
    assert stored is not None
    low, high = DEFAULT_SILICATE_NETWORK_BAND_WT_PCT
    assert float(stored["SiO2_wt_pct"][0]) == low
    assert float(stored["SiO2_wt_pct"][1]) == high


def test_only_the_bridge_can_omit_total_pressure_on_alphamelts(bridge_context):
    row = _row(bridge_context, STOLYAROVA_AL2O)
    prediction = _predict(bridge_context, row)
    assert _pressure_independent_comparison(row, replace(prediction, notices=()))
    compared = _comparison_identity(row.identity, row, prediction)
    assert compared.total_pressure_Pa.is_value
    assert row.identity.total_pressure_Pa.is_unknown

    printed = _row(bridge_context, SHORNIKOV_CAO)
    bridge = _predict(bridge_context, printed)
    assert not _pressure_independent_comparison(printed, bridge)
    compared = _comparison_identity(printed.identity, printed, bridge)
    assert compared.total_pressure_Pa == printed.identity.total_pressure_Pa

    # Mathieu Table 1 is a direct engine call. Even copied bridge notices
    # cannot discharge its missing in-cell pressure.
    direct = _row(
        bridge_context,
        "mathieu-2009-sodium-solubility-thesis::mathieu_2009_t1_acms14_cms12_na2o_analysed",
    )
    ordinary = EnginePrediction(
        engine=Engine.ALPHAMELTS,
        channel=prediction.channel,
        execution=replace(prediction.execution, call_evidence="alphamelts"),
        identity=direct.identity,
        notices=prediction.notices,
    )
    assert not _pressure_independent_comparison(direct, ordinary)
    compared = _comparison_identity(direct.identity, direct, ordinary)
    assert compared.total_pressure_Pa.is_unknown


def test_stolyarova_al2o_row_flags_ideal_sro_not_al2o3(bridge_context):
    prediction = _predict(bridge_context, _row(bridge_context, STOLYAROVA_AL2O))
    text = _notice_text(prediction)

    assert prediction.value is not None and prediction.value > 0
    assert prediction.unit == "Pa"
    assert prediction.authority is Authority.EXTRAPOLATED
    assert prediction.execution.state is ExecutionState.PRODUCED
    assert any(
        f"original_reason={token}" in text for token in _BRIDGE_REASONS
    )
    assert "activity is not a MELTS activity" in text
    ideal = text.split("ideal (gamma=1) for ", 1)[1]
    assert "SrO" in ideal
    assert "Al2O3" not in ideal


def test_stolyarova_elemental_sr_has_no_vapour_pressure_row(bridge_context):
    prediction = _predict(bridge_context, _row(bridge_context, STOLYAROVA_SR))

    assert prediction.value is None
    assert prediction.authority is Authority.REFUSED
    assert prediction.refusal_reason is RefusalReason.UNSUPPORTED
    assert prediction.execution.state is ExecutionState.UNSUPPORTED
    assert prediction.refusal_detail["reason"] == "no_vapour_pressure_row"
    assert prediction.refusal_detail["original_reason"] in _BRIDGE_REASONS
    assert "ideal (gamma=1)" not in _notice_text(prediction)


def test_stolyarova_sro_activity_on_the_real_composition_is_ideal(bridge_context):
    row = _row(bridge_context, STOLYAROVA_AL2O)
    composition = row.identity.composition
    assert composition is not None and composition.is_value
    assert composition.value is not None
    weights = composition_wt_pct(composition.value)
    assert weights is not None
    assert "SrO" in weights and "Al2O3" in weights
    account = project_oxide_composition(weights, source_basis="wt_pct")
    fractions = single_cation_mole_fractions(
        account, parse_untabulated_oxides=True
    )
    assert "SrO" in fractions
    temperature = temperature_of(row.identity)
    assert temperature is not None
    resolved = melt_oxide_activity(
        "SrO",
        account,
        cation_mol_fraction=fractions,
        temperature_K=float(temperature),
    )
    assert resolved is not None
    assert resolved.activity_model == MELT_OXIDE_IDEAL_SOLUTION_MODEL
    assert resolved.gamma == 1.0
    assert resolved.activity == pytest.approx(fractions["SrO"])


def test_nio_vapour_over_an_untabulated_parent_is_ideal_flagged():
    result = predict_oxide_activity_vapour(
        "NiO",
        {"NiO": 40.0, "Al2O3": 60.0},
        1800.0,
        1.0e-6,
        original_reason="forbidden_species",
        certified_band_wt_pct=DEFAULT_SILICATE_NETWORK_BAND_WT_PCT,
    )
    assert result.pressure_Pa is not None and result.pressure_Pa > 0.0
    assert result.ideal is True
    assert result.authority == "extrapolated"
    assert "activity is not a MELTS activity" in result.notice
    assert "NiO" in result.notice.split("ideal (gamma=1) for ", 1)[1]


@pytest.mark.parametrize(
    ("temperature_K", "reason"),
    [
        (0.0, "no_temperature"),
        (-1.0, "no_temperature"),
        (float("inf"), "non_numeric"),
    ],
)
def test_battery_bridge_refuses_invalid_temperature(temperature_K, reason):
    prediction = predict_oxide_activity_vapour(
        "SiO",
        {"SiO2": 100.0},
        temperature_K,
        1.0e-6,
        original_reason="silicate_window",
        certified_band_wt_pct=DEFAULT_SILICATE_NETWORK_BAND_WT_PCT,
    )

    assert prediction.pressure_Pa is None
    assert prediction.refusal_reason == reason
    assert prediction.detail == "temperature_K"


def test_effective_pressure_keeps_temperature_error_type_by_row_kind():
    from simulator.chemistry.ellingham_graph import EllinghamPressureRefusal
    from simulator.vapour_rail.catalog import CatalogCompileError

    compiled_payload = _load_default_vapor_pressure_data()
    with pytest.raises(
        CatalogCompileError, match="temperature_K must be finite and positive"
    ):
        effective_equilibrium_pressure_Pa(
            "CaO_gas",
            math.inf,
            1.0e-6,
            vapor_pressure_data=compiled_payload,
            a_oxide=1.0,
        )

    legacy_rows = {
        "metals": {},
        "oxide_vapors": {
            "SiO": {
                "parent_oxide": "SiO2",
                "antoine": {"A": 2.0, "B": 0.0, "C": 0.0},
                "valid_range_K": [1000.0, 2500.0],
            },
        },
    }
    with pytest.raises(EllinghamPressureRefusal, match="Antoine reference pressure"):
        effective_equilibrium_pressure_Pa(
            "SiO",
            math.inf,
            1.0e-6,
            vapor_pressure_data=legacy_rows,
            a_oxide=1.0,
        )


def test_battery_activity_bridge_uses_shared_gas_row_evaluator(monkeypatch):
    from simulator.chemistry import ellingham_graph

    original_evaluator = ellingham_graph.evaluate_gas_row_Pa
    evaluated = []

    def record_evaluation(row, *args, **kwargs):
        result = original_evaluator(row, *args, **kwargs)
        result = result._replace(pressure_Pa=result.pressure_Pa * 1.000001)
        species = kwargs.get("species") or getattr(row, "species_id", None)
        assert species is not None, f"unmatched bridge gas row {row!r}"
        evaluated.append(
            (
                species,
                float(args[0]),
                kwargs.get("reference_pressure_kind"),
                result.pressure_Pa,
            )
        )
        return result

    monkeypatch.setattr(
        ellingham_graph, "evaluate_gas_row_Pa", record_evaluation
    )

    prediction = predict_oxide_activity_vapour(
        "CaO",
        {"CaO": 100.0},
        1800.0,
        1.0e-6,
        original_reason="silicate_window",
        certified_band_wt_pct=DEFAULT_SILICATE_NETWORK_BAND_WT_PCT,
    )
    assert prediction.pressure_Pa is not None
    assert evaluated

    def assert_rail_marked(species, temperature_K, reference_kind, prediction):
        rows = [
            row
            for row in evaluated
            if row[0] == species and row[1] == temperature_K
        ]
        assert rows
        assert {row[2] for row in rows} == {reference_kind}
        assert any(prediction.pressure_Pa == row[3] for row in rows)

    assert_rail_marked("CaO_gas", 1800.0, "compiled_catalog", prediction)

    legacy_rows = {
        "metals": {
            "Ca": {
                "formula": "Ca",
                "parent_oxide": "CaO",
                "fit_target": "pure_component_psat",
                "antoine": {"A": 2.0, "B": 0.0, "C": 0.0},
                "gas_rail_standard_reaction": {
                    "authoritative": True,
                    "status": "active",
                    "antoine": {"A": 2.0, "B": 0.0, "C": 0.0},
                    "oxide_activity_exponent": 1.0,
                    "pO2_exponent": 0.0,
                    "pO2_reference_bar": 1.0,
                },
            },
            "Mg": {
                "formula": "Mg",
                "parent_oxide": "MgO",
                "fit_target": "pure_component_psat",
                "gas_rail_standard_reaction": {
                    "authoritative": False,
                    "status": "dormant_non_authoritative",
                    "antoine": {"A": 2.0, "B": 0.0, "C": 0.0},
                },
            },
            "Al": {
                "formula": "Al",
                "parent_oxide": "Al2O3",
                "fit_target": "standard_reaction_term",
                "antoine": {"A": 2.0, "B": 0.0, "C": 0.0},
                "oxide_activity_exponent": 1.0,
                "pO2_exponent": 0.0,
            },
        },
        "oxide_vapors": {
            "SiO": {
                "formula": "SiO",
                "parent_oxide": "SiO2",
                "antoine": {"A": 2.0, "B": 0.0, "C": 0.0},
                "valid_range_K": [1000.0, 2500.0],
                "pO2_reference_bar": 1e-9,
            },
            "CrO2": {
                "formula": "CrO2",
                "parent_oxide": "Cr2O3",
                "antoine": {"A": 2.0, "B": 0.0, "C": 0.0},
                "valid_range_K": [1000.0, 2500.0],
                "pO2_exponent": -0.25,
                "pO2_reference_bar": 1.0,
            },
        },
    }
    monkeypatch.setattr(
        ellingham_graph,
        "_load_default_vapor_pressure_data",
        lambda: legacy_rows,
    )
    for species, composition, temperature_K in (
        ("SiO", {"SiO2": 100.0}, 1800.0),
        ("CrO2", {"Cr2O3": 100.0}, 1800.0),
    ):
        prediction = predict_oxide_activity_vapour(
            species,
            composition,
            temperature_K,
            1.0e-6,
            original_reason="silicate_window",
            certified_band_wt_pct=DEFAULT_SILICATE_NETWORK_BAND_WT_PCT,
        )
        assert prediction.pressure_Pa is not None
        assert_rail_marked(species, temperature_K, "antoine", prediction)

    # Ca below boil uses the condensed metal fit; above boil its explicit
    # gas-rail reaction wins. Dormant Mg gas rail falls through to fugacity.
    for species, composition, temperature_K, reference_kind in (
        ("Ca", {"CaO": 100.0}, 1600.0, "antoine"),
        ("Ca", {"CaO": 100.0}, 1800.0, "antoine"),
        ("Mg", {"MgO": 100.0}, 1800.0, "standard_pressure"),
    ):
        prediction = predict_oxide_activity_vapour(
            species,
            composition,
            temperature_K,
            1.0e-6,
            original_reason="silicate_window",
            certified_band_wt_pct=DEFAULT_SILICATE_NETWORK_BAND_WT_PCT,
        )
        assert prediction.pressure_Pa is not None
        assert_rail_marked(species, temperature_K, reference_kind, prediction)

    prediction = predict_oxide_activity_vapour(
        "Al",
        {"Al2O3": 100.0},
        1800.0,
        1.0e-6,
        original_reason="silicate_window",
        certified_band_wt_pct=DEFAULT_SILICATE_NETWORK_BAND_WT_PCT,
    )
    assert prediction.pressure_Pa is not None
    assert_rail_marked("Al", 1800.0, "antoine", prediction)


def test_battery_bridge_rejects_overflowing_oxygen_factor(monkeypatch):
    from simulator.chemistry import ellingham_graph

    monkeypatch.setattr(
        ellingham_graph,
        "_load_default_vapor_pressure_data",
        lambda: {
            "metals": {},
            "oxide_vapors": {
                "SiO": {
                    "formula": "SiO",
                    "parent_oxide": "SiO2",
                    "antoine": {"A": 2.0, "B": 0.0, "C": 0.0},
                    "valid_range_K": [1000.0, 2500.0],
                    "pO2_exponent": -1000.0,
                    "pO2_reference_bar": 1.0,
                }
            },
        },
    )

    with pytest.raises(OverflowError) as oxygen_error:
        predict_oxide_activity_vapour(
            "SiO",
            {"SiO2": 100.0},
            1800.0,
            1.0e-6,
            original_reason="silicate_window",
            certified_band_wt_pct=DEFAULT_SILICATE_NETWORK_BAND_WT_PCT,
        )
    assert type(oxygen_error.value) is OverflowError
    assert oxygen_error.value.args == (34, "Result too large")
    assert str(oxygen_error.value) == "(34, 'Result too large')"


def test_pure_cao_recovers_the_table_vapour_pressure():
    temperature_K = 2000.0
    pO2_bar = 1.0e-6
    result = predict_oxide_activity_vapour(
        "CaO",
        {"CaO": 100.0},
        temperature_K,
        pO2_bar,
        original_reason="silicate_window",
        certified_band_wt_pct=DEFAULT_SILICATE_NETWORK_BAND_WT_PCT,
    )
    table = effective_equilibrium_pressure_Pa(
        "CaO_gas",
        temperature_K,
        pO2_bar,
        vapor_pressure_data=_load_default_vapor_pressure_data(),
        a_oxide=1.0,
    )
    assert result.refusal_reason is None
    assert result.pressure_Pa == table
    assert result.authority == "extrapolated"
    assert result.temperature_band_K is None
    assert "ideal (gamma=1)" not in result.notice
    mixture = predict_oxide_activity_vapour(
        "CaO",
        {"CaO": 40.0, "TiO2": 60.0},
        temperature_K,
        pO2_bar,
        original_reason="silicate_window",
        certified_band_wt_pct=DEFAULT_SILICATE_NETWORK_BAND_WT_PCT,
    )
    assert mixture.pressure_Pa is not None
    assert mixture.pressure_Pa != table
    assert mixture.temperature_band_K is None


def _resolved_parent(parent_oxide: str, composition: dict[str, float], temperature_K: float):
    account = project_oxide_composition(composition, source_basis="wt_pct")
    fractions = single_cation_mole_fractions(
        account, parse_untabulated_oxides=True
    )
    resolved = melt_oxide_activity(
        parent_oxide,
        account,
        cation_mol_fraction=fractions,
        temperature_K=temperature_K,
    )
    assert resolved is not None
    return resolved


def _catalog_pressure(species_key: str, temperature_K: float, pO2_bar: float, activity: float) -> float:
    return float(
        effective_equilibrium_pressure_Pa(
            species_key,
            temperature_K,
            pO2_bar,
            vapor_pressure_data=_load_default_vapor_pressure_data(),
            a_oxide=activity,
        )
    )


def test_al2o_uses_the_single_cation_activity_once():
    """60 wt% Al2O3 + 40 wt% SrO. Al2O is a_AlO1.5^2, not a^4."""

    composition = {"Al2O3": 60.0, "SrO": 40.0}
    temperature_K = 1800.0
    pO2_bar = 1.0e-8
    resolved = _resolved_parent("Al2O3", composition, temperature_K)
    assert resolved.activity != 1.0
    result = predict_oxide_activity_vapour(
        "Al2O",
        composition,
        temperature_K,
        pO2_bar,
        original_reason="forbidden_species",
        certified_band_wt_pct=DEFAULT_SILICATE_NETWORK_BAND_WT_PCT,
    )
    assert result.refusal_reason is None
    assert result.species_key is not None
    expected = _catalog_pressure(
        result.species_key, temperature_K, pO2_bar, resolved.activity
    )
    doubled = _catalog_pressure(
        result.species_key,
        temperature_K,
        pO2_bar,
        resolved.thermodynamic_parent_activity(),
    )
    assert result.activity == pytest.approx(resolved.activity)
    assert result.pressure_Pa == expected
    assert result.pressure_Pa != doubled
    assert expected == pytest.approx(2.981e-12, rel=1.0e-3)
    assert doubled == pytest.approx(1.752e-13, rel=1.0e-3)
    ratio = doubled / expected
    assert math.log10(ratio) == pytest.approx(-1.2307, abs=1.0e-3)
    assert math.sqrt(ratio) == pytest.approx(resolved.activity)


def test_pre_raising_the_cation_count_fails_the_al2o_pin(monkeypatch):
    import simulator.chemistry.melt_activity as melt_activity

    def raised(resolved, _row):
        return float(resolved.thermodynamic_parent_activity())

    monkeypatch.setattr(
        melt_activity, "vapour_compiled_source_activity", raised
    )
    composition = {"Al2O3": 60.0, "SrO": 40.0}
    temperature_K = 1800.0
    pO2_bar = 1.0e-8
    resolved = _resolved_parent("Al2O3", composition, temperature_K)
    patched = melt_activity.vapour_compiled_source_activity(resolved, {})
    assert patched == pytest.approx(resolved.thermodynamic_parent_activity())
    assert patched != pytest.approx(resolved.activity)
    result = predict_oxide_activity_vapour(
        "Al2O",
        composition,
        temperature_K,
        pO2_bar,
        original_reason="forbidden_species",
        certified_band_wt_pct=DEFAULT_SILICATE_NETWORK_BAND_WT_PCT,
    )
    assert result.species_key is not None
    expected = _catalog_pressure(
        result.species_key, temperature_K, pO2_bar, resolved.activity
    )
    doubled = _catalog_pressure(
        result.species_key,
        temperature_K,
        pO2_bar,
        resolved.thermodynamic_parent_activity(),
    )
    assert result.pressure_Pa == doubled
    with pytest.raises(AssertionError):
        assert result.pressure_Pa == expected


def test_na2_parent_oxide_basis_passes_a_single_to_the_cation_count():
    """Na2 declares source_activity_basis parent_oxide and exponent 1.

    The source activity is a_NaO0.5**2. Passing the single-cation
    activity would drop that square.
    """

    composition = {"Na2O": 40.0, "SiO2": 60.0}
    temperature_K = 1800.0
    pO2_bar = 1.0e-8
    resolved = _resolved_parent("Na2O", composition, temperature_K)
    parent_activity = resolved.thermodynamic_parent_activity()
    assert parent_activity != pytest.approx(resolved.activity)
    result = predict_oxide_activity_vapour(
        "Na2",
        composition,
        temperature_K,
        pO2_bar,
        original_reason="forbidden_species",
        certified_band_wt_pct=DEFAULT_SILICATE_NETWORK_BAND_WT_PCT,
    )
    assert result.refusal_reason is None
    assert result.species_key == "Na2"
    expected = _catalog_pressure(
        "Na2", temperature_K, pO2_bar, parent_activity
    )
    single = _catalog_pressure(
        "Na2", temperature_K, pO2_bar, resolved.activity
    )
    assert result.activity == pytest.approx(parent_activity)
    assert result.pressure_Pa == expected
    assert result.pressure_Pa != single


def test_cao_gas_outside_the_catalog_band_keeps_that_band():
    temperature_K = 2278.0
    pO2_bar = 1.0e-8
    result = predict_oxide_activity_vapour(
        "CaO",
        {"CaO": 100.0},
        temperature_K,
        pO2_bar,
        original_reason="silicate_window",
        certified_band_wt_pct=DEFAULT_SILICATE_NETWORK_BAND_WT_PCT,
    )
    continuation: list[tuple[bool, tuple[float, float]]] = []
    effective_equilibrium_pressure_Pa(
        "CaO_gas",
        temperature_K,
        pO2_bar,
        vapor_pressure_data=_load_default_vapor_pressure_data(),
        a_oxide=1.0,
        continuation=continuation,
    )
    assert result.refusal_reason is None
    assert continuation and continuation[0][0] is True
    assert result.temperature_band_K == continuation[0][1]
    assert result.authority == "extrapolated"
    assert result.temperature_band_K is not None
    low, high = result.temperature_band_K
    assert f"[{low:g}, {high:g}] K" == "[1757, 2273.15] K"
    assert "authority=extrapolated" in result.notice
    assert "ideal (gamma=1)" not in result.notice


def test_missing_vapour_pressure_row_is_a_typed_refusal():
    result = predict_oxide_activity_vapour(
        "Sr",
        {"SrO": 40.0, "Al2O3": 60.0},
        2000.0,
        1.0e-6,
        original_reason="forbidden_species",
        certified_band_wt_pct=DEFAULT_SILICATE_NETWORK_BAND_WT_PCT,
    )
    assert result.pressure_Pa is None
    assert result.refusal_reason == "no_vapour_pressure_row"
    assert result.notice == ""
    assert result.authority == "refused"


def test_untabulated_oxide_basis_is_opt_in():
    account = {"SrO": 1.0, "Al2O3": 1.0}
    flagged = single_cation_mole_fractions(
        account, parse_untabulated_oxides=True
    )
    assert flagged["SrO"] == pytest.approx(1.0 / 3.0)
    assert flagged["Al2O3"] == pytest.approx(2.0 / 3.0)
    default = single_cation_mole_fractions(account)
    assert "SrO" not in default
    assert default["Al2O3"] == pytest.approx(1.0)


def test_bridge_decision_admits_only_the_three_pre_launch_reasons():
    for token in _BRIDGE_REASONS:
        assert (
            oxide_activity_vapour_bridge_reason(
                refusal_reason="gate_refused_in_adapter",
                engine_reason=token,
                detail=None,
            )
            == token
        )
    assert (
        oxide_activity_vapour_bridge_reason(
            refusal_reason="engine_crash",
            engine_reason="subprocess_cao_sio2_binary_crash",
            detail=None,
        )
        == "subprocess_cao_sio2_binary_crash"
    )
    assert (
        oxide_activity_vapour_bridge_reason(
            refusal_reason=(
                "oxygen_balance_no_admitted_bracket:silicate_window_refusal"
            ),
            engine_reason=None,
            detail=None,
        )
        == "silicate_window"
    )
    forbidden = (
        "oxygen_balance_no_admitted_bracket: no admitted starting cell in "
        "log10(pO2/bar) range [-30, 0]; last_admitted_pO2_bar=none; "
        "starting-cell guard refusals: "
        "gate_refused_in_adapter: forbidden_species: 31"
    )
    assert (
        oxide_activity_vapour_bridge_reason(
            refusal_reason="oxygen_balance_no_admitted_bracket",
            engine_reason=None,
            detail=forbidden,
        )
        == "forbidden_species"
    )
    cao = (
        "oxygen_balance_no_admitted_bracket:engine_domain_crash: no admitted "
        "starting cell in log10(pO2/bar) range [-30, 0]; "
        "last_admitted_pO2_bar=none; starting-cell guard refusals: "
        "engine_crash: subprocess_cao_sio2_binary_crash: 31"
    )
    assert (
        oxide_activity_vapour_bridge_reason(
            refusal_reason="oxygen_balance_no_admitted_bracket:engine_domain_crash",
            engine_reason=None,
            detail=cao,
        )
        == "subprocess_cao_sio2_binary_crash"
    )
    mixed = (
        "oxygen_balance_no_admitted_bracket: no admitted starting cell in "
        "log10(pO2/bar) range [-30, 0]; last_admitted_pO2_bar=none; "
        "starting-cell guard refusals: "
        "gate_refused_in_adapter: forbidden_species: 20, "
        "engine_crash: subprocess_died: 11"
    )
    assert (
        oxide_activity_vapour_bridge_reason(
            refusal_reason="oxygen_balance_no_admitted_bracket",
            engine_reason=None,
            detail=mixed,
        )
        is None
    )
    died = (
        "oxygen_balance_no_admitted_bracket:engine_domain_crash: no admitted "
        "starting cell in log10(pO2/bar) range [-30, 0]; "
        "last_admitted_pO2_bar=none; starting-cell guard refusals: "
        "engine_crash: subprocess_died: 31"
    )
    assert (
        oxide_activity_vapour_bridge_reason(
            refusal_reason="oxygen_balance_no_admitted_bracket:engine_domain_crash",
            engine_reason=None,
            detail=died,
        )
        is None
    )
    assert (
        oxide_activity_vapour_bridge_reason(
            refusal_reason="gate_refused_in_adapter",
            engine_reason="major_oxide_sum",
            detail=None,
        )
        is None
    )
    assert (
        oxide_activity_vapour_bridge_reason(
            refusal_reason="subprocess_died",
            engine_reason="subprocess_died",
            detail=None,
        )
        is None
    )


def test_dropping_the_bridge_notice_fails_the_flag_invariant(
    bridge_context, monkeypatch
):
    import simulator.chemistry.melt_activity as melt_activity

    original = melt_activity.predict_oxide_activity_vapour

    def drop_notice(*args, **kwargs):
        return replace(original(*args, **kwargs), notice="")

    monkeypatch.setattr(
        melt_activity, "predict_oxide_activity_vapour", drop_notice
    )
    prediction = _predict(bridge_context, _row(bridge_context, SHORNIKOV_CAO))
    assert prediction.value is not None
    with pytest.raises(AssertionError):
        assert "activity is not a MELTS activity" in _notice_text(prediction)


def test_nulling_the_bridge_decision_re_refuses_the_row(
    bridge_context, monkeypatch
):
    import simulator.chemistry.melt_activity as melt_activity

    monkeypatch.setattr(
        melt_activity,
        "oxide_activity_vapour_bridge_reason",
        lambda **_kwargs: None,
    )
    prediction = _predict(bridge_context, _row(bridge_context, SHORNIKOV_CAO))
    with pytest.raises(AssertionError):
        assert (
            prediction.value is not None
            and prediction.authority is not Authority.REFUSED
        )


def test_the_bridge_does_not_launch_melts(bridge_context, monkeypatch):
    import simulator.melt_backend.alphamelts as alphamelts

    def launched(*_args, **_kwargs):
        raise AssertionError("MELTS launched")

    monkeypatch.setattr(alphamelts, "_run_alphamelts_subprocess", launched)
    prediction = _predict(bridge_context, _row(bridge_context, SHORNIKOV_CAO))
    assert prediction.value is not None
    assert prediction.unit == "Pa"
    with pytest.raises(AssertionError, match="MELTS launched"):
        alphamelts._run_alphamelts_subprocess()


def _warn_residual(row, prediction) -> None:
    measured = float(row.value.point)
    if (
        prediction.value is None
        or measured <= 0.0
        or float(prediction.value) <= 0.0
    ):
        reason = (prediction.refusal_detail or {}).get("reason")
        line = f"RESIDUAL_DEX {row.observation_id} REFUSED {reason}"
    else:
        predicted = float(prediction.value)
        dex = math.log10(predicted / measured)
        line = (
            "RESIDUAL_DEX"
            f" {row.observation_id}"
            f" pred_Pa={predicted:.6e}"
            f" meas_Pa={measured:.6e}"
            f" dex={dex:.4f}"
        )
    print(line)
    # The gate profile rejects pytest -s, so the warning summary is the
    # receipt. The line is not an assertion.
    warnings.warn(line, stacklevel=2)


def _residual_rows(context, marker: str):
    return sorted(
        (
            row
            for row in context.observations.values()
            if marker in row.observation_id and row.value.point is not None
        ),
        key=lambda row: row.observation_id,
    )


def test_shornikov_cao_gas_residual_sample(bridge_context):
    rows = _residual_rows(bridge_context, "cao_gas_partial_pressure")
    assert len(rows) >= 10
    for row in rows[:10]:
        _warn_residual(row, _predict(bridge_context, row))


def test_stolyarova_polycation_residual_sample(bridge_context):
    al2o = _residual_rows(bridge_context, "al2o_partial_pressure")
    alo = _residual_rows(bridge_context, "alo_partial_pressure")
    assert al2o
    assert alo
    for row in (*al2o[:5], *alo[:3]):
        _warn_residual(row, _predict(bridge_context, row))
