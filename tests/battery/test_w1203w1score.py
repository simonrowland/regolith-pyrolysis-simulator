"""Missing apparatus evidence is flagged on vapour and melt-activity rails."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

import simulator.battery.score as score_module
from simulator.battery.enums import (
    Authority,
    Engine,
    EvidenceClass,
    ExecutionState,
    NoticeKind,
    RefusalReason,
    ResidualStatus,
)
from simulator.battery.score import (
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
DEFAULT_NOTICE_REASON = (
    "apparatus_unverified: predict_and_flag default="
    "engine-native input path on the unchanged row; no method, apparatus, "
    "or regime value is inferred; original_reason=effusion_regime_unverified"
)


def _compile_source_row(
    tmp_path,
    extract_name: str,
    observation_id: str,
    *,
    engine: Engine = Engine.OPENIMCC,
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
    )
    return row, residual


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
    experiment = F.kems_experiment("missing-geometry-and-calibration")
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
    _row, residual = _compile_source_row(
        tmp_path,
        "huang-furukawa-aoto-2003-sodium-iron-oxides-kems.yaml",
        "huang-furukawa-aoto-2003-sodium-iron-oxides-kems::"
        "huang2003_table1_na_partial_pressure::T=590.6:row=16:h=01aa727ed0ab",
    )

    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.numeric.value == Decimal("-6.839723889433988")
    notice = _apparatus_notice(residual)
    assert notice.reason == DEFAULT_NOTICE_REASON


def test_stolyarova_2023_vapour_row_reaches_internal_engine_with_the_same_flag(
    tmp_path,
) -> None:
    _row, residual = _compile_source_row(
        tmp_path,
        "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement.yaml",
        "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement::"
        "stolyarova_2023_s5_sample3_al2o_partial_pressure::T=2533:h=beeaeb1532b7",
        engine=Engine.INTERNAL_ANALYTICAL,
    )

    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.numeric.value == Decimal("-1.9076163031914763")
    assert _apparatus_notice(residual).reason == DEFAULT_NOTICE_REASON


def test_stolyarova_2023_melt_activity_reaches_engine_after_gate_flag(tmp_path) -> None:
    _row, residual = _compile_source_row(
        tmp_path,
        "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement.yaml",
        "stolyarova-vorozhtcov-lopatin-2023-sro-al2o3-kems-supplement::"
        "stolyarova_2023_s5_sample3_sro_experimental_activity::T=2533:h=f81d36a46955",
    )

    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is not RefusalReason.EFFUSION_REGIME_UNVERIFIED
    _apparatus_notice(residual)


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
