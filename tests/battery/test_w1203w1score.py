"""Missing apparatus evidence is flagged on vapour and melt-activity rails."""

from __future__ import annotations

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
)
from simulator.battery.identity import quantity_token
from simulator.battery.records import Execution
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


_MEASURED_P_LOW_BIAS = (
    "bias=measured_p_low: the in-cell gas is not at "
    "equilibrium-effusion conditions. Orifice intermolecular "
    "collisions cut the effusive flux below the Hertz-Knudsen "
    "molecular rate"
)
_NO_CLAIMED_BIAS = (
    "bias direction is not claimed because the in-cell pressure "
    "sum is not shown to exceed the free-molecular limit"
)


def _apparatus_notice(residual):
    return next(
        notice
        for notice in residual.notices
        if notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        and notice.authority is Authority.EXTRAPOLATED
        and notice.reason.startswith("apparatus_unverified:")
    )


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
    assert residual.numeric.value == Decimal("-6.839723889433988")
    notice = _apparatus_notice(residual)
    assert notice.reason.startswith(
        "apparatus_unverified:in_cell_partial_pressure_sum; original_reason="
    )
    assert "check_detail=" in notice.reason
    assert "authority=extrapolated" in notice.reason
    assert "regime_limit=" in notice.reason
    assert "regime unverified" in notice.reason
    assert "pressure_limit_Pa=" in notice.reason
    assert _NO_CLAIMED_BIAS in notice.reason
    assert "default=engine-native input path on the unchanged row" in notice.reason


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
    assert _MEASURED_P_LOW_BIAS in notice.reason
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


def test_published_low_knudsen_number_remains_refused_without_a_flag() -> None:
    experiment, row, gates = _explicit_low_knudsen_case()
    kn_check = next(check for check in gates.checks if check.name == "orifice_knudsen")

    assert not gates.passed
    assert gates.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    assert [check.name for check in gates.checks if not check.passed] == [
        "orifice_knudsen"
    ]
    assert Decimal(kn_check.detail["knudsen_number_orifice"]) < Decimal(
        kn_check.detail["threshold"]
    )
    assert _unverified_apparatus_notices(row, experiment, gates) == ()

    context = ScoreContext(
        works={"work-1": F.work("work-1")},
        experiments={experiment.experiment_id: experiment},
        observations={row.observation_id: row},
        extract_review={row.source_id: "reviewed"},
        root=ROOT,
    )
    residual, _candidate = compile_residual(
        row,
        Engine.OPENIMCC,
        context=context,
        point_observations=(row,),
    )

    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    assert residual.execution.state is ExecutionState.NOT_PROBED


def test_explicit_low_knudsen_invariant_kills_unconditional_missing_mutation(
    monkeypatch,
) -> None:
    experiment, row, gates = _explicit_low_knudsen_case()
    production_classifier = score_module._missing_apparatus_fact

    def classify_every_knudsen_failure_as_missing(check, **kwargs):
        if check.name == "orifice_knudsen" and not check.passed:
            return "orifice_knudsen"
        return production_classifier(check, **kwargs)

    monkeypatch.setattr(
        score_module,
        "_missing_apparatus_fact",
        classify_every_knudsen_failure_as_missing,
    )

    with pytest.raises(AssertionError):
        assert _unverified_apparatus_notices(row, experiment, gates) == ()
