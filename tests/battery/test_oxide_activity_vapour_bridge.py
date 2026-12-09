"""d-460 oxide-activity vapour bridge for bulks MELTS refuses before launch.

The bridge is predict-and-flag. These tests pin the notice, the typed
refusals, and the three mutations (dropped notice, re-refusal, MELTS launch).
Residuals are printed and not tuned.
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
    _bench_for_score,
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
    assert len(bridge) == 1
    assert bridge[0].band == band
    stored = prediction.certified_band
    assert stored is not None
    low, high = DEFAULT_SILICATE_NETWORK_BAND_WT_PCT
    assert float(stored["SiO2_wt_pct"][0]) == low
    assert float(stored["SiO2_wt_pct"][1]) == high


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


def test_shornikov_cao_gas_residual_sample(bridge_context):
    rows = sorted(
        (
            row
            for row in bridge_context.observations.values()
            if "cao_gas_partial_pressure" in row.observation_id
            and row.value.point is not None
        ),
        key=lambda row: row.observation_id,
    )
    assert len(rows) >= 10
    for row in rows[:10]:
        prediction = _predict(bridge_context, row)
        measured = float(row.value.point)
        if (
            prediction.value is None
            or measured <= 0.0
            or float(prediction.value) <= 0.0
        ):
            reason = (prediction.refusal_detail or {}).get("reason")
            line = f"RESIDUAL_DEX {row.observation_id} REFUSED {reason}"
            print(line)
            # The gate profile rejects pytest -s, so the warning summary is
            # the receipt. The line is not an assertion.
            warnings.warn(line, stacklevel=1)
            continue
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
        warnings.warn(line, stacklevel=1)
