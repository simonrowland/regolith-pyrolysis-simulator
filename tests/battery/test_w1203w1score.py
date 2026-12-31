"""Missing apparatus evidence is flagged on vapour and melt-activity rails."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

import simulator.battery.score as score_module
from collections.abc import Mapping

from simulator.battery.enums import (
    Authority,
    Engine,
    EvidenceClass,
    ExecutionState,
    NoticeKind,
    QUANTITY_UNITS,
    RefusalReason,
    ResidualStatus,
    ValueKind,
)
from simulator.battery.identity import quantity_token
from simulator.battery.records import (
    ApparatusGeometry,
    Execution,
    Located,
    State,
    Value,
)
from simulator.battery.score import (
    EnginePrediction,
    ScoreContext,
    _unverified_apparatus_notices,
    compile_residual,
)
from simulator.battery.validity import (
    GateCheck,
    _missing_apparatus_fact,
    run_validity_gates,
)
from tests.battery import factories as F
from tests.battery.test_migrate import _migrate_real_extract


ROOT = Path(__file__).resolve().parents[2]


def _compile_source_row(
    tmp_path,
    extract_name: str,
    observation_id: str,
    *,
    engine: Engine = Engine.OPENIMCC,
    predict=None,
):
    result = _migrate_real_extract(tmp_path, extract_name, write=False)
    row = result.observations[observation_id]
    context = ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations=result.observations,
        extract_review={row.source_id: "reviewed"},
        root=ROOT,
    )
    residual, _candidate = compile_residual(
        row,
        engine,
        context=context,
        point_observations=tuple(result.observations.values()),
        predict=predict,
    )
    return row, residual, result


def _stub_prediction(engine, reference, **_kwargs):
    identity = reference.identity
    quantity = quantity_token(identity)
    assert quantity is not None
    return EnginePrediction(
        engine=engine,
        channel=engine.value,
        execution=Execution(
            state=ExecutionState.PRODUCED, call_evidence="test:predict"
        ),
        value=Decimal("1"),
        unit=QUANTITY_UNITS[quantity],
        authority=Authority.CERTIFIED,
        coefficient_sources=("nasa-cea-thermo",),
        lineage_complete=True,
        identity=identity,
    )


_CEILING_DOES_NOT_FIX_SIGN = (
    "bias direction is not claimed: the ceiling does not fix the sign"
)
_NO_CLAIMED_BIAS = (
    "bias direction is not claimed because the in-cell pressure "
    "sum is not shown to exceed the free-molecular limit"
)
_FORBIDDEN_BIAS_SENTENCES = (
    "bias=measured_p_low",
    "Orifice intermolecular",
    "depletes the cell",
)
_REINTRODUCED_BIAS_SENTENCE = (
    "bias=measured_p_low: the in-cell gas is not at "
    "equilibrium-effusion conditions. Orifice intermolecular "
    "collisions cut the effusive flux below the Hertz-Knudsen "
    "molecular rate. The orifice depletes the cell"
)


def _notice_starting(notices, prefix: str):
    """A missing regime notice is an assertion failure, not StopIteration.

    The re-refuse probes wrap these helpers in pytest.raises(AssertionError).
    A bare next() lets the wiped notice escape that check.
    """
    matches = [item for item in notices if item.reason.startswith(prefix)]
    assert matches, f"notice missing: {prefix}"
    return matches[0]


def _apparatus_notice(residual):
    matches = [
        notice
        for notice in residual.notices
        if notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        and notice.authority is Authority.EXTRAPOLATED
        and notice.reason.startswith("apparatus_unverified:")
    ]
    assert matches, "apparatus notice missing"
    return matches[0]


def _explicit_low_knudsen_case():
    experiment = F.kems_experiment(
        "explicit-low-kn-exp",
        "work-1",
        kn=Decimal("0.001"),
    )
    row = F.observation(
        "explicit-low-kn-row",
        experiment.experiment_id,
        F.psat_identity("Ca"),
        Decimal("1e-4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    gates = run_validity_gates(experiment, row)
    return experiment, row, gates


def test_missing_geometry_with_missing_calibration_is_still_absent_evidence() -> None:
    experiment = F.kems_experiment(
        "missing-geometry-and-calibration", calibrated=False
    )
    check = GateCheck(
        "geometry_determinants",
        False,
        {"missing": ["calibration", "orifice_area_m2"]},
    )

    assert (
        _missing_apparatus_fact(
            check,
            experiment=experiment,
            allow_calibration=True,
            allow_missing_geometry=True,
        )
        == "geometry_determinants"
    )


def test_huang_2003_vapour_row_reaches_openimcc_with_the_stated_default(
    tmp_path,
) -> None:
    _row, residual, _result = _compile_source_row(
        tmp_path,
        "huang-furukawa-aoto-2003-sodium-iron-oxides-kems.yaml",
        "huang-furukawa-aoto-2003-sodium-iron-oxides-kems::"
        "huang2003_table1_na_partial_pressure::T=590.6:row=16:h=01aa727ed0ab",
    )

    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    # Was -6.839723889433988 dex under OpenIMCC 66ec4a3d. Na2O(l) now uses the
    # Richet, Bottinga & Tequi (1984) heat capacity; restoring only that row gives
    # -6.839724 dex. 590.6 K is far below the row's range, so this stays flagged.
    assert residual.numeric.value == Decimal("-6.84841446017966")
    notice = _apparatus_notice(residual)
    assert notice.reason.startswith(
        "apparatus_unverified:in_cell_partial_pressure_sum; original_reason="
    )
    assert notice.reason.count("original_reason=") == 1
    assert "check_detail=" in notice.reason
    assert "authority=extrapolated" in notice.reason
    assert "regime_limit=" in notice.reason
    assert "regime unverified" in notice.reason
    assert "pressure_limit_Pa=" in notice.reason
    assert _NO_CLAIMED_BIAS in notice.reason
    assert "default=engine-native input path on the unchanged row" in notice.reason
    assert (
        "; default=engine-native input path on the unchanged row; "
        "flag=regime_unverified: source claims molecular-flow Knudsen effusion; "
        "regime_default=authors' molecular-flow Knudsen claim; regime_limit="
    ) in notice.reason


def _assert_over_limit_gate(result, row) -> None:
    gates = run_validity_gates(
        result.experiments[row.experiment_id],
        row,
        point_observations=tuple(result.observations.values()),
    )
    assert gates.passed is False
    assert gates.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    pressure_check = next(
        check
        for check in gates.checks
        if check.name == "in_cell_partial_pressure_sum"
    )
    assert pressure_check.passed is False
    assert pressure_check.detail["printed_partial_pressure_sum_Pa"] == "15.12"
    assert pressure_check.detail["pressure_limit_Pa"] == "10"


def _assert_over_limit_flag(residual) -> None:
    notices = [
        item
        for item in residual.notices
        if item.kind is NoticeKind.UNVERIFIED_APPARATUS
        and item.authority is Authority.EXTRAPOLATED
        and item.reason.startswith(
            "apparatus_unverified:in_cell_partial_pressure_sum;"
        )
    ]
    assert notices, "in-cell regime notice missing"
    notice = notices[0]
    assert "regime unverified" in notice.reason
    assert "in_cell_pressure_sum_Pa=15.12" in notice.reason
    assert "pressure_limit_Pa=10" in notice.reason
    assert "authority=extrapolated" in notice.reason
    assert _CEILING_DOES_NOT_FIX_SIGN in notice.reason
    assert _NO_CLAIMED_BIAS not in notice.reason
    for forbidden in _FORBIDDEN_BIAS_SENTENCES:
        assert forbidden not in notice.reason
    assert notice.band == "free-molecular in-cell pressure sum <= 10 Pa"


def test_stolyarova_2023_vapour_row_with_over_limit_sum_is_flagged(tmp_path) -> None:
    row, residual, result = _compile_source_row(
        tmp_path,
        "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement.yaml",
        "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement::"
        "stolyarova_2023_s5_sample3_al2o_partial_pressure::T=2533:h=beeaeb1532b7",
        engine=Engine.INTERNAL_ANALYTICAL,
        predict=_stub_prediction,
    )
    _assert_over_limit_gate(result, row)
    # The supplement does not print pO2. That missing axis still refuses.
    # The over-limit cell is a flag on the refusal, not the refusal.
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_UNKNOWN
    assert "fO2_Pa" in residual.refusal.detail["fields"]
    _assert_over_limit_flag(residual)


def test_stolyarova_2023_melt_activity_with_over_limit_sum_is_flagged(tmp_path) -> None:
    row, residual, result = _compile_source_row(
        tmp_path,
        "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement.yaml",
        "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement::"
        "stolyarova_2023_s5_sample3_sro_experimental_activity::T=2533:h=f81d36a46955",
        predict=_stub_prediction,
    )
    _assert_over_limit_gate(result, row)
    # The supporting table does not state the SrO activity reference state.
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_UNKNOWN
    assert "reference_state" in residual.refusal.detail["fields"]
    _assert_over_limit_flag(residual)


def test_dropping_the_in_cell_notice_re_refuses_the_over_limit_row(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(
        score_module, "_unverified_apparatus_notices", lambda *_args, **_kwargs: ()
    )
    _row, residual, _result = _compile_source_row(
        tmp_path,
        "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement.yaml",
        "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement::"
        "stolyarova_2023_s5_sample3_al2o_partial_pressure::T=2533:h=beeaeb1532b7",
        engine=Engine.INTERNAL_ANALYTICAL,
        predict=_stub_prediction,
    )
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    with pytest.raises(AssertionError):
        _assert_over_limit_flag(residual)


def test_old_over_limit_classifier_re_refuses_the_flagged_row(
    tmp_path, monkeypatch
) -> None:
    production = score_module._missing_apparatus_fact

    def refuse_when_the_sum_is_printed(check, **kwargs):
        detail = check.detail if isinstance(check.detail, Mapping) else {}
        if (
            check.name == "in_cell_partial_pressure_sum"
            and not check.passed
            and detail.get("printed_partial_pressure_sum_Pa") is not None
        ):
            return None
        return production(check, **kwargs)

    monkeypatch.setattr(
        score_module, "_missing_apparatus_fact", refuse_when_the_sum_is_printed
    )
    _row, residual, _result = _compile_source_row(
        tmp_path,
        "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement.yaml",
        "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement::"
        "stolyarova_2023_s5_sample3_al2o_partial_pressure::T=2533:h=beeaeb1532b7",
        engine=Engine.INTERNAL_ANALYTICAL,
        predict=_stub_prediction,
    )
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    with pytest.raises(AssertionError):
        _assert_over_limit_flag(residual)


def _score_context(experiment, row) -> ScoreContext:
    return ScoreContext(
        works={"work-1": F.work("work-1")},
        experiments={experiment.experiment_id: experiment},
        observations={row.observation_id: row},
        extract_review={row.source_id: "reviewed"},
        root=ROOT,
    )


def _compile_stub(experiment, row):
    return compile_residual(
        row,
        Engine.OPENIMCC,
        context=_score_context(experiment, row),
        point_observations=(row,),
        predict=_stub_prediction,
    )


def _assert_no_bias_sign(reason: str) -> None:
    assert _CEILING_DOES_NOT_FIX_SIGN in reason
    for forbidden in _FORBIDDEN_BIAS_SENTENCES:
        assert forbidden not in reason


def _assert_published_low_kn_flag(experiment, row, gates) -> None:
    kn_check = next(check for check in gates.checks if check.name == "orifice_knudsen")
    assert not gates.passed
    assert gates.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    notices = _unverified_apparatus_notices(row, experiment, gates)
    notice = _notice_starting(notices, "apparatus_unverified:orifice_knudsen;")
    assert "regime unverified" in notice.reason
    assert (
        f"knudsen_number_orifice={kn_check.detail['knudsen_number_orifice']}"
        in notice.reason
    )
    assert (
        f"free_molecular_knudsen_min={kn_check.detail['threshold']}"
        in notice.reason
    )
    assert "authority=extrapolated" in notice.reason
    _assert_no_bias_sign(notice.reason)
    assert notice.band == (
        f"free-molecular orifice Knudsen number >= {kn_check.detail['threshold']}"
    )
    residual, _candidate = _compile_stub(experiment, row)
    assert residual.refusal is None
    assert residual.numeric is not None
    assert residual.score_eligible is False
    assert residual.status is ResidualStatus.NO_BAND
    assert gates.passed is False


def test_published_low_knudsen_number_is_flagged_without_a_bias_sign() -> None:
    experiment, row, gates = _explicit_low_knudsen_case()
    _assert_published_low_kn_flag(experiment, row, gates)


def test_re_refusing_a_published_low_knudsen_number_drops_the_flag(
    monkeypatch,
) -> None:
    experiment, row, gates = _explicit_low_knudsen_case()
    production = score_module._missing_apparatus_fact

    def refuse_published_low_kn(check, **kwargs):
        detail = check.detail if isinstance(check.detail, Mapping) else {}
        if (
            check.name == "orifice_knudsen"
            and not check.passed
            and detail.get("knudsen_number_orifice") is not None
        ):
            return None
        return production(check, **kwargs)

    monkeypatch.setattr(
        score_module, "_missing_apparatus_fact", refuse_published_low_kn
    )
    with pytest.raises(AssertionError):
        _assert_published_low_kn_flag(experiment, row, gates)
    residual, _candidate = _compile_stub(experiment, row)
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED


def _measured_pressure_to_diameter_case():
    experiment = F.kems_experiment(
        "measured-pd-exp",
        "work-1",
        kn=None,
        calibrated=True,
        orifice_area=None,
        clausing=None,
    )
    assert experiment.apparatus is not None
    experiment = replace(
        experiment,
        apparatus=replace(
            experiment.apparatus,
            geometry=ApparatusGeometry(
                orifice_diameter_m=F.located(Decimal("0.00030")),
            ),
        ),
    )
    row = F.observation(
        "measured-pd-row",
        experiment.experiment_id,
        F.psat_identity("Ca"),
        Decimal("1e-4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    row = replace(
        row,
        point_conditions={
            **(row.point_conditions or {}),
            "total_pressure_Pa": F.located(Decimal("1")),
        },
    )
    gates = run_validity_gates(experiment, row)
    return experiment, row, gates


def _assert_pressure_to_diameter_flag(experiment, row, gates) -> None:
    check = next(
        item for item in gates.checks if item.name == "orifice_pressure_to_diameter"
    )
    assert not gates.passed
    assert gates.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    assert check.passed is False
    notices = _unverified_apparatus_notices(row, experiment, gates)
    notice = _notice_starting(
        notices, "apparatus_unverified:orifice_pressure_to_diameter;"
    )
    assert "regime unverified" in notice.reason
    assert (
        f"in_cell_total_pressure_Pa={check.detail['in_cell_total_pressure_Pa']}"
        in notice.reason
    )
    assert (
        "pressure_to_diameter_Pa_per_mm="
        f"{check.detail['pressure_to_diameter_Pa_per_mm']}"
        in notice.reason
    )
    assert f"pressure_limit_Pa={check.detail['pressure_limit_Pa']}" in notice.reason
    assert "authority=extrapolated" in notice.reason
    _assert_no_bias_sign(notice.reason)
    assert notice.band == (
        f"free-molecular cell pressure <= {check.detail['pressure_limit_Pa']} Pa"
    )
    residual, _candidate = _compile_stub(experiment, row)
    assert residual.refusal is None
    assert residual.numeric is not None
    assert residual.score_eligible is False
    assert gates.passed is False


def test_measured_pressure_to_diameter_failure_is_flagged_without_a_bias_sign() -> None:
    experiment, row, gates = _measured_pressure_to_diameter_case()
    _assert_pressure_to_diameter_flag(experiment, row, gates)


def test_re_refusing_a_measured_pressure_to_diameter_failure_drops_the_flag(
    monkeypatch,
) -> None:
    experiment, row, gates = _measured_pressure_to_diameter_case()
    production = score_module._missing_apparatus_fact

    def refuse_pressure_to_diameter(check, **kwargs):
        if check.name == "orifice_pressure_to_diameter" and not check.passed:
            return None
        return production(check, **kwargs)

    monkeypatch.setattr(
        score_module, "_missing_apparatus_fact", refuse_pressure_to_diameter
    )
    with pytest.raises(AssertionError):
        _assert_pressure_to_diameter_flag(experiment, row, gates)
    residual, _candidate = _compile_stub(experiment, row)
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED


def _background_experiment(experiment_id: str, pressure: Located):
    experiment = F.kems_experiment(experiment_id, "work-1")
    return replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=pressure,
        ),
    )


def _assert_background_flag(experiment, row, gates, *, reason) -> None:
    check = next(item for item in gates.checks if item.name == "background_pressure")
    assert not gates.passed
    assert gates.reason is reason
    assert check.passed is False
    notices = _unverified_apparatus_notices(row, experiment, gates)
    notice = _notice_starting(
        notices, "apparatus_unverified:background_pressure;"
    )
    assert (
        f"printed_background_lower_Pa={check.detail['lower_bound_Pa']}"
        in notice.reason
    )
    assert (
        f"printed_background_upper_Pa={check.detail['upper_bound_Pa']}"
        in notice.reason
    )
    assert f"background_limit_Pa={check.detail['threshold_Pa']}" in notice.reason
    assert "authority=extrapolated" in notice.reason
    for forbidden in ("bias=", *_FORBIDDEN_BIAS_SENTENCES):
        assert forbidden not in notice.reason
    assert notice.band == (
        f"KEMS background pressure <= {check.detail['threshold_Pa']} Pa"
    )
    residual, _candidate = _compile_stub(experiment, row)
    assert residual.refusal is None
    assert residual.numeric is not None
    assert residual.score_eligible is False
    assert gates.passed is False


def _background_row(experiment):
    return F.observation(
        f"{experiment.experiment_id}-row",
        experiment.experiment_id,
        F.psat_identity("Ca"),
        Decimal("1e-4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )


def test_stated_high_background_is_flagged_against_its_limit() -> None:
    experiment = _background_experiment("high-bg-exp", F.located(Decimal("1")))
    row = _background_row(experiment)
    gates = run_validity_gates(experiment, row)
    _assert_background_flag(
        experiment, row, gates, reason=RefusalReason.BACKGROUND_PRESSURE_HIGH
    )


def test_straddling_background_is_flagged_against_its_limit() -> None:
    pressure = Located(
        State.of(
            Value(
                ValueKind.INTERVAL,
                interval_low=Decimal("0.001"),
                interval_high=Decimal("0.02"),
            )
        ),
        locator=F.loc(),
    )
    experiment = _background_experiment("straddle-bg-exp", pressure)
    row = _background_row(experiment)
    gates = run_validity_gates(experiment, row)
    _assert_background_flag(
        experiment,
        row,
        gates,
        reason=RefusalReason.BACKGROUND_PRESSURE_INTERVAL_STRADDLES,
    )


def test_re_refusing_a_high_background_drops_the_flag(monkeypatch) -> None:
    experiment = _background_experiment("high-bg-exp", F.located(Decimal("1")))
    row = _background_row(experiment)
    gates = run_validity_gates(experiment, row)
    production = score_module._missing_apparatus_fact

    def refuse_background(check, **kwargs):
        if check.name == "background_pressure" and not check.passed:
            return None
        return production(check, **kwargs)

    monkeypatch.setattr(score_module, "_missing_apparatus_fact", refuse_background)
    with pytest.raises(AssertionError):
        _assert_background_flag(
            experiment, row, gates, reason=RefusalReason.BACKGROUND_PRESSURE_HIGH
        )
    residual, _candidate = _compile_stub(experiment, row)
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.BACKGROUND_PRESSURE_HIGH


def test_invalid_geometry_with_low_knudsen_number_still_refuses() -> None:
    experiment = F.kems_experiment(
        "invalid-and-low-kn",
        "work-1",
        orifice_area=Decimal("-1"),
        kn=Decimal("0.001"),
        calibrated=True,
    )
    row = F.observation(
        "invalid-and-low-kn-row",
        experiment.experiment_id,
        F.psat_identity("Ca"),
        Decimal("1e-4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    gates = run_validity_gates(experiment, row)
    assert not gates.passed
    assert gates.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    assert _unverified_apparatus_notices(row, experiment, gates) == ()
    residual, _candidate = _compile_stub(experiment, row)
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    assert not any(
        notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        for notice in residual.notices
    )


def test_reintroducing_the_measured_pressure_bias_sentence_fails_the_flag(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(
        score_module,
        "_in_cell_regime_flag_clause",
        lambda _detail: _REINTRODUCED_BIAS_SENTENCE,
    )
    _row, residual, _result = _compile_source_row(
        tmp_path,
        "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement.yaml",
        "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement::"
        "stolyarova_2023_s5_sample3_al2o_partial_pressure::T=2533:h=beeaeb1532b7",
        engine=Engine.INTERNAL_ANALYTICAL,
        predict=_stub_prediction,
    )
    assert any(_REINTRODUCED_BIAS_SENTENCE in notice.reason for notice in residual.notices)
    with pytest.raises(AssertionError):
        _assert_over_limit_flag(residual)
