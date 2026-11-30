import hashlib
import json
import math
import shutil
import subprocess
import sys
from collections import defaultdict
from dataclasses import replace
from decimal import Decimal
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

import simulator.battery.score as score_module
from simulator.battery.engine_capability import engine_covers_quantity
from simulator.battery import redox_fields as provenance
from simulator.battery.enums import (
    AmountBasis,
    Authority,
    BenchIdentityBasis,
    Engine,
    EvidenceClass,
    FO2Channel,
    MetricOperation,
    MethodToken,
    NoticeKind,
    Phase,
    Quantity,
    QuenchState,
    Rail,
    RefusalReason,
    ResidualStatus,
    ValueKind,
)
from simulator.battery.engine_capability import engine_covers_quantity
from simulator.battery.identity import Identity, parse_valence_basis
from simulator.battery.migrate import (
    FERRIC_FRACTION_RELATION,
    Migrator,
    _BARE_LOG_BAR_NOTICE,
    SourceSelection,
    _experiment_from_plain,
    _point_condition_from_plain,
    _with_target_print,
    condition_identity_axis,
    condition_identity_value,
    convert_pressure_to_pa,
    experiment_from_plain,
    fe3_fe2_ratio_from_ferric_fraction,
    fe3_fe2_ratio_from_oxide_wt_pct,
    load_yaml,
    located_run_temperature,
    observation_from_plain,
    pressure_from_equipment,
    redox_identity_sources,
    select_declared_source,
    to_plain,
    write_outputs,
)
from simulator.battery.fo2_ladder import resolve_row_fo2
from simulator.battery.oxygen_identity import log10_fo2_to_pa
from simulator.battery.redox_fields import (
    _printed_cell, _target_cells, located_printed_cell, same_printed_cell,
)
from simulator.battery.printed_cells import PrintedCell
from simulator.battery.score import (
    ScoreContext,
    comparison_candidates,
    predict_with_engine,
    score_store,
    SCORE_ENGINE_SET,
)
from simulator.battery.records import (
    ApproxPressure, Bench, BenchIdentity, Composition, Derivation, FO2Control,
    Located, Locator, Species, State, SweepGas, Value,
)
from simulator.battery.score import headline_payload_records, residual_to_plain
from simulator.battery.waypoints import GapReason, normalized_composition, oxygen_condition
from simulator.physical_constants import BAR_PA_DECIMAL
from tests.battery import factories as F
from tests.battery.factories import migrate_one_extract


_AITHALA_REDOX_EXPERIMENTS = {
    "aithala-2026-1800-30",
    "aithala-2026-1900-30",
    "aithala-2026-2000-10",
    "aithala-2026-2000-30",
    "aithala-2026-2000-120",
    "aithala-2026-2100-30",
}


def _subset_artifact(root: Path, name: str) -> Path:
    paths = tuple((root / "data/battery/subsets").glob(f"*/{name}"))
    assert len(paths) == 1
    return paths[0]


def _sossi_aithala_redox_context():
    root = Path(__file__).resolve().parents[2]
    source_paths = (
        root / "data/literature/extracts/sossi-2020-magma-ocean-redox.yaml",
        root / "data/literature/extracts/aithala-2026-magmatic-iron-redox-to-2100c.yaml",
    )
    migrator = Migrator(root)
    for path in source_paths:
        migrator._migrate_extract(path)
    migrator.finalize()
    result = migrator.result
    observations = {
        observation_id: observation
        for observation_id, observation in result.observations.items()
        if observation.identity.quantity.is_value
        and observation.identity.quantity.value.value == "fe3_fe2_ratio"
        and (
            observation.source_id == "sossi-2020-magma-ocean-redox"
            or (
                observation.source_id
                == "aithala-2026-magmatic-iron-redox-to-2100c"
                and any(
                    part in _AITHALA_REDOX_EXPERIMENTS
                    for part in observation.experiment_id.split("::")
                )
            )
        )
    }
    assert len(observations) == 18
    origins = {
        observation_id: next(
            path.name
            for path in source_paths
            if observation_id.startswith(f"{path.stem}::")
        )
        for observation_id in observations
    }
    context = ScoreContext(
        result.works,
        result.experiments,
        observations,
        origins=origins,
        benches=result.benches,
    )
    return context, observations


def _printed_fraction_width(observation):
    uncertainty = observation.uncertainty
    if uncertainty is None:
        return None
    source_value, _shape, mapped_unit = score_module._printed_uncertainty_source(
        uncertainty,
        exact_fields=("Fe3_over_FeT", "Fe3_over_sum_Fe"),
    )
    if source_value is None:
        return None
    width = (
        (source_value[1] - source_value[0]) / Decimal(2)
        if isinstance(source_value, tuple)
        else source_value
    )
    raw_text = score_module._uncertainty_original(uncertainty)
    source_unit = score_module._uncertainty_unit(
        Quantity.FE3_FE2_RATIO,
        uncertainty,
        observation,
        mapped_unit,
        source_value,
        raw_text,
    )
    converted, converted_unit = score_module._convert_uncertainty_width(
        Quantity.FE3_FE2_RATIO,
        width,
        source_unit,
        source_observation=observation,
    )
    if converted is None or converted_unit not in {
        "fraction",
        score_module.QUANTITY_UNITS[Quantity.FE3_FE2_RATIO],
    }:
        return None
    return converted


def _printed_fraction_sigma_r(observation):
    width = _printed_fraction_width(observation)
    if width is None:
        return None
    confidence_level = (
        score_module._stated_printed_confidence_level(observation.uncertainty)
        or "not_stated"
    )
    confidence_scale = (
        Decimal(2)
        if confidence_level == "two_sigma"
        else score_module.NORMAL_95_TICKET_MULTIPLIER
        if confidence_level == "ci95"
        else Decimal(1)
    )
    return width / confidence_scale


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_openimcc_sossi_redox_scores_the_public_redox_output(monkeypatch):
    pytest.importorskip("openimcc")
    import openimcc

    context, observations = _sossi_aithala_redox_context()
    observation_id = (
        "sossi-2020-magma-ocean-redox::sossi_2020_per_f_o2_1_xanes"
    )
    observation = observations[observation_id]
    calls = []
    original_evaluate_redox = openimcc.evaluate_redox

    def capture_redox_call(*args, **kwargs):
        calls.append((args, kwargs))
        return original_evaluate_redox(*args, **kwargs)

    monkeypatch.setattr(openimcc, "evaluate_redox", capture_redox_call)
    prediction = predict_with_engine(
        Engine.OPENIMCC,
        observation,
        experiment=context.experiments[observation.experiment_id],
    )

    assert prediction.value is not None, prediction.refusal_detail
    assert prediction.refusal_reason is None
    quench = [
        notice.reason
        for notice in prediction.notices
        if notice.reason.startswith("single_melt_evidence_quench_glass")
    ]
    assert quench == [
        "single_melt_evidence_quench_glass: "
        "observation.phase: quenched peridotite glass; "
        "experiment.thermal_schedule.cooling_or_quench: "
        "Laser switched off; reported cooling rate approximately 800 °C/s"
    ]
    assert prediction.execution.call_evidence == "openimcc.evaluate_redox"
    assert prediction.authority is Authority.BRIDGE
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args[0]["Fe"] > 0.0
    assert args[0]["Mg"] > 0.0
    assert args[2] == "imposed"
    assert args[1] == float(observation.identity.temperature_K.value)
    assert float(observation.point_conditions["fO2_log"].state.value) == 0.0
    assert observation.identity.fO2_Pa.value == Decimal("100000")
    assert kwargs["lambda_imposed"] == pytest.approx(0.0, abs=1e-12)
    assert prediction.identity.fO2_Pa.value == Decimal("100000")
    assert not any(
        notice.policy is not None and notice.policy.id == "DP-010"
        for notice in prediction.notices
    )
    direct = original_evaluate_redox(*args, **kwargs)
    direct_ratio = direct.ferric_fe_mol / direct.ferrous_fe_mol
    assert abs(float(prediction.value) / direct_ratio - 1.0) <= 1e-9

    row_context = replace(
        context,
        observations={observation_id: observation},
        origins={observation_id: context.origins[observation_id]},
    )
    residuals, _ = score_store(
        row_context, engines=(Engine.OPENIMCC,), rail=Rail.REDOX
    )
    assert len(residuals) == 1
    assert residuals[0].numeric is not None
    assert residuals[0].numeric.operation is MetricOperation.DEX
    assert residuals[0].status is ResidualStatus.MISMATCH
    assert residuals[0].refusal is None
    assert not any(
        notice.reason == "uncertainty_confidence_level_assumed_1sigma"
        for notice in residuals[0].notices
    )


def test_internal_analytical_sossi_pure_oxygen_commands_one_bar(monkeypatch):
    """The Kress route commands the same 1 bar pure-O2 end member."""

    context, observations = _sossi_aithala_redox_context()
    observation = observations[
        "sossi-2020-magma-ocean-redox::sossi_2020_per_f_o2_1_xanes"
    ]
    experiment = context.experiments[observation.experiment_id]
    assert observation.identity.fO2_Pa.value == Decimal("100000")
    captured: list[float] = []
    import simulator.fe_redox as fe_redox

    original = fe_redox.kress91_split

    def capture_split(**kwargs):
        captured.append(kwargs["fO2_log"])
        return original(**kwargs)

    monkeypatch.setattr(fe_redox, "kress91_split", capture_split)
    prediction = predict_with_engine(
        Engine.INTERNAL_ANALYTICAL,
        observation,
        experiment=experiment,
    )

    assert prediction.value is not None, prediction.refusal_detail
    assert captured
    assert captured == [0.0] * len(captured)
    assert prediction.identity is not None
    assert prediction.identity.fO2_Pa is not None
    assert prediction.identity.fO2_Pa.value == Decimal("100000")
    assert not any(
        notice.policy is not None and notice.policy.id == "DP-010"
        for notice in prediction.notices
    )


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_openimcc_in_domain_redox_flags_become_prediction_notices(monkeypatch):
    pytest.importorskip("openimcc")
    import openimcc

    _context, observations = _sossi_aithala_redox_context()
    results = []
    original_evaluate_redox = openimcc.evaluate_redox

    def capture_redox_result(*args, **kwargs):
        result = original_evaluate_redox(*args, **kwargs)
        results.append(result)
        return result

    monkeypatch.setattr(openimcc, "evaluate_redox", capture_redox_result)
    total_flags = 0
    for observation_id, observation in sorted(observations.items()):
        calls_before = len(results)
        prediction = predict_with_engine(Engine.OPENIMCC, observation)

        assert prediction.value is not None, (observation_id, prediction.refusal_detail)
        assert prediction.authority is Authority.BRIDGE
        assert len(results) == calls_before + 1
        flags = tuple(results[-1].flags)
        flag_notices = tuple(
            notice
            for notice in prediction.notices
            if notice.kind is NoticeKind.ENGINE_MODEL_CAVEAT
            and notice.origin == "openimcc.evaluate_redox"
        )
        quench_notices = tuple(
            notice
            for notice in prediction.notices
            if notice.reason.startswith("single_melt_evidence_quench_glass")
        )
        assert flags
        assert tuple(notice.reason for notice in flag_notices) == flags
        if observation_id.startswith("sossi-2020-"):
            assert len(quench_notices) == 1
        else:
            assert quench_notices == ()
        assert all(
            notice.origin == "openimcc.evaluate_redox"
            and notice.affected_quantities == (Quantity.FE3_FE2_RATIO,)
            for notice in flag_notices
        )
        assert not any(
            notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
            for notice in prediction.notices
        )
        total_flags += len(flags)

    assert len(results) == 18
    assert total_flags == 166


def test_openimcc_sossi_aithala_redox_residuals_remain_bit_identical():
    """Golden pin for extracting the shared inventory and evidence helpers."""
    pytest.importorskip("openimcc")
    context, observations = _sossi_aithala_redox_context()
    residuals, _ = score_store(
        context, engines=(Engine.OPENIMCC,), rail=Rail.REDOX
    )
    from simulator.battery.migrate import _BARE_LOG_SCALE_UNKNOWN

    values = [
        residual
        for residual in residuals
        if residual.numeric is not None
    ]
    assert len(values) == 18
    # The pure-O2 end member is a printed 1 bar frame. No row in this set
    # is scale-unknown, so none carries DP-010. Eligibility stays false.
    unknown_rows = []
    grounded_rows = []
    for residual in values:
        observation = context.observations[residual.reference]
        if _scale_unknown_oxygen(observation):
            unknown_rows.append(residual)
            assert any(
                notice.policy is not None
                and notice.policy.id == "DP-010"
                and _BARE_LOG_SCALE_UNKNOWN in notice.reason
                and "printed_fO2_log=" in notice.reason
                for notice in residual.notices
            )
            assert not residual.score_eligible
            assert "not_flagged_stratum" in residual.exclusions
        else:
            grounded_rows.append(residual)
            assert not any(
                notice.policy is not None and notice.policy.id == "DP-010"
                for notice in residual.notices
            )
    assert unknown_rows == []
    assert len(grounded_rows) == 18
    # d-460 flags the unknown-frame row, and the other rows stay ineligible
    # on the same conjuncts as the internal-analytical table. An empty
    # eligible list is the pin. Requiring a score_eligible row was the
    # contradiction with that table.
    eligible = [residual for residual in values if residual.score_eligible]
    assert eligible == []
    backlog = score_module.notice_backlog(values)
    assert backlog.get(NoticeKind.ASSUMED_FO2.value, 0) == sum(
        1
        for residual in unknown_rows
        for notice in residual.notices
        if notice.kind is NoticeKind.ASSUMED_FO2
        and notice.policy is not None
        and notice.policy.id == "DP-010"
    )
    encoded = json.dumps(
        [residual_to_plain(residual) for residual in values],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    # Regenerated at OpenIMCC chemistry v4 on the final integration stack.
    assert hashlib.sha256(encoded).hexdigest() == (
        "d8fb776f58802ff84a651473d6b466a839148e3ed9ae4f0446e71b2a3f0abd8d"
    )
    for backlog in (
        score_module.notice_backlog(residuals),
        score_module.notice_backlog_payloads(
            [residual_to_plain(residual) for residual in residuals]
        ),
    ):
        assert backlog.get(NoticeKind.SOURCE_DISAGREEMENT.value, 0) == 0
        assert backlog["engine_model_caveat"] == 178
        assert backlog["admission_defaulted"] == 18
        assert backlog["total_iron_reported_as_feo"] == 18
    assert all(
        score_module.flagged_strata(residual.notices)
        == (
            ("iron-oxide-convention",)
            if observations[residual.reference].source_id
            == "aithala-2026-magmatic-iron-redox-to-2100c"
            else (
                "method_unstated",
                "iron-oxide-convention",
                "proposed-policy",
            )
        )
        for residual in residuals
    ), {
        source_id: sorted(
            {
                score_module.flagged_strata(residual.notices)
                for residual in residuals
                if observations[residual.reference].source_id == source_id
            }
        )
        for source_id in sorted(
            {observation.source_id for observation in observations.values()}
        )
    }
    assert all(
        score_module.FLAGGED_STRATUM_IRON_OXIDE_CONVENTION
        in score_module.flagged_strata(residual.notices)
        for residual in values
    )
    assert not any(residual.score_eligible for residual in residuals)


def test_openimcc_redox_without_printed_fo2_uses_dp010_ambient_air():
    """Absent printed oxygen with composition and temperature is DP-010 air."""
    pytest.importorskip("openimcc")
    _context, observations = _sossi_aithala_redox_context()
    observation = observations[
        "sossi-2020-magma-ocean-redox::sossi_2020_per_f_o2_1_xanes"
    ]
    conditions = dict(observation.point_conditions or {})
    conditions.pop("fO2_log", None)
    conditions.pop("fO2_Pa", None)
    missing_fo2 = replace(
        observation,
        point_conditions=conditions,
        identity=replace(observation.identity, fO2_Pa=None),
    )

    prediction = predict_with_engine(Engine.OPENIMCC, missing_fo2)

    assert prediction.value is not None
    assert prediction.refusal_reason is None
    assert prediction.identity is not None
    assert prediction.identity.fO2_Pa is not None
    assert prediction.identity.fO2_Pa.is_value
    assert prediction.identity.fO2_Pa.value == Decimal("21278.25")
    ambient_notice = next(
        notice
        for notice in prediction.notices
        if notice.kind is NoticeKind.FO2_DEFAULT_AMBIENT_AIR_UNPRINTED_ATMOSPHERE
    )
    assert "pO2=0.21 atm" in ambient_notice.reason
    assert "log10(fO2/bar)=-0.672064092852" in ambient_notice.reason
    assert "original_reason=fO2 unprinted" in ambient_notice.reason
    assert any(
        notice.policy is not None
        and notice.policy.id == "DP-010"
        and notice.kind is NoticeKind.FO2_DEFAULT_AMBIENT_AIR_UNPRINTED_ATMOSPHERE
        for notice in prediction.notices
    )
    selected = score_module._selected_shared_ladder_oxygen(prediction)
    assert selected is not None
    _oxygen_pa, tier, _physics_rung, route = selected
    assert tier == 4
    assert route == "dp010_ambient_air_unprinted_atmosphere"
    assert "kress_inverse" not in route


def test_unknown_scale_without_frame_or_atmosphere_keeps_dp010():
    """DP-010 stays when the log has no frame and no governing atmosphere.

    The pure-O2 end member is printed evidence. This control removes that
    frame and the experiment atmosphere, and keeps the printed zero so the
    notice stays the unknown-scale sentence rather than the absence sentence.
    """

    pytest.importorskip("openimcc")
    from simulator.battery.migrate import (
        _BARE_LOG_BAR_NOTICE,
        _BARE_LOG_SCALE_UNKNOWN,
        _bare_log_frame_decision,
        located_unknown,
    )

    context, observations = _sossi_aithala_redox_context()
    observation = observations[
        "sossi-2020-magma-ocean-redox::sossi_2020_per_f_o2_1_xanes"
    ]
    refused = _bare_log_frame_decision(
        Decimal("0.00"),
        Decimal("2173.15"),
        printed_atmospheres=(),
        total_pressure_pa=Decimal("100000"),
    )
    assert refused.state.is_unknown
    assert refused.state.reason == _BARE_LOG_SCALE_UNKNOWN
    experiment = context.experiments[observation.experiment_id]
    conditions = {
        key: value
        for key, value in experiment.conditions.items()
        if "gas" not in key.casefold() and "atmosphere" not in key.casefold()
    }
    assert conditions
    stripped = replace(
        experiment,
        conditions=conditions,
        fO2_control=None,
        ambient_pressure_evidence=None,
        pressure_environment=replace(
            experiment.pressure_environment,
            sweep_gas=located_unknown("control has no governing atmosphere"),
        ),
    )
    point_conditions = {
        key: value
        for key, value in (observation.point_conditions or {}).items()
        if "gas" not in key.casefold() and "atmosphere" not in key.casefold()
    }
    assert "fO2_log" in point_conditions
    control = replace(
        observation,
        point_conditions=point_conditions,
        notices=tuple(
            notice
            for notice in observation.notices
            if notice.kind is not NoticeKind.FO2_FRAME_FROM_PRINTED_ATMOSPHERE
            and notice.reason != _BARE_LOG_BAR_NOTICE
        ),
        identity=replace(observation.identity, fO2_Pa=refused.state),
    )

    for engine in (Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL):
        prediction = predict_with_engine(engine, control, experiment=stripped)
        assert prediction.value is not None, (engine, prediction.refusal_detail)
        assert any(
            notice.policy is not None
            and notice.policy.id == "DP-010"
            and _BARE_LOG_SCALE_UNKNOWN in notice.reason
            and "printed_fO2_log=0" in notice.reason
            for notice in prediction.notices
        ), engine


def _openimcc_row_with_mass_composition(components):
    """Sossi redox row with a replacement mass-percent composition."""

    _context, observations = _sossi_aithala_redox_context()
    observation = observations[
        "sossi-2020-magma-ocean-redox::sossi_2020_per_f_o2_1_xanes"
    ]
    printed = observation.identity.composition
    assert printed is not None and printed.is_value
    composition = Composition(
        basis=printed.value.basis,
        components=components,
        amount_basis=AmountBasis.MASS_PERCENT,
    )
    return replace(
        observation,
        identity=replace(observation.identity, composition=State.of(composition)),
    )


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_openimcc_redox_with_non_kress_iron_reaches_evaluate_redox(monkeypatch):
    """Fe3O4 is iron for OpenIMCC and not a Kress FeOt component.

    The merged helper refused ``total_iron`` from the Kress basis before
    printed fO2 and before ``evaluate_redox``. Offer 20 converts weights,
    reads printed fO2, then counts Fe atoms. OpenIMCC must not equilibrate.
    """

    row = _openimcc_row_with_mass_composition(
        (("SiO2", Decimal("90")), ("Fe3O4", Decimal("10")))
    )

    def _boom(*_args, **_kwargs):
        raise AssertionError("OpenIMCC redox must not open or equilibrate a cell")

    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.open_battery_engine",
        _boom,
    )
    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.equilibrate_cell",
        _boom,
    )
    calls = []
    try:
        import openimcc
    except ImportError:
        openimcc = None
    else:
        original_evaluate_redox = openimcc.evaluate_redox

        def capture_redox_call(*args, **kwargs):
            calls.append((args, kwargs))
            return original_evaluate_redox(*args, **kwargs)

        monkeypatch.setattr(openimcc, "evaluate_redox", capture_redox_call)

    prediction = predict_with_engine(Engine.OPENIMCC, row)

    assert prediction.refusal_detail != {
        "reason": "missing_input",
        "input": "total_iron",
    }
    if openimcc is None:
        assert prediction.refusal_reason is RefusalReason.OPENIMCC_NOT_IMPORTABLE
        return
    assert calls, prediction.refusal_detail
    args, kwargs = calls[0]
    assert args[0].get("Fe", 0.0) > 0.0
    assert args[2] == "imposed"
    assert float(row.point_conditions["fO2_log"].state.value) == 0.0
    assert kwargs["lambda_imposed"] == pytest.approx(0.0, abs=1e-12)
    assert prediction.identity.fO2_Pa.value == Decimal("100000")
    assert not any(
        notice.policy is not None and notice.policy.id == "DP-010"
        for notice in prediction.notices
    )


def test_openimcc_missing_fo2_without_kress_iron_refuses_printed_oxygen():
    """Silica with no iron cannot call OpenIMCC. Absent fO2 is not that refusal.

    d-460 supplies DP-010 when composition and temperature exist. The engine
    ladder resolves before OpenIMCC refuses for missing total iron. The refusal
    is for total iron after the shared ladder names oxygen.
    """

    row = _openimcc_row_with_mass_composition((("SiO2", Decimal("100")),))
    conditions = dict(row.point_conditions or {})
    conditions.pop("fO2_log", None)
    conditions.pop("fO2_Pa", None)
    missing_fo2 = replace(
        row,
        point_conditions=conditions,
        identity=replace(row.identity, fO2_Pa=None),
    )

    prediction = predict_with_engine(Engine.OPENIMCC, missing_fo2)

    assert prediction.value is None
    assert prediction.refusal_reason is RefusalReason.IDENTITY_INCOMPLETE
    assert prediction.refusal_detail == {
        "reason": "missing_input",
        "input": "total_iron",
    }
    assert prediction.coefficient_sources == ()


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_openimcc_borisov_row_follows_the_train_redox_path(monkeypatch):
    """Borisov row 4 on OpenIMCC is the train parent's produced ratio.

    ``8e1d1ef23d`` and ``5c670398e0`` record the update from
    ``1.6414352204105178`` to ``2.3552879363945403`` after the OpenIMCC
    repin and DG46 redox pack. It comes from
    ``openimcc.evaluate_redox`` on the printed mole-fraction
    composition. The row is not a mass-percent stand-in. OpenIMCC must not
    open or equilibrate a cell. The pack digest is the digest on the result
    the scorer just stamped, not a host-specific literal.
    """

    pytest.importorskip("openimcc")
    import openimcc

    row4 = _borisov_row4()

    def _boom(*_args, **_kwargs):
        raise AssertionError("OpenIMCC redox must not open or equilibrate a cell")

    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.open_battery_engine",
        _boom,
    )
    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.equilibrate_cell",
        _boom,
    )
    redox_results = []
    original_evaluate_redox = openimcc.evaluate_redox

    def capture_redox_result(*args, **kwargs):
        result = original_evaluate_redox(*args, **kwargs)
        redox_results.append(result)
        return result

    monkeypatch.setattr(openimcc, "evaluate_redox", capture_redox_result)
    prediction = predict_with_engine(Engine.OPENIMCC, row4)

    assert prediction.refusal_reason is None
    assert prediction.value == Decimal("2.3552879363945403")
    assert all(n.kind is not NoticeKind.CONDITION_EXCLUDED_AMBIGUOUS_TARGET_CELL for n in prediction.notices)
    assert prediction.unit == "dimensionless"
    assert prediction.authority is Authority.BRIDGE
    assert prediction.execution.call_evidence == "openimcc.evaluate_redox"
    assert prediction.version == "openimcc-redox"
    assert len(redox_results) == 1
    digest = redox_results[0].redox_pack_digest
    assert len(digest) == 64 and all(char in "0123456789abcdef" for char in digest)
    assert prediction.coefficient_sources == (
        f"openimcc-redox-pack:sha256:{digest}",
    )


def test_openimcc_redox_predicts_and_flags_temperature_extrapolation():
    pytest.importorskip("openimcc")
    _context, observations = _sossi_aithala_redox_context()
    observation = observations[
        "sossi-2020-magma-ocean-redox::sossi_2020_per_f_o2_1_xanes"
    ]
    low_temperature = replace(
        observation,
        identity=replace(
            observation.identity,
            temperature_K=State.of(Decimal("1600")),
        ),
    )

    prediction = predict_with_engine(Engine.OPENIMCC, low_temperature)

    assert prediction.value is not None, prediction.refusal_detail
    assert prediction.authority is Authority.EXTRAPOLATED
    notice = next(
        item
        for item in prediction.notices
        if item.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
    )
    assert notice.authority is Authority.EXTRAPOLATED
    assert "FeO(l)" in notice.reason


def test_sossi_internal_analytical_numeric_count_matches_green():
    context, observations = _sossi_aithala_redox_context()
    sossi_ids = [
        observation_id
        for observation_id, observation in observations.items()
        if observation.source_id == "sossi-2020-magma-ocean-redox"
    ]
    assert len(sossi_ids) == 12
    sossi_context = replace(
        context,
        observations={key: observations[key] for key in sossi_ids},
        origins={key: context.origins[key] for key in sossi_ids},
    )
    residuals, _ = score_store(
        sossi_context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        rail=Rail.REDOX,
    )
    assert len(residuals) == 12
    assert all(residual.numeric is not None for residual in residuals)
    assert all(
        residual.status is not ResidualStatus.REFUSED for residual in residuals
    )


def test_internal_analytical_sossi_aithala_redox_payload_pin():
    context, observations = _sossi_aithala_redox_context()
    residuals, _ = score_store(
        context, engines=(Engine.INTERNAL_ANALYTICAL,), rail=Rail.REDOX
    )
    sossi_sd_ids = {
        observation_id
        for observation_id, observation in observations.items()
        if observation.source_id == "sossi-2020-magma-ocean-redox"
        and isinstance(observation.uncertainty.verbatim, dict)
        and "confidence_level" not in observation.uncertainty.verbatim
    }
    assert len(sossi_sd_ids) == 11
    sossi_sd_residuals = [
        residual for residual in residuals if residual.reference in sossi_sd_ids
    ]
    assert len(sossi_sd_residuals) == 11
    expected_statuses = {
        "aithala_2026_1800_30_xanes": ResidualStatus.MATCH,
        "aithala_2026_1900_30_xanes": ResidualStatus.MISMATCH,
        "aithala_2026_2000_10_xanes": ResidualStatus.MISMATCH,
        "aithala_2026_2000_120_xanes": ResidualStatus.MISMATCH,
        "aithala_2026_2000_30_xanes": ResidualStatus.MISMATCH,
        "aithala_2026_2100_30_xanes": ResidualStatus.MISMATCH,
        "sossi_2020_per_f_o2_1_xanes": ResidualStatus.MISMATCH,
        "sossi_2020_per_f_o2_2_xanes": ResidualStatus.MISMATCH,
        "sossi_2020_per_f_o2_3_xanes": ResidualStatus.MISMATCH,
        "sossi_2020_per_f_o2_6_xanes": ResidualStatus.MISMATCH,
        "sossi_2020_per_f_o2_7_xanes": ResidualStatus.MISMATCH,
        "sossi_2020_per_f_o2_8_xanes": ResidualStatus.MISMATCH,
        "sossi_2020_per_f_o2_9_xanes": ResidualStatus.MISMATCH,
        "sossi_2020_per_f_o2_10_xanes": ResidualStatus.MATCH,
        "sossi_2020_per_f_o2_11_xanes": ResidualStatus.MATCH,
        "sossi_2020_per_f_o2_12_xanes": ResidualStatus.MATCH,
        "sossi_2020_per_ts1_xanes": ResidualStatus.MISMATCH,
        "sossi_2020_per_ts2_xanes": ResidualStatus.MISMATCH,
    }
    assert {
        residual.reference.rsplit("::", 1)[-1]: residual.status
        for residual in residuals
    } == expected_statuses
    boundary_refusals = []
    for residual in sossi_sd_residuals:
        assert residual.numeric is not None
        observation = observations[residual.reference]
        fraction = dict(observation.derivation.parameters)[
            "original_Fe3_over_FeT"
        ].state.value
        printed_width = _printed_fraction_width(observation)
        assert printed_width is not None
        if printed_width >= fraction or printed_width >= (
            Decimal(1) - fraction
        ):
            assert residual.numeric.decision_band is None
            assert residual.status is ResidualStatus.NO_BAND
            assert residual.refusal is not None
            assert residual.refusal.detail["reason"] == "printed_uncertainty_outside_metric_domain"
            boundary_refusals.append(residual.reference)
        else:
            assert residual.refusal is None
            assert residual.numeric.decision_band is not None
            assert residual.numeric.decision_band.rule.startswith("printed_1sigma:")
        assert not any(
            notice.reason == "uncertainty_confidence_level_assumed_1sigma"
            or "two_sigma_reading_verdict=" in (notice.band or "")
            for notice in residual.notices
        )
    assert boundary_refusals == []
    unknown = []
    grounded = []
    for residual in residuals:
        observation = observations[residual.reference]
        has_default = any(
            notice.policy is not None and notice.policy.id == "DP-010"
            for notice in residual.notices
        )
        if _scale_unknown_oxygen(observation):
            unknown.append(residual)
            assert residual.numeric is not None
            assert residual.numeric.value.is_finite()
            assert has_default
            assert not residual.score_eligible
            assert "not_flagged_stratum" in residual.exclusions
        else:
            grounded.append(residual)
            assert residual.numeric is not None
            assert residual.numeric.value.is_finite()
            assert not has_default
            assert "not_flagged_stratum" in residual.exclusions
    assert unknown == []
    assert len(grounded) == 18
    backlog = score_module.notice_backlog(residuals)
    assert backlog.get(NoticeKind.ASSUMED_FO2.value, 0) == 0
    encoded = json.dumps(
        [residual_to_plain(residual) for residual in residuals],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()

    # Combined-base pin. The payload still includes t-1279's six joined-Aithala
    # FeOT notices. Quench4 adds quench_state not_stated and the glass-to-melt
    # identity compare, so the identity_equal conjunct passes. Printed
    # uncertainty with an unmapped unit is printed_uncertainty_unit_unmapped
    # and carries the source unit text.
    # b-979 / d-053: source_relation on all 18 residuals moves from
    # independent to unknown. Kress attribution stays UNKNOWN unless both
    # walks are complete.
    # d-342 retarget. At b1cb2dec4 the payload hashed to
    # 1ab48f4d30da838c5ae5a6445b3a773bee1c04738637e2693f7b2e17263d46b2
    # and the twelve Sossi rows were refused input_phase_assemblage_unstated.
    # Those twelve now score. The six Aithala rows are byte-identical.
    # t-1792 validates the ten Sossi gas-ratio rows against their printed
    # atmosphere. Nine fO2 identities match green again; fO2-10 keeps its
    # pressure. Their residual notices now carry the certified atmosphere
    # frame instead of the prior 1-bar-convention notice. The two Sossi rows
    # without gas ratios and all six Aithala rows are unchanged by t-1792.
    # d-341 (t-1646) assumes 1 sigma only where neither metadata nor printed
    # text states the level; the Sossi rows' printed SD caption keeps their
    # primary 1-sigma verdicts without the assumption/alternative notices.
    # t-1646 round 5 refused Sossi (11)/(12) because the normalized standard
    # width crossed r=0. Their original one-sigma intervals are in-domain, so
    # each now has a printed band and no refusal. Relative to round 10's
    # 0140d9de... payload, serialization changes each row's status from NO_BAND
    # to MATCH, numeric.decision_band from None to its printed-width-derived
    # ticket, and refusal from the typed ferric linearization refusal to None.
    # Those fields follow directly from the original printed interval passing
    # the domain gate; the remaining sixteen rows' statuses remain unchanged.
    # fam13 binds the six Aithala Table S-1 Fe rows to the physical SI PDF
    # (page 13, SI-7; SHA-256 ab859d250ab0d4f0b1def8c7b894f22604bb132d644d112769c8e1c27ef750fa).
    # Their printed redox values and decisions are unchanged; the serialized
    # locator changes from source_path=None to that PDF path. The row-level
    # method split also changes serialized experiment IDs. b274's DP-112
    # registry flag admits canonical-buffer notices. The combined output hash
    # below pins both metadata updates while the numeric residuals stay
    # governed by the separate scorer assertions above.
    # b274 refreshes its prior 3fc087... payload pin, and the row-specific
    # experiment IDs produce this merged metadata digest.
    assert hashlib.sha256(encoded).hexdigest() == (
        "3032738c8adb3635df9699111f9f7387277ceaff27a1105ee1244e029454b5db"
    )


def test_real_sossi_aithala_bands_propagate_fraction_uncertainty_to_dex():
    context, observations = _sossi_aithala_redox_context()
    residuals, _ = score_store(
        context, engines=(Engine.INTERNAL_ANALYTICAL,), rail=Rail.REDOX
    )
    residual_by_reference = {row.reference: row for row in residuals}
    assert set(residual_by_reference) == set(observations)
    assert len(residual_by_reference) == 18

    boundary_refusals = []
    for reference, observation in observations.items():
        derivation_parameters = dict(observation.derivation.parameters)
        fraction = derivation_parameters["original_Fe3_over_FeT"].state.value
        printed_sigma = _printed_fraction_sigma_r(observation)
        assert isinstance(fraction, Decimal)
        assert isinstance(printed_sigma, Decimal)
        residual = residual_by_reference[reference]
        assert residual.numeric is not None
        assert residual.numeric.value.is_finite()

        # Independent first-order propagation into the scorer's log10 ratio
        # metric, using only each row's recorded printed r and sigma_r.
        printed_width = _printed_fraction_width(observation)
        assert printed_width is not None
        crosses_log_domain = (
            printed_width >= fraction or printed_width >= Decimal(1) - fraction
        )
        if crosses_log_domain:
            assert residual.numeric.decision_band is None
            assert residual.status is ResidualStatus.NO_BAND
            assert residual.refusal is not None
            assert residual.refusal.detail["reason"] == "printed_uncertainty_outside_metric_domain"
            boundary_refusals.append(reference)
        else:
            assert residual.refusal is None
            assert residual.numeric.decision_band is not None
            expected_band = (
                printed_sigma
                / (Decimal(10).ln() * fraction * (Decimal(1) - fraction))
                * score_module.NORMAL_95_TICKET_MULTIPLIER
            )
            assert abs(residual.numeric.decision_band.value - expected_band) < Decimal("1e-20")

    assert boundary_refusals == []
    assert sum(row.status is ResidualStatus.NO_BAND for row in residuals) == 0
    # The owner hold defers the exact MATCH/MISMATCH split for the two rows
    # whose bands were restored; Studio must refresh the serialized payload pin.
    assert sum(
        row.status in {ResidualStatus.MATCH, ResidualStatus.MISMATCH}
        for row in residuals
    ) == 18
    aithala_1800_30 = next(
        observation_id
        for observation_id, observation in observations.items()
        if observation.source_id == "aithala-2026-magmatic-iron-redox-to-2100c"
        and "aithala-2026-1800-30" in observation.experiment_id.split("::")
    )
    assert residual_by_reference[aithala_1800_30].status is ResidualStatus.MATCH


def test_fraction_uncertainty_boundaries_cover_all_migrated_source_rows():
    root = Path(__file__).resolve().parents[2]
    extracts = root / "data/literature/extracts"
    source_paths = [
        path
        for path in sorted(extracts.glob("*.yaml"))
        if "Fe3_over_FeT" in path.read_text(encoding="utf-8")
        or "Fe3_over_sum_Fe" in path.read_text(encoding="utf-8")
    ]
    assert len(source_paths) == 11

    migrator = Migrator(root)
    for path in source_paths:
        migrator._migrate_extract(path)
    migrator.finalize()
    fraction_rows = [
        observation
        for observation in migrator.result.observations.values()
        if observation.identity.quantity.is_value
        and observation.identity.quantity.value is Quantity.FE3_FE2_RATIO
        and observation.derivation is not None
        and FERRIC_FRACTION_RELATION in (observation.derivation.relation or "")
        and observation.value.kind.value == "point"
    ]
    assert len(fraction_rows) == 168

    invalid_rows = []
    band_counts = {}
    for observation in fraction_rows:
        fraction_parameter = next(
            parameter
            for name, parameter in observation.derivation.parameters
            if name in {"original_Fe3_over_FeT", "original_Fe3_over_sum_Fe"}
        )
        fraction = fraction_parameter.state.value
        resolution = score_module._printed_uncertainty_band(
            Quantity.FE3_FE2_RATIO,
            observation.uncertainty,
            observation.value.point,
            source_observation=observation,
        )
        printed_width = _printed_fraction_width(observation)
        if resolution.band is not None:
            assert printed_width is not None
            assert printed_width < fraction
            assert printed_width < Decimal(1) - fraction
            band_counts[observation.source_id] = (
                band_counts.get(observation.source_id, 0) + 1
            )
        elif (
            resolution.refusal is not None
            and resolution.refusal.get("reason")
            == "printed_uncertainty_outside_metric_domain"
        ):
            assert printed_width is not None
            assert printed_width >= fraction or printed_width >= (
                Decimal(1) - fraction
            )
            invalid_rows.append(observation.observation_id)

    assert band_counts == {
        "aithala-2026-magmatic-iron-redox-to-2100c": 16,
        "cottrell-2009-iron-xanes": 18,
        "sossi-2020-magma-ocean-redox": 12,
    }
    assert invalid_rows == []


def _assert_kress91_citation_is_unknown(residuals, observations) -> None:
    """Kress & Carmichael remains unknown; direct rows lack full compositions.

    Kress & Carmichael 1991 is not a registered work. regolith-main is
    registering it under kc91-1022, and these source-relation pins are
    re-pinned once that work lands. The numeric predictions are the
    previous attribution split: calibration overlap versus the other
    printed sources. That split is no longer the source relation. The 31 direct
    Table 1 ratios also cannot be scored because the table omits oxides required
    by the model; the 404 supplementary rows remain numeric.
    """

    assert len(residuals) == 435
    assert all(
        residual.source_relation is score_module.SourceRelation.UNKNOWN
        for residual in residuals
    )
    assert all(not residual.score_eligible for residual in residuals)
    overlap_all: list[Decimal] = []
    held_all: list[Decimal] = []
    overlap_admitted: list[Decimal] = []
    held_admitted: list[Decimal] = []
    refused = [residual for residual in residuals if residual.numeric is None]
    assert len(refused) == 31
    assert all(
        residual.reference.rsplit("::", 1)[-1].startswith("borisov_2018_table1_")
        and residual.refusal is not None
        and residual.refusal.reason is RefusalReason.IDENTITY_INCOMPLETE
        and residual.refusal.detail
        == {"reason": "missing_input", "input": "composition"}
        and "TiO2 and P2O5" in observations[residual.reference].identity.composition.reason
        for residual in refused
    )
    for residual in residuals:
        observation = observations[residual.reference]
        overlap = score_module._kc91_calibration_source_overlap(
            observation.evidence.attribution
        )
        if residual.numeric is None:
            continue
        value = residual.numeric.value
        (overlap_all if overlap else held_all).append(value)
        if score_module._headline_payload_admits(
            residual_to_plain(residual), tier="measured"
        ):
            (overlap_admitted if overlap else held_admitted).append(value)
    assert (len(overlap_all), len(held_all)) == (223, 181)
    assert (len(overlap_admitted), len(held_admitted)) == (0, 0)
    assert Decimal(str(score_module._rms(overlap_all))).quantize(
        Decimal("0.00001")
    ) == Decimal("0.11250")
    assert Decimal(str(score_module._rms(held_all))).quantize(
        Decimal("0.00001")
    ) == Decimal("0.10885")
    assert abs(
        score_module._median(overlap_all) - Decimal("-0.034867523522288196")
    ) < Decimal("0.00001")
    assert abs(
        score_module._median(held_all) - Decimal("-0.016561640746814852")
    ) < Decimal("0.00001")


def _assert_unknown_redox_headline(records) -> None:
    """The redox headline is one UNKNOWN row, not the retired split."""

    retired = {
        "calibration_source_overlap_fit_fidelity",
        "independent_source_accuracy",
    }
    redox = [
        record
        for record in records
        if record.get("rail") == Rail.REDOX.value
        and record.get("engine") == Engine.INTERNAL_ANALYTICAL.value
    ]
    assert not any(record.get("population") in retired for record in redox)
    measured = [
        record
        for record in redox
        if record.get("tier") == "measured"
        and record.get("source_relation") == "unknown"
    ]
    assert len(measured) == 1
    row = measured[0]
    assert "population" not in row
    assert (row["n_candidates"], row["n"]) == (31, 0)
    assert row["n_refused"] == 31
    assert row["n_score_eligible"] == 0


def test_borisov_2018_rows_reach_redox_scoring_population(monkeypatch):
    root = Path(__file__).resolve().parents[2]
    extract = root / "data/literature/extracts/borisov-2018-compilation.yaml"
    source = load_yaml(extract)
    migrator = migrate_one_extract(root, extract)
    migrator.finalize()
    result = migrator.result
    source_rows = source["species"]["Fe"]["observations"]
    assert len(source_rows) == 435
    # Article Table 1 (1175b49fc) is the wet-chemical ratio itself: 31 rows,
    # no values.inference. The 404 quoted Supplementary Table 2 rows keep the
    # log10 conversion. Quoted evidence does not require derived_from.
    inferred_rows = [
        row for row in source_rows if "inference" in (row.get("values") or {})
    ]
    table1_rows = [
        row
        for row in source_rows
        if str(row.get("observation_id") or "").startswith("borisov_2018_table1_")
    ]
    assert len(table1_rows) == 31
    assert len(inferred_rows) == 404
    assert {row["observation_id"] for row in table1_rows}.isdisjoint(
        {row["observation_id"] for row in inferred_rows}
    )
    # t-1534 stored this conversion on derivation.raw_inputs for every
    # measured_reduced row. The car types the 404 supplementary rows
    # quoted_attributed, so the same conversion stays on values.inference.
    # raw_inputs is not valid on quoted evidence.
    conversion = "x = log10(Fe3+/Fe2+) -> ratio = 10^x, dimensionless; x = 0 -> 1."
    for row in table1_rows:
        assert row["values"]["evidence_class"] == "measured_direct"
        assert row["values"]["method_class"] == "measured_direct"
        assert "inference" not in row["values"]
        assert "derivation" not in row
    assert next(
        row["values"]["fe3_fe2_ratio"]
        for row in table1_rows
        if row["observation_id"] == "borisov_2018_table1_row_1"
    ) == "2.83"
    for row in inferred_rows:
        values = row["values"]
        inference = values["inference"]
        assert values["evidence_class"] == "quoted_attributed"
        assert values["method_class"] == "quoted_attributed"
        assert "derivation" not in row
        assert values["ratio_derivation"] == conversion
        assert inference["relation"] == conversion
        assert inference["inputs"] == ["log10_Fe3_over_Fe2_as_published"]
        original = inference["parameters"][0][1]
        assert original["state"]["value"] == values["log10_Fe3_over_Fe2_as_published"]
        assert original["locator"] == row["locator"]
        observation = result.observations[f"{extract.stem}::{row['observation_id']}"]
        assert observation.derivation is not None
        migrated_conversion = observation.derivation.parameters[0][1].inference
        assert migrated_conversion is not None
        assert migrated_conversion.relation == conversion

    hard_issue_details = [issue.detail for issue in result.validation.hard_issues]
    assert hard_issue_details.count("derived observation requires derived_from") == 0
    assert hard_issue_details == []
    assert result.validation.hard_issues == ()

    origins = {
        observation_id: "extracts/borisov-2018-compilation.yaml"
        for observation_id in result.observations
    }
    context = ScoreContext(
        result.works,
        result.experiments,
        result.observations,
        origins=origins,
        benches=result.benches,
    )

    assert len(comparison_candidates(context)) == 435
    rows_by_id = {row.observation_id: row for row in result.observations.values()}
    row4 = rows_by_id[f"{extract.stem}::borisov_2018_table2_row_4"]
    # t-1534 scored borisov_2018_table2_row_155 near 3.277. Spreadsheet rows
    # 155-185 are article Table 1 (31 wet-chemical ratios, printed Fe3+/Fe2+
    # for row 1 is 2.83). That id is not a second scored observation. The 404
    # numeric supplementary predictions carry the missing-pressure flag.
    assert f"{extract.stem}::borisov_2018_table2_row_155" not in rows_by_id

    # The sheet gives distinct printed values for the run oxygen and ratio
    # even though both locators identify only the row.
    assert row4.locator.table == row4.point_conditions["fO2_log"].locator.table
    assert row4.locator.record == row4.point_conditions["fO2_log"].locator.record
    prediction4 = predict_with_engine(Engine.INTERNAL_ANALYTICAL, row4)
    assert abs(prediction4.value - Decimal("1.838360613")) < Decimal("1e-9")
    assert all(n.kind is not NoticeKind.CONDITION_EXCLUDED_AMBIGUOUS_TARGET_CELL for n in prediction4.notices)
    independent_oxygen = _with_borisov_column_locators(row4)
    explicit_prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, independent_oxygen)
    assert explicit_prediction.value == prediction4.value
    printed_log = row4.point_conditions["fO2_log"].state.value
    if isinstance(printed_log, Value):
        printed_log = printed_log.point
    assert isinstance(printed_log, Decimal)
    canonical_fo2 = log10_fo2_to_pa(printed_log)
    assert prediction4.identity is not None
    assert prediction4.identity.fO2_Pa is not None
    assert explicit_prediction.identity.fO2_Pa.value == canonical_fo2
    assert explicit_prediction.identity.fO2_Pa.value == row4.identity.fO2_Pa.value
    float_reconstruction = Decimal(str(100000.0 * 10.0 ** float(printed_log)))
    if canonical_fo2 != float_reconstruction:
        assert explicit_prediction.identity.fO2_Pa.value != float_reconstruction
    table1_row1 = rows_by_id[f"{extract.stem}::borisov_2018_table1_row_1"]
    assert table1_row1.identity.composition.is_unknown
    assert "TiO2 and P2O5" in table1_row1.identity.composition.reason
    prediction_table1_row1 = predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, table1_row1
    )
    assert prediction_table1_row1.value is None
    assert (
        prediction_table1_row1.refusal_reason
        is RefusalReason.IDENTITY_INCOMPLETE
    )
    assert prediction_table1_row1.refusal_detail == {
        "reason": "missing_input",
        "input": "composition",
    }
    assert prediction4.refusal_reason is None

    glass_row = replace(
        row4,
        observation_id="borisov_2018_glass_fe3_fe2_fixture",
        identity=replace(
            row4.identity,
            species=replace(row4.identity.species, phase=Phase.GLASS),
        ),
        point_conditions={
            **(row4.point_conditions or {}),
            "quench_state": Located(
                State.of(QuenchState.ASSERTED_PRESERVED),
                locator=row4.locator or Locator(page=2),
            ),
        },
    )
    glass_context = replace(
        context,
        observations={glass_row.observation_id: glass_row},
        origins={glass_row.observation_id: extract.name},
    )
    glass_residuals, glass_candidates = score_store(
        glass_context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        rail=Rail.REDOX,
    )
    assert len(glass_residuals) == 1
    glass_residual = glass_residuals[0]
    assert glass_residual.numeric is not None
    assert glass_residual.refusal is None
    assert glass_residual.quench_state is QuenchState.ASSERTED_PRESERVED
    assert glass_residual.candidate in glass_candidates
    assert (
        glass_candidates[glass_residual.candidate].identity.species.phase.value
        is Phase.L
    )

    out_of_band_source = next(
        row for row in source_rows if float(row["values"]["T_C"]) > 1630.0
    )
    out_of_band_row = rows_by_id[
        f"{extract.stem}::{out_of_band_source['observation_id']}"
    ]
    extrapolated = predict_with_engine(Engine.INTERNAL_ANALYTICAL, out_of_band_row)
    assert extrapolated.value is not None
    assert extrapolated.authority is Authority.EXTRAPOLATED
    assert any(
        notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        and "1200,1630" in notice.reason
        for notice in extrapolated.notices
    )

    conditions_without_fo2 = dict(row4.point_conditions or {})
    conditions_without_fo2.pop("fO2_log", None)
    conditions_without_fo2.pop("fO2_Pa", None)
    missing_fo2 = replace(
        row4,
        point_conditions=conditions_without_fo2,
        identity=replace(row4.identity, fO2_Pa=None),
    )
    missing_prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, missing_fo2)
    assert missing_prediction.refusal_reason is None
    assert missing_prediction.value is not None
    assert missing_prediction.value.is_finite()
    default_notices = [
        notice
        for notice in missing_prediction.notices
        if notice.policy is not None and notice.policy.id == "DP-010"
    ]
    assert len(default_notices) == 1
    ambient_notice, = default_notices
    assert ambient_notice.kind is NoticeKind.FO2_DEFAULT_AMBIENT_AIR_UNPRINTED_ATMOSPHERE
    assert "pO2=0.21 atm" in ambient_notice.reason
    assert "original_reason=fO2 unprinted" in ambient_notice.reason
    selected = score_module._selected_shared_ladder_oxygen(missing_prediction)
    assert selected is not None
    _oxygen_pa, tier, _physics_rung, route = selected
    assert tier == 4
    assert route == "dp010_ambient_air_unprinted_atmosphere"
    assert "kress_inverse" not in route

    unsupported = predict_with_engine(Engine.MAGEMIN, row4)
    assert unsupported.value is None
    assert unsupported.refusal_reason is RefusalReason.ENGINE_DOES_NOT_REPORT_FE_REDOX

    residuals, _ = score_store(
        context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        rail=Rail.REDOX,
    )
    # Kress & Carmichael 1991 is not a registered work. regolith-main is
    # registering it under kc91-1022, and these pins are re-pinned once it lands.
    _assert_kress91_citation_is_unknown(residuals, result.observations)
    measured_rows = score_module.measured_engine_rail_records(
        [residual_to_plain(residual) for residual in residuals],
        context=context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
    )
    measured_unknown = next(
        row for row in measured_rows
        if row.get("rail") == Rail.REDOX.value
        and row.get("source_relation") == "unknown"
        and row.get("candidates")
    )
    assert "population" not in measured_unknown
    assert (measured_unknown["candidates"], measured_unknown["numeric"]) == (
        435,
        404,
    )
    # METHOD_UNSTATED/PHASE_INFERRED (ea358c0945) flag all rows; 10 also carry
    # out_of_certified_band.
    assert (
        measured_unknown["certified_numeric"],
        measured_unknown["flagged_numeric"],
    ) == (0, 404)
    assert not any(
        row.get("source_relation") == "training" and row.get("candidates")
        for row in measured_rows
    )
    assert Decimal(
        measured_unknown["metrics"][0]["all_numeric"]["rms"]
    ).quantize(Decimal("0.00001")) == Decimal("0.11088")
    assert len(residuals) == 435

    conflicting_fo2 = replace(
        independent_oxygen,
        identity=replace(independent_oxygen.identity, fO2_Pa=State.of(Decimal("1000"))),
    )
    mismatch_context = replace(
        context,
        observations={conflicting_fo2.observation_id: conflicting_fo2},
    )
    # The oxygen owner commands a positive identity fO2. The disagreement
    # has to be on the prediction identity; planting it on the row is the command.
    # Later cases reuse this observation id, so only the planted 1000 Pa is rewritten.
    original_predict = score_module.predict_with_engine

    def prediction_with_other_oxygen(engine, observation, **kwargs):
        prediction = original_predict(engine, observation, **kwargs)
        planted = (
            observation.identity.fO2_Pa
            if observation.identity is not None
            else None
        )
        if (
            planted is None
            or not planted.is_value
            or planted.value != Decimal("1000")
            or prediction.identity is None
        ):
            return prediction
        return replace(
            prediction,
            identity=replace(
                prediction.identity, fO2_Pa=State.of(Decimal("1"))
            ),
            notices=tuple(
                notice
                for notice in prediction.notices
                if notice.origin != "fo2_ladder"
            ),
        )

    monkeypatch.setattr(
        score_module, "predict_with_engine", prediction_with_other_oxygen
    )
    mismatch_residuals, _ = score_store(
        mismatch_context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        rail=Rail.REDOX,
    )
    assert len(mismatch_residuals) == 1
    assert mismatch_residuals[0].numeric is None
    assert mismatch_residuals[0].refusal is not None
    assert mismatch_residuals[0].refusal.reason is RefusalReason.IDENTITY_MISMATCH
    assert mismatch_residuals[0].refusal.detail["fields"] == ["fO2_Pa"]

    zero_ratio = replace(row4, value=Value.point_of(Decimal(0)))
    zero_context = replace(
        context,
        observations={zero_ratio.observation_id: zero_ratio},
    )
    zero_residuals, _ = score_store(
        zero_context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        rail=Rail.REDOX,
    )
    assert len(zero_residuals) == 1
    assert zero_residuals[0].numeric is None
    assert zero_residuals[0].refusal is not None
    assert zero_residuals[0].refusal.reason is RefusalReason.METRIC_DOMAIN


def test_borisov_redox_headline_is_unknown_pending_kc91_registration(tmp_path):
    root = Path(__file__).resolve().parents[2]
    extract = root / "data/literature/extracts/borisov-2018-compilation.yaml"
    migrator = migrate_one_extract(root, extract)
    migrator.finalize()
    result = migrator.result
    context = ScoreContext(
        result.works,
        result.experiments,
        result.observations,
        origins={key: extract.name for key in result.observations},
        benches=result.benches,
    )
    residuals, _ = score_store(
        context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        rail=Rail.REDOX,
    )
    # Kress & Carmichael 1991 is not a registered work. regolith-main is
    # registering it under kc91-1022, and these pins are re-pinned once it lands.
    _assert_kress91_citation_is_unknown(residuals, result.observations)
    records = headline_payload_records(
        [residual_to_plain(residual) for residual in residuals],
        engines=(Engine.INTERNAL_ANALYTICAL,),
        observations=result.observations,
        origins={key: extract.name for key in result.observations},
    )
    _assert_unknown_redox_headline(records)

    object_records = score_module.headline_records(
        residuals,
        context=context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
    )
    accumulator = score_module._ScorePayloadAccumulator(
        context, (Engine.INTERNAL_ANALYTICAL,)
    )
    for residual in residuals:
        accumulator.add(score_module.residual_to_plain(residual))
    accumulator_records = accumulator.headline_records()
    for headline in (object_records, accumulator_records):
        _assert_unknown_redox_headline(headline)

    fixture_extract = tmp_path / "data/literature/extracts" / extract.name
    fixture_extract.parent.mkdir(parents=True)
    shutil.copy2(extract, fixture_extract)
    write_outputs(result, tmp_path)
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "data"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Battery score test",
            "-c",
            "user.email=battery-score-test@example.invalid",
            "commit",
            "--quiet",
            "-m",
            "Borisov fixture store",
        ],
        check=True,
    )
    completed = subprocess.run(
        [
            sys.executable,
            str(root / "scripts" / "battery_score.py"),
            "--root",
            str(tmp_path),
            "--engines",
            Engine.INTERNAL_ANALYTICAL.value,
            "--rail",
            Rail.REDOX.value,
            "--work",
            "borisov-2018-compilation",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    summary = json.loads(
        _subset_artifact(tmp_path, "score-summary.json").read_text(encoding="utf-8")
    )
    _assert_unknown_redox_headline(summary["records"])
    report = _subset_artifact(tmp_path, "score-report.md").read_text(encoding="utf-8")
    retired = (
        "calibration_source_overlap_fit_fidelity",
        "independent_source_accuracy",
    )
    assert not any(
        population in line
        for line in report.splitlines()
        if line.startswith("| redox |")
        for population in retired
    )
    fit_row = next(
        [part.strip() for part in line.strip("|").split("|")]
        for line in report.splitlines()
        if line.startswith("| redox | internal-analytical | unknown |")
    )
    assert fit_row[2] == "unknown"
    assert fit_row[3] == "31"
    assert fit_row[5] == fit_row[6] == "0"

    measured_completed = subprocess.run(
        [
            sys.executable,
            str(root / "scripts" / "battery_score.py"),
            "--root",
            str(tmp_path),
            "--engines",
            Engine.INTERNAL_ANALYTICAL.value,
            "--rail",
            Rail.REDOX.value,
            "--work",
            "borisov-2018-compilation",
            "--measured-headline",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert measured_completed.returncode == 0, measured_completed.stdout + measured_completed.stderr
    measured_summary = json.loads(
        (tmp_path / "data/battery/score-summary.json").read_text(encoding="utf-8")
    )
    measured_unknown = next(
        row for row in measured_summary["records"]
        if row.get("rail") == Rail.REDOX.value
        and row.get("engine") == Engine.INTERNAL_ANALYTICAL.value
        and row.get("source_relation") == "unknown"
        and row.get("candidates")
    )
    assert "population" not in measured_unknown
    assert (measured_unknown["candidates"], measured_unknown["numeric"]) == (31, 0)
    assert measured_unknown["refused"] == 31
    assert (
        measured_unknown["certified_numeric"],
        measured_unknown["flagged_numeric"],
    ) == (0, 0)
    measured_report = (tmp_path / "data/battery/score-report.md").read_text(encoding="utf-8")
    assert not any(
        population in line
        for line in measured_report.splitlines()
        if line.startswith("| redox |")
        for population in (
            "calibration_source_overlap_fit_fidelity",
            "independent_source_accuracy",
        )
    )
    measured_fit = next(
        [part.strip() for part in line.strip("|").split("|")]
        for line in measured_report.splitlines()
        if line.startswith("| redox | — / — | internal-analytical | unknown |")
    )
    assert measured_fit[3] == "unknown"
    assert measured_fit[4] == "31"
    assert measured_fit[5] == measured_fit[6] == measured_fit[7] == "0"
    assert measured_fit[8] == "31"


def test_borisov_redox_headline_paths_keep_unknown_source_relation(tmp_path):
    root = Path(__file__).resolve().parents[2]
    extract = root / "data/literature/extracts/borisov-2018-compilation.yaml"
    migrator = migrate_one_extract(root, extract)
    migrator.finalize()
    result = migrator.result
    context = ScoreContext(
        result.works,
        result.experiments,
        result.observations,
        origins={key: extract.name for key in result.observations},
        benches=result.benches,
    )
    residuals, _ = score_store(
        context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        rail=Rail.REDOX,
    )
    records = headline_payload_records(
        [residual_to_plain(residual) for residual in residuals],
        engines=(Engine.INTERNAL_ANALYTICAL,),
        observations=result.observations,
        origins={key: extract.name for key in result.observations},
    )
    object_records = score_module.headline_records(
        residuals,
        context=context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
    )
    accumulator = score_module._ScorePayloadAccumulator(
        context, (Engine.INTERNAL_ANALYTICAL,)
    )
    for residual in residuals:
        accumulator.add(score_module.residual_to_plain(residual))
    accumulator_records = accumulator.headline_records()
    for headline in (records, object_records, accumulator_records):
        _assert_unknown_redox_headline(headline)

    fixture_extract = tmp_path / "data/literature/extracts" / extract.name
    fixture_extract.parent.mkdir(parents=True)
    shutil.copy2(extract, fixture_extract)
    write_outputs(result, tmp_path)
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "data"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Battery score test",
            "-c",
            "user.email=battery-score-test@example.invalid",
            "commit",
            "--quiet",
            "-m",
            "Borisov fixture store",
        ],
        check=True,
    )
    completed = subprocess.run(
        [
            sys.executable,
            str(root / "scripts" / "battery_score.py"),
            "--root",
            str(tmp_path),
            "--engines",
            Engine.INTERNAL_ANALYTICAL.value,
            "--rail",
            Rail.REDOX.value,
            "--work",
            "borisov-2018-compilation",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    summary = json.loads(
        _subset_artifact(tmp_path, "score-summary.json").read_text(encoding="utf-8")
    )
    _assert_unknown_redox_headline(summary["records"])
    assert not any(
        row.get("population") in {
            "calibration_source_overlap_fit_fidelity",
            "independent_source_accuracy",
        }
        or row.get("source_relation") == "training"
        for row in summary["records"]
    )
    report = _subset_artifact(tmp_path, "score-report.md").read_text(encoding="utf-8")
    assert "calibration_source_overlap_fit_fidelity" not in report
    assert "independent_source_accuracy" not in report
    report_rows = {
        parts[2]: parts
        for line in report.splitlines()
        if line.startswith("| redox | internal-analytical | ")
        if (parts := [part.strip() for part in line.strip("|").split("|")])
        and len(parts) == 15
    }
    assert set(report_rows) == {"unknown"}
    unknown_row = report_rows["unknown"]
    assert unknown_row[3] == "31"
    assert unknown_row[5] == unknown_row[6] == "0"

    measured_completed = subprocess.run(
        [
            sys.executable,
            str(root / "scripts" / "battery_score.py"),
            "--root",
            str(tmp_path),
            "--engines",
            Engine.INTERNAL_ANALYTICAL.value,
            "--rail",
            Rail.REDOX.value,
            "--work",
            "borisov-2018-compilation",
            "--measured-headline",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert measured_completed.returncode == 0, measured_completed.stdout + measured_completed.stderr
    measured_summary = json.loads(
        (tmp_path / "data/battery/score-summary.json").read_text(encoding="utf-8")
    )
    assert {
        row.get("population")
        for row in measured_summary["records"]
        if row.get("population")
    } == set()
    assert not any(
        row.get("population") == "calibration_source_overlap_fit_fidelity"
        or row.get("source_relation") == "training"
        for row in measured_summary["records"]
    )
    measured_redox = [
        row
        for row in measured_summary["records"]
        if row.get("rail") == Rail.REDOX.value
        and row.get("engine") == Engine.INTERNAL_ANALYTICAL.value
    ]
    assert len(measured_redox) == 1
    measured_unknown = measured_redox[0]
    assert "population" not in measured_unknown
    assert measured_unknown["source_relation"] == "unknown"
    assert measured_unknown["candidates"] == 31
    assert measured_unknown["numeric"] == 0
    assert measured_unknown["refused"] == 31
    measured_report = (tmp_path / "data/battery/score-report.md").read_text(encoding="utf-8")
    assert "calibration_source_overlap_fit_fidelity" not in measured_report
    measured_rows = [
        parts
        for line in measured_report.splitlines()
        if line.startswith("| redox |")
        if (parts := [part.strip() for part in line.strip("|").split("|")])
        and len(parts) == 15
    ]
    assert len(measured_rows) == 1
    assert measured_rows[0][3] == "unknown"
    assert measured_rows[0][4] == "31"
    assert measured_rows[0][5] == "0"
    assert measured_rows[0][8] == "31"




def test_kress91_redox_flags_oxide_outside_its_converter_domain():
    root = Path(__file__).resolve().parents[2]
    extract = root / "data/literature/extracts/borisov-2018-compilation.yaml"
    migrator = migrate_one_extract(root, extract)
    migrator.finalize()
    result = migrator.result
    row4 = result.observations[
        f"{extract.stem}::borisov_2018_table2_row_4"
    ]
    composition = row4.identity.composition.value
    changed_composition = replace(
        composition,
        components=tuple(
            (name, amount * Decimal("0.9"))
            for name, amount in composition.components
        ) + (("Cr2O3", Decimal("0.1")),),
    )
    projected_row = replace(
        row4,
        identity=replace(
            row4.identity,
            composition=State.of(changed_composition),
        ),
    )
    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, projected_row)
    notice = next(
        item
        for item in prediction.notices
        if item.kind is NoticeKind.COMPOSITION_PROJECTED
    )
    assert prediction.value is not None
    assert notice.dropped == ("Cr2O3",)
    assert notice.dropped_mass_fraction is not None
    assert notice.authority is prediction.authority is Authority.BRIDGE
    assert notice.band == "[1473.15, 1903.15] K"
    assert "Cr2O3" in notice.reason
    assert "authority=bridge" in notice.reason
    assert "certified_band=" in notice.reason


@pytest.mark.parametrize("axis", ("temperature_K", "composition", "total_pressure_Pa", "fO2_Pa"))
def test_unknown_phase_redox_still_refuses_other_identity_axis_mismatches(axis, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    extract = root / "data/literature/extracts/borisov-2018-compilation.yaml"
    migrator = migrate_one_extract(root, extract)
    migrator.finalize()
    result = migrator.result
    reference = result.observations[
        f"{extract.stem}::borisov_2018_table2_row_4"
    ]
    if axis == "total_pressure_Pa":
        reference = replace(
            reference,
            identity=replace(
                reference.identity,
                total_pressure_Pa=State.of(Decimal("101325")),
            ),
        )
    elif axis == "fO2_Pa":
        reference = replace(
            _with_borisov_column_locators(reference),
            identity=replace(
                reference.identity,
                fO2_Pa=State.of(Decimal("1000")),
            ),
        )
    context = ScoreContext(
        result.works,
        result.experiments,
        {reference.observation_id: reference},
        origins={reference.observation_id: extract.name},
        benches=result.benches,
    )
    original_predict = score_module.predict_with_engine

    def prediction_with_conflicting_axis(engine, observation, **kwargs):
        prediction = original_predict(engine, observation, **kwargs)
        if observation.observation_id != reference.observation_id:
            return prediction
        identity = prediction.identity
        if identity is None:
            return prediction
        if axis == "temperature_K":
            conflict = replace(
                identity,
                temperature_K=State.of(Decimal("1700")),
            )
        elif axis == "composition":
            source = identity.composition.value
            first, amount = source.components[0]
            conflict = replace(
                identity,
                composition=State.of(
                    replace(
                        source,
                        components=((first, amount + Decimal("0.01")), *source.components[1:]),
                    )
                ),
            )
        elif axis == "total_pressure_Pa":
            conflict = replace(
                identity, total_pressure_Pa=State.of(Decimal("200000"))
            )
        else:
            # A positive identity fO2 is the command, so the row's planted
            # 1000 Pa is not a conflict. The prediction has to disagree.
            conflict = replace(identity, fO2_Pa=State.of(Decimal("1")))
        updated = replace(prediction, identity=conflict)
        if axis == "fO2_Pa":
            updated = replace(
                updated,
                notices=tuple(
                    notice
                    for notice in updated.notices
                    if notice.origin != "fo2_ladder"
                ),
            )
        return updated

    monkeypatch.setattr(score_module, "predict_with_engine", prediction_with_conflicting_axis)
    residuals, _ = score_store(
        context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        rail=Rail.REDOX,
    )
    assert len(residuals) == 1
    assert residuals[0].numeric is None
    assert residuals[0].refusal is not None
    assert residuals[0].refusal.reason is RefusalReason.IDENTITY_MISMATCH


def test_aithala_redox_rows_score_when_printed_composition_is_joined():
    root = Path(__file__).resolve().parents[2]
    extract = root / "data/literature/extracts/aithala-2026-magmatic-iron-redox-to-2100c.yaml"
    migrator = migrate_one_extract(root, extract)
    migrator.finalize()
    result = migrator.result
    redox_rows = [
        row
        for row in result.observations.values()
        if row.identity.quantity.is_value
        and row.identity.quantity.value.value == "fe3_fe2_ratio"
    ]
    assert len(redox_rows) == 16
    projected_ids = {
        row.observation_id
        for row in redox_rows
        if row.identity.composition is not None and row.identity.composition.is_value
    }
    assert len(projected_ids) == 16
    context = ScoreContext(
        result.works,
        result.experiments,
        result.observations,
        origins={key: extract.name for key in result.observations},
        benches=result.benches,
    )
    residuals, _ = score_store(context, engines=SCORE_ENGINE_SET, rail=Rail.REDOX)
    expected_pairs = {
        (row.observation_id, engine.value)
        for row in redox_rows
        for engine in SCORE_ENGINE_SET
        if engine_covers_quantity(engine, row.identity.quantity.value)
    }
    observed_pairs = {
        (residual.key.split(":T=", 1)[0], residual.key.rsplit("::", 1)[-1])
        for residual in residuals
    }
    assert observed_pairs == expected_pairs
    callable_engines = tuple(
        engine
        for engine in SCORE_ENGINE_SET
        if engine_covers_quantity(engine, Quantity.FE3_FE2_RATIO)
    )
    assert Engine.CATALOG_EVALUATOR not in callable_engines
    assert Engine.NASA_CEA_9 in callable_engines
    assert len(residuals) == len(redox_rows) * len(callable_engines)
    assert len(residuals) == 16 * len(callable_engines)
    assert not any(
        residual.key.rsplit("::", 1)[-1] == Engine.CATALOG_EVALUATOR.value
        for residual in residuals
    )
    assert {
        residual.key.rsplit("::", 1)[-1] for residual in residuals
    } == {engine.value for engine in callable_engines}
    catalog_prediction = predict_with_engine(
        Engine.CATALOG_EVALUATOR,
        redox_rows[0],
        experiment=context.experiments[redox_rows[0].experiment_id],
    )
    # Catalog evaluator has no redox adapter, so score_store emits no row for
    # it; a direct request still receives the engine's typed refusal.
    assert catalog_prediction.value is None
    assert catalog_prediction.refusal_reason is not None
    assert catalog_prediction.refusal_reason is RefusalReason.UNSUPPORTED
    for residual in residuals:
        observation_id = residual.key.split(":T=", 1)[0]
        engine = residual.key.rsplit("::", 1)[-1]
        if observation_id in projected_ids and engine in {
            "internal-analytical",
            "openimcc",
        }:
            assert residual.numeric is not None
            assert residual.refusal is None
            assert residual.numeric.decision_band is not None
            assert residual.numeric.decision_band.rule.startswith("printed_1sigma:")
            assert any(
                notice.reason == "uncertainty_confidence_level_assumed_1sigma"
                for notice in residual.notices
            )
        elif engine in {"alphamelts", "thermoengine"}:
            # Composition is printed, so these engines attempt a ferric split.
            # The unsupported-engine refusal is the one from before that path.
            if (
                residual.refusal is not None
                and residual.refusal.reason
                is RefusalReason.ENGINE_DOES_NOT_REPORT_FE_REDOX
            ):
                assert residual.refusal.detail.get("detail") != (
                    "no fixed-T/fO2/composition ferric output without "
                    "phase-equilibrium execution"
                )
        elif engine == "catalog_evaluator":
            # Catalog evaluation has no redox row adapter; a direct call still
            # returns the quantity-level refusal checked above.
            assert residual.numeric is None
            assert residual.refusal is not None
            assert residual.refusal.reason is RefusalReason.UNSUPPORTED
        else:
            assert residual.numeric is None
            assert residual.refusal is not None
            assert (
                residual.refusal.reason
                is RefusalReason.ENGINE_DOES_NOT_REPORT_FE_REDOX
            )


def test_kress_table1_redox_rows_score_at_ambient_furnace_pressure():
    # SCHEMA.md: an ambient_pressure_evidence quote supplies 101325 Pa when
    # total pressure is otherwise missing. Kress Table 1's gas_mixing quote is
    # that evidence. The row text says the uncertainty was not printed, so the
    # score has no band and is not an unpublished-pressure refusal.
    root = Path(__file__).resolve().parents[2]
    extract = (
        root
        / "data/literature/extracts/kress-carmichael-1988-iron-oxidation-stoichiometry.yaml"
    )
    migrator = migrate_one_extract(root, extract)
    migrator.finalize()
    result = migrator.result
    hard_issue_details = [issue.detail for issue in result.validation.hard_issues]
    assert hard_issue_details.count("derived observation requires derived_from") == 0
    assert result.validation.hard_issues == ()
    redox_rows = [
        row
        for row in result.observations.values()
        if row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.FE3_FE2_RATIO
    ]
    assert len(redox_rows) == 63
    for row in redox_rows:
        assert row.identity.total_pressure_Pa.is_value
        assert row.identity.total_pressure_Pa.value == Decimal("101325")
        assert row.identity.temperature_K.is_value
        assert row.identity.composition is not None
        assert row.identity.composition.is_value
        assert row.locator is not None
        row_composition = (row.point_conditions or {}).get("composition")
        assert row_composition is not None and row_composition.state.is_value
        assert row_composition.locator is not None
        row_fugacity = (row.point_conditions or {}).get("fO2_log")
        assert row_fugacity is not None and row_fugacity.state.is_value
        assert row_fugacity.locator is not None
        ambient = [
            notice
            for notice in row.notices
            if notice.kind is NoticeKind.TOTAL_PRESSURE_AMBIENT_OPEN_FURNACE
        ]
        assert ambient
        assert all(
            notice.authority is Authority.DERIVED_FROM_APPARATUS
            and notice.band is None
            for notice in ambient
        )
    context = ScoreContext(
        result.works,
        result.experiments,
        result.observations,
        origins={key: extract.name for key in result.observations},
        benches=result.benches,
    )
    residuals, candidates = score_store(
        context, engines=(Engine.OPENIMCC,), rail=Rail.REDOX
    )
    residuals = [
        residual
        for residual in residuals
        if "kress-carmichael-1988-iron-oxidation-stoichiometry" in residual.key
    ]
    assert len(residuals) == 63
    for residual in residuals:
        reference = result.observations[residual.reference]
        printed_condition = reference.point_conditions["fO2_log"]
        assert printed_condition.state.is_value
        printed_log = Decimal(str(printed_condition.state.value))
        candidate_oxygen = candidates[residual.candidate].identity.fO2_Pa
        assert candidate_oxygen is not None and candidate_oxygen.is_value
        assert candidate_oxygen.value == log10_fo2_to_pa(printed_log)
    assert all(
        residual.refusal is None
        and residual.numeric is not None
        and residual.numeric.value.is_finite()
        and residual.numeric.decision_band is None
        and residual.status is ResidualStatus.NO_BAND
        for residual in residuals
    ), [(residual.key, residual.refusal, residual.status) for residual in residuals]


def _borisov_row4():
    root = Path(__file__).resolve().parents[2]
    extract = root / "data/literature/extracts/borisov-2018-compilation.yaml"
    migrator = migrate_one_extract(root, extract)
    migrator.finalize()
    return next(
        row
        for row in migrator.result.observations.values()
        if row.observation_id.endswith("borisov_2018_table2_row_4")
    )


def _scale_unknown_oxygen(observation) -> bool:
    from simulator.battery.migrate import _BARE_LOG_SCALE_UNKNOWN

    state = observation.identity.fO2_Pa
    return (
        state is not None
        and state.is_unknown
        and state.reason == _BARE_LOG_SCALE_UNKNOWN
    )


def _with_borisov_column_locators(row):
    oxygen = row.point_conditions["fO2_log"]
    return replace(
        row,
        locator=replace(row.locator, note="column=Fe3+/Fe2+"),
        point_conditions={**row.point_conditions, "fO2_log": replace(
            oxygen, locator=replace(oxygen.locator, note="column=log(fO2)"),
        )},
    )


def test_migration_retains_borisov_raw_log_and_temperature_prints():
    migrated = _borisov_row4()
    for row in (migrated, observation_from_plain(to_plain(migrated))):
        target, *_ = _target_cells(row)
        assert (target.value, target.unit) == ("0.271144", "log10")
        assert row.value.point == Decimal("1.867")
        temperature = row.point_conditions["temperature_K"]
        printed = _printed_cell(temperature, address_only=True)
        assert (printed.value, printed.unit, printed.address[4]) == ("1502", "C", "spreadsheet row 4")
        assert temperature.state.value == Decimal("1775.15")


@pytest.mark.parametrize("field", ("total_pressure_Pa", "oxygen_partial_pressure_Pa"))
def test_experiment_pressure_retains_printed_source_through_round_trip(field):
    payload = to_plain(F.tabulation_experiment())
    source = {
        "state": {"tag": "value", "value": {"kind": "point", "point": "40000000"}},
        "as_published": {"value": "400.00", "units": "bar"},
        "locator": {"page": 3, "table": "2", "record": "run 4", "note": "column=pressure"},
    }
    if field == "total_pressure_Pa":
        payload["pressure_environment"][field] = source
    else:
        payload["fO2_control"] = {"channel": {"tag": "value", "value": "commanded"}, field: source}
    experiment = experiment_from_plain(payload)

    for run in (experiment, experiment_from_plain(to_plain(experiment))):
        control = run.pressure_environment if field == "total_pressure_Pa" else run.fO2_control
        pressure = getattr(control, field)
        printed = _printed_cell(pressure, address_only=True)
        assert (printed.value, printed.unit) == ("400.00", "bar")
        assert printed.address[1:] == ("3", "2", None, "run 4", "pressure")
        assert pressure.state.value.point == Decimal("40000000")


def test_experiment_pressure_interval_retains_authored_syntax():
    payload = to_plain(F.tabulation_experiment())
    payload["pressure_environment"]["total_pressure_Pa"] = {
        "state": {"tag": "value", "value": {
            "kind": "interval", "interval_low": "40000000", "interval_high": "90000000",
        }},
        "as_published": {"low": "400.00", "high": "900.00", "units": "bar"},
        "as_printed": "400.00 to 900.00",
        "locator": {"page": 3, "table": "2", "record": "run 4", "note": "column=pressure"},
    }
    experiment = experiment_from_plain(payload)
    for run in (experiment, experiment_from_plain(to_plain(experiment))):
        pressure = run.pressure_environment.total_pressure_Pa
        printed = _printed_cell(pressure, address_only=True)
        assert (printed.value, printed.unit) == ("400.00 to 900.00", "bar")
        assert (pressure.state.value.interval_low, pressure.state.value.interval_high) == (
            Decimal("40000000"), Decimal("90000000"),
        )

    equipment = {"chamber_pressure": {"value": "400.00", "units": "bar"}}
    environment = pressure_from_equipment(equipment, locator=Locator(page=3, record="run 4"))
    printed = _printed_cell(environment.total_pressure_Pa, address_only=True)
    assert (printed.value, printed.unit) == ("400.00", "bar")


def test_borisov_furnace_pressure_keeps_the_printed_atmosphere():
    root = Path(__file__).resolve().parents[2]
    migrator = migrate_one_extract(root, root / "data/literature/extracts/borisov-2018-compilation.yaml")
    migrator.finalize()
    experiment = next(run for run in migrator.result.experiments.values()
                      if run.experiment_id.endswith("borisov_2018_table1_run_from_row_1"))
    for run in (experiment, experiment_from_plain(to_plain(experiment))):
        pressure = run.pressure_environment.total_pressure_Pa
        assert (pressure.locator.page, pressure.locator.published_page) == (2, 98)
        assert pressure.state.value.point == Decimal("101325")
        printed = _printed_cell(pressure)
        assert (printed.value, printed.unit, printed.address[1]) == (None, None, "2")


def test_registry_pressure_without_print_does_not_relabel_the_canonical_state():
    payload = to_plain(F.tabulation_experiment())
    for note in ("column=pressure", "Assumed one atmosphere; column=pressure",
                 "Held for 101325 seconds; column=pressure"):
        payload["pressure_environment"]["total_pressure_Pa"] = {
            "state": {"tag": "value", "value": {"kind": "point", "point": "101325"}},
            "locator": {"page": 2, "table": "1", "record": "4", "note": note},
        }
        experiment = _experiment_from_plain(payload, registry_issues=[], retain_print=True)
        for run in (experiment, experiment_from_plain(to_plain(experiment))):
            pressure = run.pressure_environment.total_pressure_Pa
            printed = _printed_cell(pressure)
            assert pressure.state.value.point == Decimal("101325")
            assert (printed.value, printed.unit, printed.address[-1]) == (None, None, "pressure")


def test_registry_pressure_preserves_existing_verified_print():
    payload = to_plain(F.tabulation_experiment())
    payload["pressure_environment"]["total_pressure_Pa"] = {
        "state": {"tag": "value", "value": {"kind": "point", "point": "40000000"}},
        "locator": {"page": 2, "table": "1", "record": "4",
                    "note": 'column=pressure; printed_cell=["400.00", "bar"]'},
    }
    experiment = _experiment_from_plain(payload, registry_issues=[], retain_print=True)
    pressure = experiment.pressure_environment.total_pressure_Pa
    printed = _printed_cell(pressure)
    assert (printed.value, printed.unit) == ("400.00", "bar")


def test_scalar_row_only_print_match_respects_units():
    address = (None, "2", "1", None, "4", None)
    assert same_printed_cell(PrintedCell(address, "400", "bar"),
                             PrintedCell(address, "400", "bars")) == "ambiguous"
    assert same_printed_cell(PrintedCell(address, "400", "bar"),
                             PrintedCell(address, "400", "MPa")) is None
    assert same_printed_cell(PrintedCell(address, "400", "Pa"),
                             PrintedCell(address, "400", "pascals")) == "ambiguous"


def test_printed_cell_table_annotation_on_one_locator_does_not_distinguish_row():
    with_table = ("source", None, "Table 1", None, "4", None)
    row_only = ("source", None, None, None, "4", None)
    assert same_printed_cell(
        PrintedCell(with_table, "400", "Pa"),
        PrintedCell(row_only, "400", "pascals"),
    ) == "ambiguous"


@pytest.mark.parametrize(("spelling", "expected"), [
    ("pascals", "1"),
    ("bars", "100000"),
    ("MPa", "1000000"),
    ("kilobar", "100000000"),
    ("kPa", "1000"),
    ("GPa", "1000000000"),
])
def test_pressure_unit_conversion_pin(spelling, expected):
    assert convert_pressure_to_pa("1", spelling)[0] == Decimal(expected)


def _without_printed_fo2(observation):
    conditions = dict(observation.point_conditions or {})
    conditions.pop("fO2_log", None)
    conditions.pop("fO2_Pa", None)
    return replace(
        observation,
        point_conditions=conditions,
        identity=replace(observation.identity, fO2_Pa=None),
    )


def _borisov_score_context(*, vacuum=False, named_valence=False):
    root = Path(__file__).resolve().parents[2]
    extract = root / "data/literature/extracts/borisov-2018-compilation.yaml"
    migrator = Migrator(root)
    migrator._migrate_extract(extract)
    migrator.finalize()
    result = migrator.result
    row = next(
        item
        for item in result.observations.values()
        if item.observation_id.endswith("borisov_2018_table1_row_4")
    )
    row = _without_printed_fo2(row)
    if vacuum:
        row = replace(
            row,
            point_conditions={
                key: value
                for key, value in (row.point_conditions or {}).items()
                if key != "total_pressure_Pa"
            },
            identity=replace(row.identity, total_pressure_Pa=None),
        )
    if named_valence:
        row = replace(
            row,
            identity=replace(
                row.identity,
                quantity=Quantity.VALENCE_RATIO,
                species=Species("Fe", Phase.L),
                valence_basis=State.of(
                    parse_valence_basis(
                        "Fe3plus_over_Fe2plus", species_formula="Fe"
                    )
                ),
            ),
        )

    experiment = result.experiments[row.experiment_id]
    bench = Bench(
        id="borisov-test-bench",
        work_id=experiment.work_id,
        identity=BenchIdentity(BenchIdentityBasis.DESCRIBED_IN_THIS_WORK),
    )
    changes = {
        "bench_id": bench.id,
        "method": State.of(MethodToken.LANGMUIR_FREE_EVAPORATION),
    }
    if vacuum:
        changes["apparatus"] = None
        changes["pressure_environment"] = replace(
            experiment.pressure_environment,
            total_pressure_Pa=F.located(
                Value.point_of(Decimal("1e-4")),
                note="printed sample pressure during vacuum run",
            ),
        )
    experiment = replace(experiment, **changes)
    observations = {row.observation_id: row}
    context = ScoreContext(
        result.works,
        {experiment.experiment_id: experiment},
        observations,
        origins={row.observation_id: extract.name},
        benches={bench.id: bench},
    )
    return context, row, experiment, bench


# 1200 °C is the inclusive IW upper bound and the inclusive Kress floor.
_IN_DOMAIN_BUFFER_K = Decimal("1473.15")
_ONE_ATM_PA = Decimal("101325")


def _eligible_oxide_composition() -> Composition:
    """Complete oxide weights. Borisov Table 1 omits TiO2 and P2O5."""

    return Composition(
        basis="oxide",
        components=(
            ("SiO2", Decimal("50")),
            ("Al2O3", Decimal("15")),
            ("FeO", Decimal("10")),
            ("Fe2O3", Decimal("5")),
            ("MgO", Decimal("10")),
            ("CaO", Decimal("10")),
        ),
        amount_basis=AmountBasis.MASS_PERCENT,
    )


def _in_domain_buffer_context(*, named_valence=False):
    """Synthetic Borisov row held at the inclusive IW upper edge.

    The source's printed temperature is not the temperature used by this
    fixture; this test supplies 1473.15 K and a located IW control. The row is
    otherwise eligible: clean oxide weights and no observation notices.
    """

    context, row, experiment, bench = _borisov_score_context(
        named_valence=named_valence
    )
    composition = _eligible_oxide_composition()
    row = replace(
        row,
        notices=(),
        point_conditions={
            "temperature_K": F.located(_IN_DOMAIN_BUFFER_K),
            "total_pressure_Pa": F.located(_ONE_ATM_PA),
        },
        identity=replace(
            row.identity,
            temperature_K=State.of(_IN_DOMAIN_BUFFER_K),
            total_pressure_Pa=State.of(_ONE_ATM_PA),
            composition=State.of(composition),
            fO2_Pa=None,
        ),
    )
    experiment = replace(
        experiment,
        fO2_control=FO2Control(
            channel=State.of(FO2Channel.BUFFER),
            buffer=F.located("IW"),
        ),
    )
    context = replace(
        context,
        experiments={experiment.experiment_id: experiment},
        observations={row.observation_id: row},
    )
    return context, row, experiment, bench


def _redox_score(context, row):
    residuals, candidates = score_store(
        context, engines=(Engine.INTERNAL_ANALYTICAL,), rail=Rail.REDOX
    )
    residual = next(item for item in residuals if item.reference == row.observation_id)
    notice = next(item for item in residual.notices if item.origin == "fo2_ladder")
    assert residual.candidate in candidates
    return residual, notice, candidates[residual.candidate]


def _command_log(candidate) -> float:
    return math.log10(float(candidate.identity.fO2_Pa.value) / 1e5)


def _assert_flagged_default(residual, context):
    others = tuple(
        notice for notice in residual.notices if notice.origin != "fo2_ladder"
    )
    assert score_module.flagged_strata(others) == ()
    assert (
        NoticeKind.FO2_DEFAULT_AMBIENT_AIR_UNPRINTED_ATMOSPHERE.value
        in score_module.flagged_strata(residual.notices)
    )
    headline = headline_payload_records(
        [residual_to_plain(residual)],
        engines=(Engine.INTERNAL_ANALYTICAL,),
        observations=context.observations,
        origins=context.origins,
    )
    measured = next(
        item
        for item in headline
        if item["tier"] == "measured" and item["rail"] == Rail.REDOX.value
    )
    assert measured["n_scored"] == 0


def _assert_buffer_control(context, row, experiment, bench, quantity):
    residual, notice, candidate = _redox_score(context, row)
    selected = oxygen_condition(experiment, bench, row).selected
    assert selected is not None
    assert selected.route == "buffer_relation"
    assert residual.numeric is not None and residual.numeric.value.is_finite()
    assert notice.affected_quantities == (quantity,)
    assert notice.kind is NoticeKind.BUFFER_CALIBRATION_NOT_PRINTED_CANONICAL_USED
    assert "route=buffer_relation" in notice.reason
    assert "canonical Frost calibration used" in notice.reason
    assert "[838.15, 1473.15] K" in notice.reason
    assert NoticeKind.OUT_OF_CERTIFIED_BAND not in {
        item.kind for item in residual.notices
    }
    assert _command_log(candidate) == pytest.approx(float(selected.value.point))
    condition = candidate.provenance["selected_oxygen_condition"]
    assert condition["route"] == "buffer_relation"
    assert condition["fo2_tier"] == 3
    assert "selected_fO2_Pa" not in condition["route"]
    assert "original_reason" not in condition["route"]
    assert "borrowed" not in condition["route"]
    return residual, candidate


def test_redox_dispatcher_uses_reachable_control_and_preserves_bench():
    context, row, experiment, bench = _in_domain_buffer_context()
    assert context.benches[experiment.bench_id] is bench
    with_bench, with_candidate = _assert_buffer_control(
        context, row, experiment, bench, Quantity.FE3_FE2_RATIO
    )

    without_bench = replace(context, benches={})
    fallback, fallback_notice, fallback_candidate = _redox_score(without_bench, row)
    assert fallback.numeric is not None and fallback.numeric.value.is_finite()
    assert fallback_notice.affected_quantities == (Quantity.FE3_FE2_RATIO,)
    assert fallback_notice.kind is NoticeKind.FO2_DEFAULT_AMBIENT_AIR_UNPRINTED_ATMOSPHERE
    assert "route=dp010_ambient_air_unprinted_atmosphere" in fallback_notice.reason
    assert "route=buffer_relation" not in fallback_notice.reason
    assert (
        fallback_candidate.provenance["selected_oxygen_condition"]["route"]
        == "dp010_ambient_air_unprinted_atmosphere"
    )
    assert fallback.numeric.value != with_bench.numeric.value
    assert _command_log(fallback_candidate) != pytest.approx(
        _command_log(with_candidate)
    )
    _assert_flagged_default(fallback, without_bench)


def test_redox_dispatcher_types_named_valence_and_vacuum_substitution():
    context, row, experiment, bench = _in_domain_buffer_context(named_valence=True)
    with_bench, with_candidate = _assert_buffer_control(
        context, row, experiment, bench, Quantity.VALENCE_RATIO
    )

    without_bench_context = replace(context, benches={})
    without_bench, fallback_notice, fallback_candidate = _redox_score(
        without_bench_context, row
    )
    assert without_bench.numeric is not None and without_bench.numeric.value.is_finite()
    assert fallback_notice.affected_quantities == (Quantity.VALENCE_RATIO,)
    assert fallback_notice.kind is NoticeKind.FO2_DEFAULT_AMBIENT_AIR_UNPRINTED_ATMOSPHERE
    assert "route=dp010_ambient_air_unprinted_atmosphere" in fallback_notice.reason
    assert "route=buffer_relation" not in fallback_notice.reason
    assert (
        fallback_candidate.provenance["selected_oxygen_condition"]["route"]
        == "dp010_ambient_air_unprinted_atmosphere"
    )
    assert without_bench.numeric.value != with_bench.numeric.value
    assert _command_log(fallback_candidate) != pytest.approx(
        _command_log(with_candidate)
    )
    _assert_flagged_default(without_bench, without_bench_context)

    vacuum_context, vacuum_row, vacuum_experiment, vacuum_bench = (
        _borisov_score_context(vacuum=True)
    )
    # Table 1 prints no complete oxide list, so the scorer refuses composition
    # before oxygen. The vacuum pressure stays on the experiment.
    vacuum_temperature = vacuum_row.identity.temperature_K
    assert vacuum_temperature is not None and vacuum_temperature.is_value
    vacuum_row = replace(
        vacuum_row,
        notices=(),
        point_conditions={"temperature_K": F.located(vacuum_temperature.value)},
        identity=replace(
            vacuum_row.identity,
            composition=State.of(_eligible_oxide_composition()),
            fO2_Pa=None,
            total_pressure_Pa=None,
        ),
    )
    vacuum_context = replace(
        vacuum_context,
        observations={vacuum_row.observation_id: vacuum_row},
    )
    vacuum_residuals, vacuum_candidates = score_store(
        vacuum_context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        rail=Rail.REDOX,
    )
    vacuum_residual = next(
        item
        for item in vacuum_residuals
        if item.reference == vacuum_row.observation_id
    )
    oxygen_notices = [
        item for item in vacuum_residual.notices if item.origin == "fo2_ladder"
    ]
    assert oxygen_notices, (
        vacuum_residual.refusal,
        [(item.origin, item.kind) for item in vacuum_residual.notices],
    )
    vacuum_notice = oxygen_notices[0]
    assert vacuum_residual.numeric is not None
    assert vacuum_residual.numeric.value.is_finite()
    assert vacuum_notice.affected_quantities == (Quantity.FE3_FE2_RATIO,)
    assert vacuum_notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
    assert vacuum_notice.authority is Authority.EXTRAPOLATED
    assert "Dalton pO2 <= Ptotal" in vacuum_notice.reason
    assert "selected_fO2_Pa=" in vacuum_notice.reason
    assert "selected_fO2_Pa=0.0001" in vacuum_notice.reason
    assert "source does not print fO2 for this run" in vacuum_notice.reason
    pressure_bar, selected_pressure, _pressure_notice, invalid = (
        score_module._resolve_score_total_pressure(
            vacuum_row.identity,
            Quantity.FE3_FE2_RATIO,
            observation=vacuum_row,
            experiment=vacuum_experiment,
            bench=vacuum_bench,
            engine=Engine.INTERNAL_ANALYTICAL,
        )
    )
    assert invalid is None
    assert pressure_bar == pytest.approx(1e-9)
    assert isinstance(selected_pressure.value, Decimal)
    assert selected_pressure.value == Decimal("0.0001")
    assert vacuum_residual.candidate in vacuum_candidates
    candidate = vacuum_candidates[vacuum_residual.candidate]
    assert candidate.identity.total_pressure_Pa.value == Decimal("0.0001")
    assert candidate.identity.fO2_Pa.value == Decimal("0.0001")
    condition = candidate.provenance["selected_oxygen_condition"]
    assert condition["route"] == "vacuum_total_pressure_upper_bound"
    assert "selected_fO2_Pa" not in condition["route"]
    assert "original_reason" not in condition["route"]
    assert "Dalton" not in condition["route"]
    assert Decimal(condition["value_Pa"]) == Decimal("0.0001")
    assert "out_of_certified_band" in score_module.flagged_strata(
        vacuum_residual.notices
    )
    vacuum_headline = headline_payload_records(
        [residual_to_plain(vacuum_residual)],
        engines=(Engine.INTERNAL_ANALYTICAL,),
        observations=vacuum_context.observations,
        origins=vacuum_context.origins,
    )
    vacuum_measured = next(
        item
        for item in vacuum_headline
        if item["tier"] == "measured" and item["rail"] == Rail.REDOX.value
    )
    assert vacuum_measured["n_scored"] == 0
    oxygen = oxygen_condition(vacuum_experiment, vacuum_bench, vacuum_row)
    assert any(
        route.route == "vacuum_total_pressure_upper_bound" for route in oxygen.routes
    )

    bound_experiment = replace(
        vacuum_experiment,
        pressure_environment=replace(
            vacuum_experiment.pressure_environment,
            total_pressure_Pa=F.located(
                Value(
                    ValueKind.BOUND,
                    bound_operator="<=",
                    bound_value=Decimal("1e-4"),
                ),
                note="printed sample pressure during vacuum run",
            ),
        ),
    )
    bound_bar, bound_pressure, _bound_notice, bound_invalid = (
        score_module._resolve_score_total_pressure(
            vacuum_row.identity,
            Quantity.FE3_FE2_RATIO,
            observation=vacuum_row,
            experiment=bound_experiment,
            bench=vacuum_bench,
            engine=Engine.INTERNAL_ANALYTICAL,
        )
    )
    assert bound_invalid is None
    assert bound_bar == pytest.approx(1.01325)
    assert bound_pressure.value == Decimal("101325")
    assert _bound_notice is not None
    assert _bound_notice.policy is not None
    assert _bound_notice.policy.id == "DP-001"
    assert "located pressure bound <= 0.0001 Pa" in _bound_notice.reason
    bound_oxygen = oxygen_condition(bound_experiment, vacuum_bench, vacuum_row)
    assert any(
        route.route == "vacuum_total_pressure_upper_bound"
        for route in bound_oxygen.routes
    )

    knudsen = replace(
        vacuum_experiment, method=State.of(MethodToken.KNUDSEN_EFFUSION)
    )
    knudsen_bar, knudsen_pressure, _knudsen_notice, knudsen_invalid = (
        score_module._resolve_score_total_pressure(
            vacuum_row.identity,
            Quantity.FE3_FE2_RATIO,
            observation=vacuum_row,
            experiment=knudsen,
            bench=vacuum_bench,
            engine=Engine.INTERNAL_ANALYTICAL,
        )
    )
    assert knudsen_invalid is None
    assert knudsen_bar is None
    assert knudsen_pressure is None
    assert _knudsen_notice is not None
    assert _knudsen_notice.policy is not None
    assert _knudsen_notice.policy.id == "DP-004"
    assert "in-cell total pressure is not available" in _knudsen_notice.reason

    gauge = replace(
        vacuum_experiment,
        pressure_environment=replace(
            vacuum_experiment.pressure_environment,
            total_pressure_Pa=F.located(
                Value(
                    ValueKind.BOUND,
                    bound_operator="<=",
                    bound_value=Decimal("101325"),
                ),
                note="upper limit of the gauge",
            ),
        ),
    )
    defaulted_bar, defaulted_pressure, _default_notice, default_invalid = (
        score_module._resolve_score_total_pressure(
            vacuum_row.identity,
            Quantity.FE3_FE2_RATIO,
            observation=vacuum_row,
            experiment=gauge,
            bench=vacuum_bench,
            engine=Engine.INTERNAL_ANALYTICAL,
        )
    )
    assert default_invalid is None
    assert defaulted_bar == pytest.approx(1.01325)
    assert defaulted_pressure.value == Decimal(101325)


def test_shared_ladder_vacuum_notice_keeps_its_route():
    """Scoring reads the typed route while prose can change independently."""

    from simulator.battery.fo2_ladder import ResolvedFo2, fo2_tier_notice

    notice = fo2_tier_notice(
        Quantity.P_PARTIAL,
        ResolvedFo2(
            -9.0,
            3,
            "vacuum_total_pressure_upper_bound",
            False,
            po2_bar=1e-9,
        ),
    )
    assert "original_reason=source does not print fO2 for this run" in notice.reason
    assert "Dalton pO2 <= Ptotal" in notice.reason
    assert "selected_fO2_Pa=0.0001" in notice.reason
    assert notice.origin == "fo2_ladder"
    assert "route=vacuum_total_pressure_upper_bound" in notice.reason
    from simulator.battery.migrate import to_plain

    assert "route" not in to_plain(notice)
    prediction = SimpleNamespace(
        engine=Engine.INTERNAL_ANALYTICAL,
        identity=Identity(
            quantity=Quantity.FE3_FE2_RATIO,
            species=Species("Fe", Phase.L),
            fO2_Pa=State.of(Decimal("0.0001")),
        ),
        notices=(
            replace(
                notice,
                reason=(
                    "wording changed; fo2_tier=3; "
                    "route=vacuum_total_pressure_upper_bound"
                ),
            ),
        ),
    )
    selected = score_module._selected_shared_ladder_oxygen(prediction)
    assert selected == (
        Decimal("0.0001"), 3, None, "vacuum_total_pressure_upper_bound"
    )


def test_vacuum_pressure_owner_is_called_once_with_printed_oxygen(monkeypatch):
    selections = []
    original_select = score_module._resolve_score_total_pressure

    def select_once(identity, quantity, **kwargs):
        selected = original_select(identity, quantity, **kwargs)
        selections.append((quantity, selected))
        return selected

    monkeypatch.setattr(score_module, "_resolve_score_total_pressure", select_once)
    _, row, experiment, bench = _in_domain_buffer_context()
    vacuum = replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=F.located(
                Value.point_of(Decimal("0.0001")),
                note="printed sample pressure during vacuum run",
            ),
        ),
    )
    row = replace(
        row,
        point_conditions={
            key: value
            for key, value in (row.point_conditions or {}).items()
            if key != "total_pressure_Pa"
        },
        identity=replace(
            row.identity,
            fO2_Pa=State.of(Decimal("0.00001")),
            total_pressure_Pa=None,
        ),
    )
    prediction = score_module.predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, row, experiment=vacuum, bench=bench
    )
    assert prediction.value is not None, prediction.refusal_detail
    assert len(selections) == 1
    assert selections[0][0] is Quantity.FE3_FE2_RATIO
    assert selections[0][1][0] == pytest.approx(1e-9)
    assert selections[0][1][1].value == Decimal("0.0001")
    assert prediction.identity.total_pressure_Pa.value == Decimal("0.0001")
    assert prediction.identity.fO2_Pa.value == Decimal("0.00001")


def test_pressure_owner_mutation_probe_rejects_stale_one_bar(monkeypatch):
    _, row, experiment, bench = _in_domain_buffer_context()
    row = replace(
        row,
        identity=replace(row.identity, total_pressure_Pa=State.of(Decimal("250000"))),
    )
    original = score_module._resolve_score_total_pressure

    def stale_one_bar(identity, quantity, **kwargs):
        _pressure_bar, _pressure_state, notice, invalid = original(
            identity, quantity, **kwargs
        )
        return 1.0, State.of(Decimal("100000")), notice, invalid

    monkeypatch.setattr(score_module, "_resolve_score_total_pressure", stale_one_bar)
    prediction = score_module.predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, row, experiment=experiment, bench=bench
    )
    assert prediction.identity.total_pressure_Pa.value == Decimal("100000")
    with pytest.raises(AssertionError):
        assert prediction.identity.total_pressure_Pa.value == Decimal("250000")


def test_redox_pressure_owner_receives_scored_quantity(monkeypatch):
    _, row, experiment, bench = _in_domain_buffer_context()
    row = replace(
        row,
        point_conditions={
            key: value
            for key, value in row.point_conditions.items()
            if key != "total_pressure_Pa"
        },
        identity=replace(row.identity, total_pressure_Pa=None),
    )
    experiment = replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=Located(State.unknown("not printed")),
        ),
    )
    calls = []
    original = score_module._resolve_score_total_pressure

    def capture(identity, quantity, **kwargs):
        calls.append(quantity)
        return original(identity, quantity, **kwargs)

    monkeypatch.setattr(score_module, "_resolve_score_total_pressure", capture)
    prediction = score_module.predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, row, experiment=experiment, bench=bench
    )
    assert prediction.value is not None, prediction.refusal_detail
    assert calls == [Quantity.FE3_FE2_RATIO]


def test_redox_pressure_quantity_mutation_probe_rejects_partial_pressure(monkeypatch):
    _, row, experiment, bench = _in_domain_buffer_context()
    row = replace(
        row,
        point_conditions={
            key: value
            for key, value in row.point_conditions.items()
            if key != "total_pressure_Pa"
        },
        identity=replace(row.identity, total_pressure_Pa=None),
    )
    experiment = replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=Located(State.unknown("not printed")),
        ),
    )
    original = score_module._resolve_score_total_pressure

    def wrong_quantity(identity, _quantity, **kwargs):
        return original(identity, Quantity.P_PARTIAL, **kwargs)

    monkeypatch.setattr(score_module, "_resolve_score_total_pressure", wrong_quantity)
    prediction = score_module.predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, row, experiment=experiment, bench=bench
    )
    with pytest.raises(AssertionError):
        assert prediction.value is not None, prediction.refusal_detail


def test_missing_pressure_uses_flagged_one_atmosphere_default():
    _, row, experiment, bench = _in_domain_buffer_context()
    row = replace(
        row,
        source_id="unattributed-pressure-control",
        point_conditions={
            key: value
            for key, value in (row.point_conditions or {}).items()
            if key != "total_pressure_Pa"
        },
        identity=replace(row.identity, total_pressure_Pa=None),
    )
    experiment = replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=Located(State.unknown("not printed")),
        ),
    )
    prediction = score_module.predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, row, experiment=experiment, bench=bench
    )
    assert prediction.value is not None, prediction.refusal_detail
    pressure_notice = next(
        notice
        for notice in prediction.notices
        if notice.policy is not None and notice.policy.id == "DP-001"
    )
    assert pressure_notice.policy.value == "101325"
    assert prediction.identity.total_pressure_Pa.value == Decimal(101325)
    plain_notices = to_plain(prediction.notices)
    assert any(
        "DP-001 default_total_pressure_Pa=101325" in notice["reason"]
        and "not printed" in notice["reason"]
        for notice in plain_notices
    )
    assert (
        NoticeKind.FO2_DEFAULT_AMBIENT_AIR_UNPRINTED_ATMOSPHERE.value
        in score_module.flagged_strata(prediction.notices)
    )


def _assert_located_pressure_bound_explains_default():
    _, row, experiment, bench = _in_domain_buffer_context()
    row = replace(
        row,
        source_id="ror-unattributed-pressure-bound",
        identity=replace(
            row.identity,
            total_pressure_Pa=None,
            fO2_Pa=State.of(Decimal(1)),
        ),
        point_conditions={
            key: value
            for key, value in (row.point_conditions or {}).items()
            if key != "total_pressure_Pa"
        },
    )
    experiment = replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=F.located(
                Value(
                    ValueKind.BOUND,
                    bound_operator=">=",
                    bound_value=Decimal("200000"),
                ),
                note="printed lower pressure bound",
            ),
        ),
    )
    prediction = score_module.predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, row, experiment=experiment, bench=bench
    )
    assert prediction.value is not None, prediction.refusal_detail
    assert prediction.identity.total_pressure_Pa.value == Decimal(101325)
    pressure_notice = next(
        notice
        for notice in prediction.notices
        if notice.policy is not None and notice.policy.id == "DP-001"
    )
    assert pressure_notice.policy.value == "101325"
    plain_notices = to_plain(prediction.notices)
    reason = next(
        notice["reason"]
        for notice in plain_notices
        if "DP-001 default_total_pressure_Pa=101325" in notice["reason"]
    )
    assert "located pressure bound >= 200000 Pa" in reason
    assert "original_reason" in reason


def test_located_pressure_bound_explains_the_standard_atmosphere_default():
    _assert_located_pressure_bound_explains_default()


def test_located_pressure_bound_reason_mutation_probe(monkeypatch):
    _assert_located_pressure_bound_explains_default()
    monkeypatch.setattr(
        score_module,
        "_score_pressure_state",
        lambda *_args, **_kwargs: State.of(Decimal(200000)),
    )
    with pytest.raises(AssertionError):
        _assert_located_pressure_bound_explains_default()


@pytest.mark.parametrize(
    ("element", "couple"),
    (("Cr", "Cr2plus_over_Cr3plus"), ("Ti", "Ti3plus_over_Ti4plus")),
)
def test_named_non_fe_valence_uses_independent_fe_ferric_evidence(
    monkeypatch, element, couple
):
    from simulator.battery.fo2_ladder import resolve_row_fo2
    from simulator.fe_redox import (
        _kress91_log10_fO2_from_fe3_over_sigma_fe as original_inverse,
    )
    from simulator.battery.waypoints import PredictionPressure

    pressure_bar_calls = []

    def capture_inverse(**kwargs):
        pressure_bar_calls.append(kwargs["pressure_bar"])
        return original_inverse(**kwargs)

    monkeypatch.setattr(
        "simulator.fe_redox._kress91_log10_fO2_from_fe3_over_sigma_fe",
        capture_inverse,
    )
    _, row, experiment, bench = _in_domain_buffer_context()
    row = replace(
        row,
        identity=replace(
            row.identity,
            quantity=Quantity.VALENCE_RATIO,
            species=Species(element, Phase.L),
            total_pressure_Pa=None,
            valence_basis=State.of(
                parse_valence_basis(
                    couple, species_formula=element
                )
            ),
        ),
        point_conditions={
            **{
                key: value
                for key, value in row.point_conditions.items()
                if key != "total_pressure_Pa"
            },
            "Fe3_over_sum_Fe": F.located(Decimal("0.2")),
        },
    )
    experiment = replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=F.located(Value.point_of(Decimal("250000"))),
        ),
    )
    pressure_bar, selected_pressure, _pressure_notice, invalid = (
        score_module._resolve_score_total_pressure(
            row.identity,
            Quantity.VALENCE_RATIO,
            observation=row,
            experiment=experiment,
            bench=bench,
            engine=Engine.INTERNAL_ANALYTICAL,
        )
    )
    assert invalid is None
    assert pressure_bar == pytest.approx(2.5)
    assert selected_pressure.value == Decimal("250000")
    selected_pressure = PredictionPressure(selected_pressure, "score_total_pressure")
    resolved = resolve_row_fo2(
        experiment,
        bench,
        row,
        quantity=Quantity.VALENCE_RATIO,
        prediction_pressure=selected_pressure,
    )
    assert resolved is not None
    assert resolved.tier == 2
    assert resolved.route.startswith("kress_inverse:")
    assert resolved.route.endswith("pressure=score_total_pressure")
    assert pressure_bar_calls == [2.5]


@pytest.mark.parametrize(
    ("element", "couple"),
    (("Cr", "Cr2plus_over_Cr3plus"), ("Ti", "Ti3plus_over_Ti4plus")),
)
def test_named_non_fe_pressure_mutation_probe_rejects_missing_tier2(
    monkeypatch, element, couple
):
    import simulator.battery.fo2_ladder as fo2_ladder

    test_named_non_fe_valence_uses_independent_fe_ferric_evidence(
        monkeypatch, element, couple
    )
    monkeypatch.setattr(fo2_ladder, "_tier2", lambda *_args, **_kwargs: None)
    with pytest.raises(AssertionError):
        test_named_non_fe_valence_uses_independent_fe_ferric_evidence(
            monkeypatch, element, couple
        )


def test_selected_pressure_prevents_notice_from_claiming_vacuum_fallback(monkeypatch):
    from simulator.fe_redox import kress91_split

    _, row, experiment, bench = _in_domain_buffer_context()
    row = replace(
        row,
        identity=replace(row.identity, total_pressure_Pa=State.of(Decimal("250000"))),
    )
    vacuum = replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=F.located(
                Value(
                    ValueKind.BOUND,
                    bound_operator="<=",
                    bound_value=Decimal("0.0001"),
                ),
                note="printed sample pressure during vacuum run",
            ),
        ),
    )
    calls = []

    def capture_split(**kwargs):
        calls.append(kwargs["pressure_bar"])
        return kress91_split(**kwargs)

    monkeypatch.setattr("simulator.fe_redox.kress91_split", capture_split)
    prediction = score_module.predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, row, experiment=vacuum, bench=bench
    )
    assert prediction.value is not None, prediction.refusal_detail
    assert calls == [2.5]
    assert prediction.identity.total_pressure_Pa.value == Decimal("250000")
    assert not any(
        "selected_pressure_Pa=0.0001" in notice.reason
        or getattr(notice, "pressure_pa", None) == Decimal("0.0001")
        for notice in prediction.notices
    )


def test_direct_prediction_uses_located_row_pressure_without_experiment(monkeypatch):
    from simulator.fe_redox import kress91_split

    _, row, _experiment, _bench = _in_domain_buffer_context()
    row = replace(
        row,
        point_conditions={
            **row.point_conditions,
            "total_pressure_Pa": F.located(Decimal("250000")),
        },
        identity=replace(
            row.identity,
            total_pressure_Pa=None,
            fO2_Pa=State.of(Decimal("10000")),
        ),
    )
    calls = []

    def capture_split(**kwargs):
        calls.append(kwargs["pressure_bar"])
        return kress91_split(**kwargs)

    monkeypatch.setattr("simulator.fe_redox.kress91_split", capture_split)
    prediction = score_module.predict_with_engine(Engine.INTERNAL_ANALYTICAL, row)
    assert prediction.value is not None, prediction.refusal_detail
    assert calls == [2.5]
    assert prediction.identity.total_pressure_Pa.value == Decimal("250000")
    assert not score_module.flagged_strata(prediction.notices)


def _patch_melts_cell(monkeypatch, cell_for):
    calls = []

    def _open(name):
        return SimpleNamespace(
            name=name,
            available=True,
            unavailable_reason=None,
            backend=object(),
            supports_intrinsic_fo2=(name == "thermoengine"),
        )

    def _cell(handle, pot, **kwargs):
        calls.append({"handle": handle, "pot": pot, **kwargs})
        return cell_for(handle)

    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.open_battery_engine",
        _open,
    )
    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.equilibrate_cell",
        _cell,
    )
    return calls


def _ok_cell(**fields):
    payload = {
        "status": "ok",
        "refusal_reason": None,
        "hostname": "test",
        "exit_code": 0,
        "exit_signal": None,
        "model_id": None,
        "notices": [],
        "authority": None,
        "certified_band": None,
        "liquid_composition_wt_pct": {},
        "fe_redox_split": {},
    }
    payload.update(fields)
    return SimpleNamespace(**payload)


def test_melts_fe_redox_uses_recorded_engine_oxide_weights(monkeypatch):
    """9 wt% FeO and 1 wt% Fe2O3 is the recorded ThermoEngine split shape.

    The battery ratio is the production oxide-weight converter. Split weights
    win over a different liquid pair and over Fe3Fet_Liq.
    """

    row4 = _borisov_row4()
    expected = fe3_fe2_ratio_from_oxide_wt_pct(Decimal("1.0"), Decimal("9.0"))
    assert expected is not None
    other_liquid = fe3_fe2_ratio_from_oxide_wt_pct(Decimal("1.0"), Decimal("100.0"))
    other_fraction = fe3_fe2_ratio_from_ferric_fraction(Decimal("0.9"))
    assert expected != other_liquid
    assert expected != other_fraction

    def cell_for(handle):
        if handle.name == "thermoengine":
            return _ok_cell(
                fe_redox_split={
                    "FeO_wt_pct": 9.0,
                    "Fe2O3_wt_pct": 1.0,
                    "Fe3Fet_Liq": 0.9,
                },
                liquid_composition_wt_pct={"FeO": 100.0, "Fe2O3": 1.0},
            )
        return _ok_cell(
            liquid_composition_wt_pct={"SiO2": 50.0, "FeO": 9.0, "Fe2O3": 1.0},
        )

    calls = _patch_melts_cell(monkeypatch, cell_for)
    _resolved_identity, printed, oxygen_notices = score_module._resolve_row_fo2(
        row4.identity,
        row4,
        None,
        {},
        Decimal(0),
        Quantity.FE3_FE2_RATIO,
    )
    assert printed is not None
    assert not any(
        item.policy is not None and item.policy.id == "DP-010" for item in oxygen_notices
    )
    assert all(
        item.reason == _BARE_LOG_BAR_NOTICE
        or item.kind is NoticeKind.FO2_FRAME_FROM_PRINTED_ATMOSPHERE
        for item in oxygen_notices
    )
    for engine in (Engine.THERMOENGINE, Engine.ALPHAMELTS):
        prediction = predict_with_engine(engine, row4, isolated=False)
        assert prediction.value == expected
        assert prediction.refusal_reason is None
        assert prediction.unit == "dimensionless"
        assert prediction.coefficient_sources == (engine.value,)
    assert len(calls) == 2
    for call in calls:
        assert call["qualification"] is False
        assert call["physical_pressure_bar"] == pytest.approx(1.01325)
        assert call["po2"].mode == "commanded"
        assert call["po2"].po2_bar == pytest.approx(10 ** float(printed))


def test_melts_fe_redox_uses_ferric_fraction_only_without_weights(monkeypatch):
    row4 = _borisov_row4()
    calls = _patch_melts_cell(
        monkeypatch,
        lambda _handle: _ok_cell(fe_redox_split={"Fe3Fet_Liq": 0.5}),
    )
    prediction = predict_with_engine(Engine.THERMOENGINE, row4, isolated=False)
    assert prediction.value == fe3_fe2_ratio_from_ferric_fraction(Decimal("0.5"))
    assert prediction.value == Decimal(1)
    assert len(calls) == 1


def test_standalone_melts_fe_redox_prediction_closes_its_engine_handle(monkeypatch):
    from simulator.diagnostic_helpers import binary_pot_battery
    from simulator.diagnostic_helpers.binary_pot_battery import EngineHandle

    row4 = _borisov_row4()
    opened = []

    class FakeBackend:
        def __init__(self):
            self.close_calls = 0

        def close(self):
            self.close_calls += 1

    def open_fake_engine(name):
        handle = EngineHandle(
            name=name,
            backend=FakeBackend(),
            available=True,
            unavailable_reason=None,
            takes_fo2=True,
            supports_intrinsic_fo2=True,
        )
        opened.append(handle)
        return handle

    monkeypatch.setattr(binary_pot_battery, "open_battery_engine", open_fake_engine)
    monkeypatch.setattr(
        binary_pot_battery,
        "equilibrate_cell",
        lambda *_args, **_kwargs: _ok_cell(
            fe_redox_split={"FeO_wt_pct": 9.0, "Fe2O3_wt_pct": 1.0}
        ),
    )

    prediction = predict_with_engine(Engine.THERMOENGINE, row4, isolated=False)

    assert prediction.value == fe3_fe2_ratio_from_oxide_wt_pct(
        Decimal("1.0"), Decimal("9.0")
    )
    assert len(opened) == 1
    assert opened[0].backend.close_calls == 1


def test_thermoengine_fe_redox_reaches_equilibrate_cell_with_cache_enabled(
    tmp_path, monkeypatch
):
    from simulator import engine_cache
    from simulator.diagnostic_helpers.binary_pot_battery import (
        EngineHandle,
        normalize_engine_settings,
    )

    monkeypatch.setenv("REGOLITH_ENGINE_CACHE", str(tmp_path / "cache.sqlite"))
    engine_cache.engine_cache_counters(reset=True)
    row4 = _borisov_row4()

    class FakeBackend:
        calls = 0

        def equilibrate(self, **_kwargs):
            self.calls += 1
            return SimpleNamespace(
                status="ok",
                diagnostics={},
                warnings=[],
                liquid_fraction=0.5,
                phase_assemblage_available=True,
                activity_coefficients={},
                vapor_pressures_Pa={},
                vapor_pressures_source={},
                liquid_composition_wt_pct={"FeO": 9.0, "Fe2O3": 1.0},
                fe_redox_split={"FeO_wt_pct": 9.0, "Fe2O3_wt_pct": 1.0},
            )

    backend = FakeBackend()
    handle = EngineHandle(
        name=Engine.THERMOENGINE.value,
        backend=backend,
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=True,
        engine_settings=normalize_engine_settings(
            Engine.THERMOENGINE.value, None
        ),
    )
    handles = {Engine.THERMOENGINE.value: handle}

    first = predict_with_engine(
        Engine.THERMOENGINE, row4, handles=handles, isolated=False
    )
    second = predict_with_engine(
        Engine.THERMOENGINE, row4, handles=handles, isolated=False
    )

    assert first.value == second.value == fe3_fe2_ratio_from_oxide_wt_pct(
        Decimal("1.0"), Decimal("9.0")
    )
    assert backend.calls == 1
    assert engine_cache.engine_cache_counters(reset=True)["thermoengine"] == {
        "hits": 1,
        "misses": 1,
        "stores": 1,
        "store_error": 0,
        "read_error": 0,
        "conflicts": 0,
    }


def test_melts_fe_redox_nonpositive_weights_do_not_fall_through(monkeypatch):
    row4 = _borisov_row4()
    _patch_melts_cell(
        monkeypatch,
        lambda _handle: _ok_cell(
            fe_redox_split={
                "FeO_wt_pct": 0.0,
                "Fe2O3_wt_pct": 1.0,
                "Fe3Fet_Liq": 0.5,
            }
        ),
    )
    prediction = predict_with_engine(Engine.THERMOENGINE, row4, isolated=False)
    assert prediction.value is None
    assert prediction.refusal_reason is RefusalReason.METRIC_DOMAIN
    assert prediction.refusal_detail == {
        "reason": "predicted_fe3_fe2_ratio_nonpositive_or_nonfinite",
    }


def test_melts_fe_redox_without_a_split_stays_refused(monkeypatch):
    row4 = _borisov_row4()
    _patch_melts_cell(monkeypatch, lambda _handle: _ok_cell())
    prediction = predict_with_engine(Engine.ALPHAMELTS, row4, isolated=False)
    assert prediction.value is None
    assert prediction.refusal_reason is RefusalReason.ENGINE_DOES_NOT_REPORT_FE_REDOX


@pytest.mark.parametrize("control", (
    "ferric", "annotated-ferric", "pressure-operand", "projected-pressure", "pressure-input",
    "oxygen-log", "projected-buffer", "projected-offset", "same-row-assay",
))
def test_internal_analytical_redox_prediction_is_independent_of_measured_target(control):
    location = Locator(page=2, record="Fe3+/Fe2+ cell")
    row = _without_printed_fo2(_borisov_row4())
    row = replace(
        # This is a synthetic target at a new locator; retaining the real
        # row's printed_target provenance would relabel the synthetic cell.
        row, locator=location, derivation=None, provenance=None,
        identity=replace(row.identity, total_pressure_Pa=State.of(Decimal("100000"))),
    )

    def predict(ratio, pressure, assay):
        candidate = replace(
            row, value=Value.point_of(ratio), point_conditions={},
        )
        if control in {"pressure-operand", "projected-pressure", "pressure-input"}:
            projected = control == "projected-pressure"
            field = "P_total_bar" if projected else "total_pressure_Pa"
            operand = Located(
                State.of(pressure / BAR_PA_DECIMAL if projected else pressure),
                Locator(page=3, record="pressure operand"),
            )
            candidate = replace(
                candidate,
                identity=replace(candidate.identity, total_pressure_Pa=(
                    State.of(pressure) if projected else None
                )),
                point_conditions={field: operand},
                derivation=Derivation(
                    "redox conversion",
                    (f"point_conditions.{field}",) if control == "pressure-input" else (),
                    () if control == "pressure-input" else ((f"original_{field}", operand),),
                    "1",
                ),
            )
        elif control in {"projected-buffer", "projected-offset"}:
            field, oxygen = (
                ("fO2_control", f"IW+{ratio}") if control == "projected-buffer"
                else ("delta_IW", ratio)
            )
            candidate = replace(
                candidate,
                identity=replace(candidate.identity, fO2_Pa=State.of(ratio)),
                point_conditions={field: Located(
                    State.of(oxygen), location,
                    Derivation("copied from target", (), (
                        ("operand", Located(State.of(ratio), location)),
                    ), "1"),
                )},
            )
        else:
            field = "fO2_log" if control == "oxygen-log" else "Fe3_over_Fe2"
            if control == "same-row-assay":
                candidate = replace(candidate, locator=replace(location, note="column=target"))
                condition_location = replace(location, note="column=assay")
                ratio = assay
            elif control == "annotated-ferric":
                candidate = replace(candidate, locator=replace(location, note="column=target"))
                condition_location = replace(location, note="transcribed; column=target")
            else:
                condition_location = location
            candidate = replace(candidate, point_conditions={
                field: Located(State.of(ratio), condition_location),
            })
        return predict_with_engine(Engine.INTERNAL_ANALYTICAL, candidate, isolated=False)

    predictions = [
        predict(Decimal("0.25"), Decimal("25000000"), Decimal("1.0")),
        predict(Decimal("1.0"), Decimal("100000000"), Decimal("0.25")),
    ]
    if control in {"pressure-operand", "projected-pressure", "pressure-input"}:
        assert [p.value for p in predictions] == [
            Decimal("1.8265268104016068"), Decimal("1.7724056001021946"),
        ]
        assert all([n.policy.id if n.policy else n.kind.value for n in p.notices] == ["DP-010"]
                   for p in predictions)
        return
    assert [p.value for p in predictions] == [Decimal("1.8449575445556925")] * 2
    for prediction in predictions:
        assert any(n.policy and n.policy.id == "DP-010" for n in prediction.notices)


def test_internal_analytical_redox_requires_target_independent_material():
    row = _borisov_row4()
    composition = Located(row.identity.composition, inference=Derivation(
        "target-derived composition", (), (
            ("operand", dict(row.derivation.parameters)["original"]),
        ), "1",
    ))
    row = replace(row, point_conditions={**row.point_conditions, "composition": composition})

    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, row, isolated=False)

    assert prediction.value is None
    assert prediction.refusal_reason is RefusalReason.IDENTITY_INCOMPLETE
    assert prediction.refusal_detail == {"reason": "missing_input", "input": "composition"}
    assert any(
        n.kind is NoticeKind.CONDITION_EXCLUDED_AMBIGUOUS_TARGET_CELL
        and n.reason == "composition: ambiguous"
        for n in prediction.notices
    )


@pytest.mark.parametrize(("target", "source", "kind"), (
    (Locator(page=2, table="2", record="4", note="column=R"),
     Locator(page=2, table="2", record="4"), NoticeKind.CONDITION_EXCLUDED_AMBIGUOUS_TARGET_CELL),
    (Locator(page=2, table="2", record="4", note="column=R"),
     Locator(page=2, record="4", note="column=R"), NoticeKind.CONDITION_EXCLUDED_TARGET_DEPENDENCY),
    (Locator(page=2, table="2", record="4", note="column=R"),
     Locator(pdf_page_index=1, table="2", note="row=4; column=R; transcribed"),
     NoticeKind.CONDITION_EXCLUDED_TARGET_DEPENDENCY),
    (Locator(table="Supplementary Table 2", record="spreadsheet row 1"),
     Locator(table="Supplementary Table 2", record="spreadsheet row 1", note="transcribed"),
     NoticeKind.CONDITION_EXCLUDED_AMBIGUOUS_TARGET_CELL),
))
@pytest.mark.parametrize("derived", (False, True), ids=("copied", "derived"))
def test_redox_excludes_copied_oxygen_across_locator_forms(target, source, kind, derived):
    row = _without_printed_fo2(_borisov_row4())
    row = replace(row, locator=target, derivation=None, identity=replace(
        row.identity, total_pressure_Pa=State.of(BAR_PA_DECIMAL),
    ))
    for value in (Decimal(".25"), Decimal("1")):
        inference = (
            Derivation("from scored value", (), (
                ("operand", Located(State.of(value), source)),
            ), "1")
            if derived else None
        )
        candidate = replace(row, value=Value.point_of(value), provenance=None, point_conditions={
            "fO2_log": Located(State.of(Decimal(".123") if derived else str(value)), source, inference),
        })
        prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, candidate, isolated=False)
        assert prediction.value == Decimal("1.8449575445556925")
        notice = next(n for n in prediction.notices if n.kind is kind)
        assert notice.reason.startswith("fO2_log:")
        assert notice.source == repr(source) and notice.destination == repr(target)


@pytest.mark.parametrize("corrected", (False, True))
def test_redox_temperature_selection_keeps_actual_run_controls(corrected):
    row = _without_printed_fo2(_borisov_row4())
    for celsius in (Decimal("1200"), Decimal("1400")):
        operand = Located(State.of(celsius), Locator(page=3, record="temperature operand"))
        conditions = {"temperature_C": operand}
        if corrected:
            conditions["T_C"] = Located(State.of(Decimal("1300")), Locator(page=4, record="run temperature"))
            conditions["temperature_K"] = Located(
                State.of(condition_identity_value("temperature_C", celsius)),
                operand.locator,
            )
        candidate = replace(
            row, point_conditions=conditions,
            identity=replace(row.identity, temperature_K=None, total_pressure_Pa=State.of(BAR_PA_DECIMAL)),
            derivation=Derivation("temperature correction", (), (("original_temperature_C", operand),), "1"),
        )
        prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, candidate, isolated=False)
        expected = {
            Decimal("1200"): ("1473.15", "7.11493348008402"),
            Decimal("1300"): ("1573.15", "4.239439070820317"),
            Decimal("1400"): ("1673.15", "2.7219025137820543"),
        }
        kelvin, ratio = expected[Decimal("1300") if corrected else celsius]
        assert prediction.identity.temperature_K == State.of(Decimal(kelvin))
        assert prediction.value == Decimal(ratio)


@pytest.mark.parametrize(("field", "temperature"), (
    ("temperature_K", "1573.15"), ("temperature_C", "1300"),
    ("T_K_as_published", "1573.15"), ("temp_C", "1300"),
), ids=("kelvin", "celsius", "printed-kelvin", "short-celsius"))
def test_redox_temperature_correction_keeps_the_experiment_run(field, temperature):
    row = _without_printed_fo2(_borisov_row4())
    original = Located(State.of(Decimal("1200")), Locator(page=3, record="original"))
    row = replace(
        row, point_conditions={"temperature_C": original},
        identity=replace(row.identity, temperature_K=State.of(Decimal("1473.15")),
                         total_pressure_Pa=State.of(BAR_PA_DECIMAL)),
        derivation=Derivation("temperature correction", (), (("original_temperature_C", original),), "1"),
    )
    experiment = replace(F.tabulation_experiment(experiment_id=row.experiment_id), conditions={
        field: Located(State.of(Decimal(temperature)), Locator(page=4, record="run")),
    })

    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, row, experiment=experiment, isolated=False)

    assert prediction.identity.temperature_K == State.of(Decimal("1573.15"))
    assert prediction.value == Decimal("4.239439070820317")
    assert any(n.kind is NoticeKind.CONDITION_EXCLUDED_ORIGINAL_RUN_MISMATCH
               for n in prediction.notices)


@pytest.mark.parametrize(("source", "suffix", "axis", "expected"), (
    ("bonnand-bruand-matzen-et-al-2020-redox-chromium-isotope-magnesiochromite",
     "bonnand_2020_A1_fe3_over_fe2::T=1573.15:row=a1:h=107fe9f30206", "composition", "0.02365511868327201"),
    ("mysen-virgo-1989-nas-redox", "mysen_virgo_1989_p003_t02_r003_c010",
     "temperature_K", "1.6341128601112949"),
), ids=("bonnand-composition", "mysen-virgo-temperature"))
def test_reading_legacy_redox_projection_preserves_independent_inputs(source, suffix, axis, expected):
    root = Path(__file__).resolve().parents[2]
    stored = load_yaml(root / f"data/literature/extracts-v2/{source}.yaml")
    raw = next(row for row in stored["observations"] if row["observation_id"] == f"{source}::{suffix}")
    row = observation_from_plain(raw)
    work_file = row.experiment_id.split("::", 1)[0].replace("/", "_")
    work = load_yaml(root / f"data/literature/works/{work_file}.yaml")
    run = experiment_from_plain(next(item for item in work["experiments"]
                                     if item["experiment_id"] == row.experiment_id))

    view, _, notices = score_module._redox_input_view(row, row.identity.quantity.value, run)

    assert getattr(view.identity, axis) == getattr(row.identity, axis)
    assert axis in view.point_conditions
    assert not any(axis in notice.dropped for notice in notices)
    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, row, experiment=run, isolated=False)
    assert prediction.value == Decimal(expected)


@pytest.mark.parametrize("run_source", ("identity", "experiment", "experiment-alias"))
def test_redox_pressure_correction_keeps_the_run_identity(run_source):
    row = _without_printed_fo2(_borisov_row4())
    operand = Located(State.of(Decimal("25000000")), Locator(page=3, record="original pressure"))
    run_pressure = Decimal("100000000")
    experiment = None
    if run_source == "experiment":
        experiment = F.tabulation_experiment(experiment_id=row.experiment_id)
        experiment = replace(experiment, pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=Located(State.of(Value.point_of(run_pressure)),
                                      Locator(page=4, record="run pressure")),
        ))
    elif run_source == "experiment-alias":
        experiment = F.tabulation_experiment(experiment_id=row.experiment_id)
        experiment = replace(
            experiment,
            conditions={"P_total_bar": Located(State.of(Decimal("1000")), Locator(page=4, record="run pressure"))},
            pressure_environment=replace(
                experiment.pressure_environment, total_pressure_Pa=Located(State.unknown("no separate pressure")),
            ),
        )
    row = replace(
        row,
        identity=replace(row.identity, total_pressure_Pa=(
            State.of(run_pressure) if experiment is None else operand.state
        )),
        point_conditions={"total_pressure_Pa": operand},
        derivation=Derivation("pressure correction", (), (("original_total_pressure_Pa", operand),), "1"),
    )

    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, row, experiment=experiment, isolated=False)

    assert prediction.value == Decimal("1.7724056001021946")
    assert [n.policy.id for n in prediction.notices if n.policy] == ["DP-010"]
    assert any(n.kind is NoticeKind.CONDITION_EXCLUDED_ORIGINAL_RUN_MISMATCH
               for n in prediction.notices)


@pytest.mark.parametrize("field", ("P_total_bar", "total_pressure_Pa", "point-P_total_bar"))
def test_redox_pressure_correction_keeps_the_printed_run_band(field):
    row = _without_printed_fo2(_borisov_row4())
    operand = Located(State.of(Decimal("25000000")), Locator(page=3, record="original pressure"))
    row = replace(
        row, identity=replace(row.identity, total_pressure_Pa=operand.state),
        point_conditions={"total_pressure_Pa": operand},
        derivation=Derivation("pressure correction", (), (("original_total_pressure_Pa", operand),), "1"),
    )
    low, high = Decimal("40000000"), Decimal("90000000")
    scale = Decimal(1) if field == "total_pressure_Pa" else BAR_PA_DECIMAL
    band = Value(ValueKind.INTERVAL, interval_low=low / scale, interval_high=high / scale)
    recorded = Located(State.of(band), Locator(page=4, record="run pressure"))
    experiment = F.tabulation_experiment(experiment_id=row.experiment_id)
    experiment = replace(
        experiment, conditions={field: recorded} if field == "P_total_bar" else experiment.conditions,
        pressure_environment=replace(experiment.pressure_environment, total_pressure_Pa=(
            recorded if field == "total_pressure_Pa" else Located(State.unknown("no separate pressure"))
        )),
    )
    if field == "point-P_total_bar":
        row = replace(row, point_conditions={**row.point_conditions, "P_total_bar": recorded})

    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, row, experiment=experiment, isolated=False)

    assert prediction.value is not None
    resolved = prediction.identity.total_pressure_Pa.value
    assert isinstance(resolved, ApproxPressure)
    assert (resolved.low, resolved.high) == (low, high)
    assert resolved.point == Decimal("60000000")
    assert [n.policy.id for n in prediction.notices if n.policy] == ["DP-114", "DP-010"]
    assert "total_pressure_interval_nominal" in score_module.flagged_strata(prediction.notices)
    assert any(n.kind is NoticeKind.CONDITION_EXCLUDED_ORIGINAL_RUN_MISMATCH for n in prediction.notices)


def test_redox_excludes_its_analytes_and_uses_dp010_for_unframed_emf_log():
    row = _without_printed_fo2(_borisov_row4())
    locator = Locator(page=3, table="2", record="run 1")
    row = replace(
        row, locator=replace(locator, note="column=Fe3+/Fe2+"),
        identity=replace(row.identity, total_pressure_Pa=State.of(BAR_PA_DECIMAL)),
    )
    for amount in (Decimal(".25"), Decimal("1")):
        conditions = {
            "FeO_wt_pct": Located(State.of(Decimal("10")), replace(locator, note="column=FeO")),
            "Fe2O3_wt_pct": Located(State.of(amount), replace(locator, note="column=Fe2O3")),
        }
        candidate = replace(
            row, point_conditions=conditions, value=Value.point_of(amount),
            derivation=Derivation("oxide ratio", tuple(f"point_conditions.{key}" for key in conditions), (), "1"),
        )
        prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, candidate, isolated=False)
        assert prediction.value == Decimal("1.8449575445556925")
        assert {n.reason for n in prediction.notices if n.kind is NoticeKind.CONDITION_EXCLUDED_TARGET_DEPENDENCY} == {
            "FeO_wt_pct: analyte_operand", "Fe2O3_wt_pct: analyte_operand",
        }
        candidate = replace(candidate, point_conditions={
            **conditions, "fO2_log": Located(State.of(Decimal(".25")), replace(locator, note="column=EMF fO2")),
        })
        prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, candidate, isolated=False)
        assert prediction.value == Decimal("1.8449575445556925")
        assert any(
            notice.policy is not None and notice.policy.id == "DP-010"
            for notice in prediction.notices
        )
        assert all(not n.reason.startswith("fO2_log:") for n in prediction.notices)


@pytest.mark.parametrize("reference_form", ("bare", "qualified"))
def test_redox_excludes_condition_derived_from_named_target_observation(reference_form):
    target = _without_printed_fo2(_borisov_row4())
    reference = (
        target.observation_id
        if reference_form == "bare"
        else f"observation[{target.observation_id}].value"
    )
    source = Located(
        State.of(Decimal("-0.68")),
        Locator(page=7, table="1", record="same result, separate locator"),
        Derivation("reported from result", (reference,), (), "1"),
    )
    target = replace(target, point_conditions={"fO2_log": source})

    view, _, notices = score_module._redox_input_view(
        target, Quantity.FE3_FE2_RATIO, F.tabulation_experiment()
    )

    assert "fO2_log" not in view.point_conditions
    assert any(
        notice.kind is NoticeKind.CONDITION_EXCLUDED_TARGET_DEPENDENCY
        and notice.reason.startswith("fO2_log: derived_from_target")
        for notice in notices
    )


def test_generic_temperature_correction_uses_its_printed_unit_and_run_temperature():
    target = _without_printed_fo2(_borisov_row4())
    original = Located(
        State.of(Decimal("1200")), Locator(page=3, record="original T")
    )
    target = replace(
        target,
        identity=replace(
            target.identity,
            temperature_K=None,
            total_pressure_Pa=State.of(BAR_PA_DECIMAL),
        ),
        point_conditions={
            "T": original,
            "T_units": Located(State.of("C"), original.locator),
        },
        derivation=Derivation(
            "temperature correction", (), (("original_T", original),), "1"
        ),
    )
    experiment = replace(
        F.tabulation_experiment(experiment_id=target.experiment_id),
        conditions={
            "T": Located(State.of(Decimal("1300")), Locator(page=4, record="run T")),
            "T_units": Located(State.of("C"), Locator(page=4, record="run T unit")),
        },
    )

    prediction = predict_with_engine(
        Engine.INTERNAL_ANALYTICAL,
        target,
        experiment=experiment,
        isolated=False,
    )

    assert prediction.identity.temperature_K == State.of(Decimal("1573.15"))
    assert prediction.value == Decimal("4.239439070820317")
    assert any(
        notice.kind is NoticeKind.CONDITION_EXCLUDED_ORIGINAL_RUN_MISMATCH
        for notice in prediction.notices
    )


@pytest.mark.parametrize(("payload", "field", "expected"), [
    ({"T_K": "1473.15", "T_C": "1200", "T": "1300", "T_units": "C"}, "T_C", "1473.15"),
    ({"T_K": "1473", "T_C": "1200", "temperature": "1700"}, "T_K", "1473"),
    ({"temperature": "1500", "T": "1300", "T_units": "C"}, "temperature", "1500"),
    ({"T": "1300", "T_units": "C", "temperature_units": "K"}, "T", "1573.15"),
    ({"T": "1300", "temperature_units": "C"}, "T", "1573.15"),
])
def test_retained_and_ingested_temperature_use_the_same_precedence(payload, field, expected):
    ingested = select_declared_source("temperature_K", None, payload)
    retained = located_run_temperature({key: Located(State.of(raw)) for key, raw in payload.items()})

    assert ingested.field_name == field
    assert ingested.value.point == Decimal(expected)
    assert retained == State.of(Decimal(expected))


@pytest.mark.parametrize("column", ("O2 setpoint", None), ids=("explicit", "omitted"))
def test_imposed_oxygen_target_predicts_but_is_outside_accuracy_headline(column):
    experiment = F.tabulation_experiment()
    location = Locator(page=3, table="2", record="run 1", note=f"column={column}" if column else None)
    control = Located(State.of(Value.point_of(Decimal("10"))), location)
    experiment = replace(experiment, fO2_control=FO2Control(
        State.of(FO2Channel.COMMANDED), oxygen_partial_pressure_Pa=control,
    ))
    identity = replace(
        F.psat_identity("O2"), quantity=State.of(Quantity.FUGACITY),
        reservoir=None, total_pressure_Pa=None,
    )
    row = replace(F.observation("oxygen-setpoint", experiment.experiment_id, identity, Decimal("10")),
                  locator=location)
    if column is None:
        row = replace(row, derivation=Derivation(
            "declared setpoint", ("experiment.fO2_control.oxygen_partial_pressure_Pa",), (), "Pa",
        ))

    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, row, experiment=experiment, isolated=False)
    context = ScoreContext({}, {experiment.experiment_id: experiment}, {row.observation_id: row})
    residual, candidate = score_module.compile_residual(row, Engine.INTERNAL_ANALYTICAL, context=context)
    view, filtered, notices = score_module._redox_input_view(row, Quantity.FUGACITY, experiment)
    assert NoticeKind.TARGET_IS_IMPOSED_CONTROL not in {notice.kind for notice in prediction.notices}
    assert "target_is_imposed_control" not in score_module.flagged_strata(prediction.notices)
    if column is None:
        # A derivation reference does not make the retained scalar a target
        # cell. With no Bench, the shared selector supplies the flagged default.
        retained = filtered.fO2_control.oxygen_partial_pressure_Pa
        assert retained is not None and retained.state.value.point == Decimal("10")
        assert candidate is not None
        assert not score_module._headline_payload_admits(
            residual_to_plain(residual), tier="all_numeric",
        )
        resolved = resolve_row_fo2(filtered, None, view, quantity=Quantity.FUGACITY)
        assert resolved is not None and resolved.po2_bar is not None
        assert resolved.route == "dp010_ambient_air_unprinted_atmosphere"
        assert prediction.refusal_reason is None
        assert prediction.value == (
            Decimal(str(resolved.po2_bar)) * score_module.PA_PER_BAR_DEC
        )
        assert any(notice.policy and notice.policy.id == "DP-010" for notice in prediction.notices)
        assert not any(
            notice.kind in {
                NoticeKind.CONDITION_EXCLUDED_TARGET_DEPENDENCY,
                NoticeKind.CONDITION_EXCLUDED_AMBIGUOUS_TARGET_CELL,
            }
            for notice in notices
        )
        return
    assert candidate is not None
    assert not score_module._headline_payload_admits(residual_to_plain(residual), tier="all_numeric")
    resolved = resolve_row_fo2(filtered, None, view, quantity=Quantity.FUGACITY)
    assert filtered.fO2_control.oxygen_partial_pressure_Pa is None
    assert resolved is not None and resolved.po2_bar is not None
    assert resolved.route == "dp010_ambient_air_unprinted_atmosphere"
    assert prediction.value == Decimal(str(resolved.po2_bar)) * score_module.PA_PER_BAR_DEC
    assert prediction.value != Decimal("10")
    assert prediction.execution.call_evidence != "experiment.fO2_control"
    assert prediction.refusal_reason is None
    strata = score_module.flagged_strata(prediction.notices)
    assert NoticeKind.FO2_DEFAULT_AMBIENT_AIR_UNPRINTED_ATMOSPHERE.value in strata
    assert any(
        notice.kind is NoticeKind.CONDITION_EXCLUDED_TARGET_DEPENDENCY
        and notice.reason.endswith(": same")
        for notice in prediction.notices
    )


@pytest.mark.parametrize("origin", ["ambiguous", "apparatus-operand", "different-cell"])
def test_measured_oxygen_cannot_use_setpoint_exemption(origin):
    run = F.tabulation_experiment()
    location = Locator(page=3, table="2", record="run 1")
    control = Located(State.of(Value.point_of(Decimal("10"))), location)
    derivation = None
    same_row_only = origin == "ambiguous"
    if not same_row_only:
        control = replace(control, locator=replace(location, note="column=setpoint"))
        location = replace(location, note="column=measured oxygen")
        operand = "experiment.fO2_control"
        if origin == "different-cell":
            # A correction that names the control still has an original operand,
            # so it is not the typed setpoint declaration.
            operand += ".oxygen_partial_pressure_Pa"
            original = Located(
                State.of(Value.point_of(Decimal("12"))),
                replace(location, note="column=raw assay"),
            )
            derivation = Derivation(
                "measurement correction", (operand,), (("original", original),), "Pa",
            )
        else:
            derivation = Derivation("measurement correction", (operand,), (), "Pa")
    run = replace(run, fO2_control=FO2Control(
        State.of(FO2Channel.COMMANDED), oxygen_partial_pressure_Pa=control,
    ))
    identity = replace(F.psat_identity("O2"), quantity=State.of(Quantity.FUGACITY), reservoir=None)
    row = replace(F.observation("measured-oxygen", run.experiment_id, identity, Decimal("10")),
                  locator=location, derivation=derivation)

    view, filtered, notices = score_module._redox_input_view(row, Quantity.FUGACITY, run)
    assert (filtered.fO2_control.oxygen_partial_pressure_Pa is None) is same_row_only
    assert any(n.kind is NoticeKind.CONDITION_EXCLUDED_AMBIGUOUS_TARGET_CELL
               for n in notices) is same_row_only

    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, row, experiment=run, isolated=False)
    assert prediction.execution.call_evidence != "experiment.fO2_control"
    assert NoticeKind.TARGET_IS_IMPOSED_CONTROL not in {n.kind for n in prediction.notices}
    if same_row_only:
        assert prediction.refusal_reason is None
        assert any(
            notice.kind is NoticeKind.CONDITION_EXCLUDED_AMBIGUOUS_TARGET_CELL
            for notice in prediction.notices
        )
        assert any(notice.policy and notice.policy.id == "DP-010" for notice in prediction.notices)
    else:
        resolved = resolve_row_fo2(filtered, None, view, quantity=Quantity.FUGACITY)
        assert resolved is not None and resolved.po2_bar is not None
        assert resolved.route == "dp010_ambient_air_unprinted_atmosphere"
        assert prediction.refusal_reason is None
        assert prediction.value == (
            Decimal(str(resolved.po2_bar)) * score_module.PA_PER_BAR_DEC
        )
        assert any(notice.policy and notice.policy.id == "DP-010" for notice in prediction.notices)


@pytest.mark.parametrize("axis", ["total_pressure_Pa", "composition"])
@pytest.mark.parametrize("target_derived", [True, False], ids=["target-derived", "independent"])
def test_redox_scoring_follows_identity_projection_to_located_source(
    borisov_redox_row, axis, target_derived,
):
    row = _without_printed_fo2(borisov_redox_row)
    row = replace(row, identity=replace(
        row.identity, total_pressure_Pa=State.of(BAR_PA_DECIMAL),
        fO2_Pa=State.of(log10_fo2_to_pa(Decimal("-0.68"))),
    ))
    scope = f"observation[{row.observation_id}]"
    source = Located(
        getattr(row.identity, axis), Locator(page=7, record="run setup"),
        Derivation("from measured target", (f"{scope}.value",), (), "1") if target_derived else None,
    )
    oxygen = Located(
        State.of(Decimal("-0.68")), Locator(page=7, record="oxygen setup"),
        Derivation("uses projected control", (f"{scope}.identity.{axis}",), (), "1"),
    )
    # A circular composition leaves the engine without material, but the
    # public result must still report the dependent oxygen exclusion.
    row = replace(row, point_conditions={axis: source, "fO2_log": oxygen}, provenance={
        "identity_condition_sources": {axis: (f"point_conditions.{axis}",)},
    })
    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, row, isolated=False)

    assert any(
        notice.kind is NoticeKind.CONDITION_EXCLUDED_TARGET_DEPENDENCY
        and notice.reason == "fO2_log: derived_from_target"
        for notice in prediction.notices
    ) is target_derived
    if axis == "composition" and target_derived:
        assert prediction.refusal_reason is RefusalReason.IDENTITY_INCOMPLETE
    else:
        assert prediction.value is not None
        assert any(n.policy and n.policy.id == "DP-010" for n in prediction.notices) is target_derived


@pytest.mark.parametrize("origin", ["parent", "point", "flat", "pressure"])
@pytest.mark.parametrize("role", ["declared", "defaulted", "unknown"])
def test_redox_pressure_roles_reach_scoring_and_headline(borisov_redox_row, origin, role):
    axis = "total_pressure_Pa"
    pressure = State.of(Decimal("25000000"))
    gap = f"{origin} pressure explicitly unavailable"
    defaulted_reason = f"{origin} pressure was not printed"
    state = {
        "declared": pressure,
        "defaulted": State.unknown(defaulted_reason),
        "unknown": State.unknown(gap),
    }[role]
    run = F.tabulation_experiment()
    row = F.observation(
        "redox-pressure-matrix", run.experiment_id,
        replace(borisov_redox_row.identity, total_pressure_Pa=None),
        Decimal("1.867"), evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="borisov-2018-compilation",
    )
    location = Locator(page=7, record="run setup", note="column=pressure")
    run = replace(run, pressure_environment=replace(
        run.pressure_environment, total_pressure_Pa=Located(State.unknown("no printed total_pressure_Pa is available")),
    ))
    if state is not None:
        condition = Located(state, location)
        if origin == "parent":
            # Migration projects a parent condition onto the row's identity.
            run = replace(run, conditions={**run.conditions, axis: condition})
            row = replace(row, identity=replace(row.identity, total_pressure_Pa=state),
                          provenance={"identity_condition_sources": {axis: (f"experiment.conditions.{axis}",)}})
        elif origin == "point":
            row = replace(row, point_conditions={axis: condition})
        elif origin == "flat":
            row = replace(row, identity=replace(row.identity, total_pressure_Pa=state))
        else:
            run = replace(run, pressure_environment=replace(run.pressure_environment, total_pressure_Pa=condition))

    engine = Engine.INTERNAL_ANALYTICAL
    prediction = predict_with_engine(engine, row, experiment=run, isolated=False)
    declared = role == "declared"
    assert prediction.value is not None
    assert prediction.identity.total_pressure_Pa == (pressure if declared else State.of(Decimal("101325")))
    context = ScoreContext({}, {run.experiment_id: run}, {row.observation_id: row})
    residual, _ = score_module.compile_residual(row, engine, context=context, prediction=prediction)
    assert residual.numeric is not None, residual.refusal
    defaults = [notice for notice in residual.notices if notice.kind is NoticeKind.ASSUMED_PRESSURE]
    assert len(defaults) == int(not declared)
    if defaults:
        notice, = defaults
        assert (notice.policy.id, notice.policy.value, notice.policy.units) == ("DP-001", "101325", "Pa")
        reason = gap if role == "unknown" else defaulted_reason
        assert f"original_reason={reason};" in notice.reason
    payload = residual_to_plain(residual)
    headline = score_module.headline_payloads([payload], (engine,), tier="measured")
    assert sum(record["n_scored"] for record in headline) == int(declared)
    flagged = score_module.flagged_stratum_payloads([payload], (engine,))
    assert [record["n"] for record in flagged if record.get("policy_id") == "DP-001"] == (
        [] if declared else [1]
    )


def test_redox_pressure_all_absent_uses_the_generic_gap(borisov_redox_row):
    run = F.tabulation_experiment()
    row = F.observation(
        "redox-pressure-absent", run.experiment_id,
        replace(borisov_redox_row.identity, total_pressure_Pa=None),
        Decimal("1.867"), evidence=EvidenceClass.MEASURED_DIRECT,
    )
    run = replace(run, pressure_environment=replace(
        run.pressure_environment,
        total_pressure_Pa=Located(State.unknown("no printed total_pressure_Pa is available")),
    ))
    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, row, experiment=run, isolated=False)
    context = ScoreContext({}, {run.experiment_id: run}, {row.observation_id: row})
    residual, _ = score_module.compile_residual(
        row, Engine.INTERNAL_ANALYTICAL, context=context, prediction=prediction,
    )
    defaults = [notice for notice in residual.notices if notice.kind is NoticeKind.ASSUMED_PRESSURE]
    notice, = defaults
    assert "original_reason=no printed total_pressure_Pa is available;" in notice.reason


def test_explicit_point_composition_gap_blocks_viable_parent_assay(borisov_redox_row):
    run = F.tabulation_experiment()
    run = replace(run, sample=replace(run.sample, initial_composition=Located(borisov_redox_row.identity.composition)))
    bench = Bench("test-bench", run.work_id, BenchIdentity(BenchIdentityBasis.DESCRIBED_IN_THIS_WORK))
    row = replace(borisov_redox_row, experiment_id=run.experiment_id, point_conditions={})
    assert normalized_composition(run, bench, row).selected is not None

    row = replace(
        row, identity=replace(row.identity, composition=None),
        point_conditions={"composition": Located(State.unknown("point assay is unprinted"))},
    )
    composition = normalized_composition(run, bench, row)
    assert composition.selected is None
    assert composition.absence.reason is GapReason.UNSUPPORTED_PRINT_FORM
    assert composition.absence.missing == (
        f"observation[{row.observation_id}].point_conditions.composition",
    )
    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, row, experiment=run, bench=bench, isolated=False)
    assert prediction.refusal_reason is RefusalReason.IDENTITY_INCOMPLETE
    assert prediction.refusal_detail == {"reason": "missing_input", "input": "composition"}


@pytest.mark.parametrize("relation", [
    "same_printed_cell", "derived_from_target", "target_analyte_operand",
    "independent_run_control", "independent",
])
@pytest.mark.parametrize("locator_form", ["column", "record", "physical-page"])
@pytest.mark.parametrize(("unit", "alias"), [
    ("Pa", "pascal"), ("Pa", "pascals"), ("bar", "bars"), ("kbar", "kilobar"),
    ("kPa", "kpa"), ("MPa", "mpa"), ("GPa", "gpa"), ("atm", "atmosphere"),
    ("atm", "atmospheres"), ("Torr", "mmHg"), ("mbar", "millibar"),
])
def test_target_provenance_matrix(relation, locator_form, unit, alias):
    location = Locator(page=3, table="2", record="run 1", note="column=result")
    candidate_location = {
        "column": replace(location, note="annotation; column=result"),
        "record": Locator(table="2", record="run 1"),
        "physical-page": Locator(pdf_page_index=2, table="2", note="row=run 1; column=result"),
    }[locator_form]
    if relation not in {"same_printed_cell"}:
        candidate_location = replace(candidate_location, record="run 2", note="column=input")
    run = F.tabulation_experiment()
    identity = replace(F.psat_identity("O2"), quantity=State.of(Quantity.FUGACITY))
    target = replace(
        F.observation("target", run.experiment_id, identity, Decimal("10")),
        locator=located_printed_cell(location, "10", unit),
    )
    temperature = Located(State.of(Decimal("1500")), Locator(page=3, record="run setup"))
    field = "temperature_K" if relation == "independent_run_control" else "assay"
    inputs = ()
    if relation == "derived_from_target":
        inputs = (f"observation[{target.observation_id}].value",)
    elif relation == "independent_run_control":
        inputs = (f"observation[{target.observation_id}].point_conditions.temperature_K",)
        field = "projected_temperature"
    elif relation == "target_analyte_operand":
        target = replace(target, derivation=Derivation("assay conversion", ("point_conditions.assay",), (), "Pa"))
    elif relation == "independent":
        inputs = ("observation[another].value",)
    condition = Located(
        State.of(Decimal("10")),
        located_printed_cell(candidate_location, "10", alias),
        Derivation("input conversion", inputs, (), "Pa") if inputs else None,
    )
    target = replace(target, point_conditions={"temperature_K": temperature, field: condition})
    candidate = provenance.CandidateInput(field, condition)

    result = provenance.classify_target_provenance(target, candidate)

    assert result.relation.value == relation
    if relation == "same_printed_cell":
        assert result.ambiguous_cell is (locator_form == "record")


@pytest.mark.parametrize("reference", [
    "target", "observation[target].value", "observation[target].point_conditions.temperature_K",
    "observation[target].identity.total_pressure_Pa",
])
def test_target_derived_commanded_oxygen_cannot_use_setpoint_exemption(reference):
    run = F.tabulation_experiment()
    location = Locator(page=3, table="2", record="run 1", note="column=result")
    temperature = Located(State.of(Decimal("1500")), inference=Derivation("from target", ("target",), (), "K"))
    total_pressure = Located(
        State.of(BAR_PA_DECIMAL), inference=Derivation("from target", ("target",), (), "Pa"),
    )
    row = replace(
        F.observation("target", run.experiment_id, replace(
            F.psat_identity("O2"), quantity=State.of(Quantity.FUGACITY),
            reservoir=None, total_pressure_Pa=total_pressure.state,
        ), Decimal("10")),
        locator=location,
        point_conditions={"temperature_K": temperature, "total_pressure_Pa": total_pressure},
        derivation=Derivation("declared setpoint", ("experiment.fO2_control.oxygen_partial_pressure_Pa",), (), "Pa"),
    )
    pressure = Located(State.of(Value.point_of(Decimal("10"))), location,
                       Derivation("copied pressure", (reference,), (), "Pa"))
    run = replace(run, fO2_control=FO2Control(State.of(FO2Channel.COMMANDED), oxygen_partial_pressure_Pa=pressure))

    _, filtered, notices = score_module._redox_input_view(row, Quantity.FUGACITY, run)
    assert filtered.fO2_control.oxygen_partial_pressure_Pa is None
    assert any(n.reason == "experiment.fO2_control.oxygen_partial_pressure_Pa: derived_from_target" for n in notices)
    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, row, experiment=run, isolated=False)
    assert prediction.execution.call_evidence != "experiment.fO2_control"
    assert NoticeKind.TARGET_IS_IMPOSED_CONTROL not in {n.kind for n in prediction.notices}


def test_printed_target_does_not_withdraw_a_typed_setpoint():
    run = F.tabulation_experiment()
    location = Locator(page=3, table="2", record="run 1", note="column=pO2")
    control = Located(State.of(Value.point_of(Decimal("10"))), location)
    run = replace(run, fO2_control=FO2Control(
        State.of(FO2Channel.COMMANDED), oxygen_partial_pressure_Pa=control,
    ))
    identity = replace(
        F.psat_identity("O2"), quantity=State.of(Quantity.FUGACITY), reservoir=None,
    )
    row = replace(
        F.observation("printed-target", run.experiment_id, identity, Decimal("10")),
        locator=location,
        derivation=Derivation(
            "declared setpoint",
            ("experiment.fO2_control.oxygen_partial_pressure_Pa",),
            (),
            "Pa",
        ),
        provenance={"printed_target": {"value": "10", "unit": "Pa"}},
    )
    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, row, experiment=run, isolated=False)
    assert prediction.value != Decimal("10")
    assert prediction.refusal_reason is None
    assert any(notice.policy and notice.policy.id == "DP-010" for notice in prediction.notices)
    assert "target_is_imposed_control" not in score_module.flagged_strata(prediction.notices)
    _, filtered, notices = score_module._redox_input_view(row, Quantity.FUGACITY, run)
    assert filtered.fO2_control.oxygen_partial_pressure_Pa is None
    assert any(notice.reason.endswith(": same") for notice in notices)

    undeclared = replace(row, derivation=None)
    _, undeclared_run, undeclared_notices = score_module._redox_input_view(
        undeclared, Quantity.FUGACITY, run,
    )
    assert undeclared_run.fO2_control.oxygen_partial_pressure_Pa is None
    assert any(notice.reason.endswith(": same") for notice in undeclared_notices)


def test_correction_original_operand_is_not_a_setpoint():
    run = F.tabulation_experiment()
    assay = Locator(page=3, table="2", record="run 1", note="column=assay")
    command = replace(assay, note="column=setpoint")
    original = Located(State.of(Value.point_of(Decimal("10"))), command)
    control = Located(State.of(Value.point_of(Decimal("10"))), command)
    run = replace(run, fO2_control=FO2Control(
        State.of(FO2Channel.COMMANDED), oxygen_partial_pressure_Pa=control,
    ))
    identity = replace(
        F.psat_identity("O2"), quantity=State.of(Quantity.FUGACITY),
        reservoir=None, total_pressure_Pa=None,
    )
    row = replace(
        F.observation("corrected-oxygen", run.experiment_id, identity, Decimal("12")),
        locator=assay,
        derivation=Derivation("measurement correction", (), (("original", original),), "Pa"),
    )
    _, filtered, notices = score_module._redox_input_view(row, Quantity.FUGACITY, run)
    assert filtered.fO2_control.oxygen_partial_pressure_Pa is None
    assert any(notice.reason.endswith(": same") for notice in notices)
    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, row, experiment=run, isolated=False)
    assert prediction.value != Decimal("10")
    assert prediction.execution.call_evidence != "experiment.fO2_control"
    assert NoticeKind.TARGET_IS_IMPOSED_CONTROL not in {notice.kind for notice in prediction.notices}
    assert any(notice.policy and notice.policy.id == "DP-010" for notice in prediction.notices)


def _oxygen_free(observation, experiment):
    """The same row with every oxygen command removed, for the resolver pin."""

    identity = replace(
        observation.identity,
        fO2_Pa=None,
    )
    conditions = {
        field: condition
        for field, condition in (observation.point_conditions or {}).items()
        if condition_identity_axis(field) != "fO2_Pa"
    }
    bare = replace(
        observation,
        identity=identity,
        point_conditions=conditions or (
            {} if observation.point_conditions is not None else None
        ),
    )
    if experiment is not None and experiment.fO2_control is not None:
        experiment = replace(experiment, fO2_control=None)
    return bare, experiment


def _assert_default_not_measured(observation, experiment, measured_pa: Decimal):
    viewed, filtered, notices = score_module._redox_input_view(
        observation, Quantity.FUGACITY, experiment,
    )
    resolved = resolve_row_fo2(filtered, None, viewed, quantity=Quantity.FUGACITY)
    bare, bare_run = _oxygen_free(observation, experiment)
    expected = resolve_row_fo2(bare_run, None, bare, quantity=Quantity.FUGACITY)
    assert notices
    assert any(notice.reason.endswith(": same") for notice in notices)
    assert viewed.identity.fO2_Pa is None or not viewed.identity.fO2_Pa.is_value
    assert resolved is not None and expected is not None
    assert resolved.route == expected.route == "dp010_ambient_air_unprinted_atmosphere"
    assert resolved.po2_bar == expected.po2_bar
    measured_bar = float(measured_pa / Decimal(100000))
    assert resolved.po2_bar != pytest.approx(measured_bar)
    prediction = predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, observation, experiment=experiment, isolated=False,
    )
    assert prediction.value == Decimal(str(resolved.po2_bar)) * score_module.PA_PER_BAR_DEC
    assert prediction.value != measured_pa
    assert any(notice.policy and notice.policy.id == "DP-010" for notice in prediction.notices)
    assert any(
        notice.kind is NoticeKind.CONDITION_EXCLUDED_TARGET_DEPENDENCY
        for notice in prediction.notices
    )
    return notices


def test_shared_fugacity_recovery_defaults_with_a_retained_sibling_scalar():
    run = F.tabulation_experiment()
    buffer_at = Locator(page=3, table="2", record="run 1", note="column=buffer")
    scalar_at = Locator(page=3, table="2", record="run 1", note="column=pO2")
    run = replace(run, fO2_control=FO2Control(
        State.of(FO2Channel.COMMANDED),
        buffer=Located(State.of("QFM"), buffer_at),
        oxygen_partial_pressure_Pa=Located(State.of(Value.point_of(Decimal("10"))), scalar_at),
    ))
    identity = replace(
        F.psat_identity("O2"), quantity=State.of(Quantity.FUGACITY),
        reservoir=None, total_pressure_Pa=None,
    )
    row = replace(
        F.observation("buffer-setpoint", run.experiment_id, identity, Decimal("12")),
        locator=buffer_at,
        derivation=Derivation(
            "declared setpoint", ("experiment.fO2_control.buffer",), (), "1",
        ),
    )

    view, filtered, notices = score_module._redox_input_view(row, Quantity.FUGACITY, run)
    assert filtered.fO2_control.buffer is None
    assert filtered.fO2_control.oxygen_partial_pressure_Pa is not None
    assert filtered.fO2_control.oxygen_partial_pressure_Pa.state.value.point == Decimal("10")
    assert any(notice.reason.endswith(": same") for notice in notices)
    prediction = predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, row, experiment=run, isolated=False,
    )
    # The same-cell buffer is excluded; the no-Bench shared selector keeps
    # the retained scalar from fencing its flagged default.
    resolved = resolve_row_fo2(filtered, None, view, quantity=Quantity.FUGACITY)
    assert resolved is not None and resolved.po2_bar is not None
    assert resolved.route == "dp010_ambient_air_unprinted_atmosphere"
    assert prediction.value == (
        Decimal(str(resolved.po2_bar)) * score_module.PA_PER_BAR_DEC
    )
    assert prediction.refusal_reason is None
    assert any(notice.policy and notice.policy.id == "DP-010" for notice in prediction.notices)
    assert NoticeKind.TARGET_IS_IMPOSED_CONTROL not in {notice.kind for notice in prediction.notices}


def test_buffer_without_bench_uses_the_registered_default():
    run = F.tabulation_experiment()
    buffer_at = Locator(page=3, table="2", record="run 1", note="column=buffer")
    run = replace(run, fO2_control=FO2Control(
        State.of(FO2Channel.BUFFER),
        buffer=Located(State.of("QFM"), Locator(page=9, record="buffer")),
    ))
    identity = replace(
        F.psat_identity("O2"), quantity=State.of(Quantity.FUGACITY),
        reservoir=None, total_pressure_Pa=None,
    )
    row = replace(
        F.observation("buffer-only", run.experiment_id, identity, Decimal("12")),
        locator=buffer_at,
    )
    prediction = predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, row, experiment=run, bench=None, isolated=False,
    )
    assert prediction.refusal_reason is None
    assert prediction.value is not None
    assert any(notice.policy and notice.policy.id == "DP-010" for notice in prediction.notices)
    assert NoticeKind.TARGET_IS_IMPOSED_CONTROL not in {notice.kind for notice in prediction.notices}


def test_detached_own_cell_uses_the_stated_default():
    location = Locator(page=4, table="3", record="row 1", note="column=fO2")
    identity = replace(
        F.psat_identity("O2"),
        quantity=State.of(Quantity.FUGACITY),
        reservoir=None,
        total_pressure_Pa=None,
        fO2_Pa=State.of(Decimal("12")),
    )
    row = replace(
        F.observation("detached-oxygen", "no-experiment", identity, Decimal("12")),
        locator=location,
        point_conditions={"fO2_Pa": Located(State.of(Decimal("12")), location)},
    )

    notices = _assert_default_not_measured(row, None, Decimal("12"))
    assert any(notice.reason == "fO2_Pa: same" for notice in notices)


def test_attached_same_cell_identity_does_not_echo_the_measured_pressure():
    run = F.tabulation_experiment()
    location = Locator(page=3, table="2", record="run 1", note="column=oxygen")
    run = replace(run, fO2_control=FO2Control(
        State.of(FO2Channel.COMMANDED),
        oxygen_partial_pressure_Pa=Located(State.of(Value.point_of(Decimal("12"))), location),
    ))
    identity = replace(
        F.psat_identity("O2"),
        quantity=State.of(Quantity.FUGACITY),
        reservoir=None,
        total_pressure_Pa=None,
        fO2_Pa=State.of(Decimal("12")),
    )
    row = replace(
        F.observation("attached-echo", run.experiment_id, identity, Decimal("12")),
        locator=location,
        point_conditions={"fO2_Pa": Located(State.of(Decimal("12")), location)},
    )

    notices = _assert_default_not_measured(row, run, Decimal("12"))
    assert any(
        notice.reason == "experiment.fO2_control.oxygen_partial_pressure_Pa: same"
        for notice in notices
    )


def test_excluded_oxygen_command_does_not_reach_partial_pressure_cell(
    monkeypatch, borisov_redox_row,
):
    run = F.tabulation_experiment()
    location = Locator(page=3, table="2", record="run 1")
    control = Located(State.of(Value.point_of(Decimal("10"))), location)
    # A named carrier keeps this oxide melt off the effusion closure, so the
    # ordinary cell is commanded with one ladder pO2. The excluded command
    # must not be that number.
    run = replace(
        run,
        fO2_control=FO2Control(
            State.of(FO2Channel.COMMANDED), oxygen_partial_pressure_Pa=control,
        ),
        pressure_environment=replace(
            run.pressure_environment,
            sweep_gas=Located(State.of(SweepGas(
                species="N2",
                flow_sccm=State.not_applicable("carrier is not the oxygen command"),
                partial_pressure_Pa=State.not_applicable("carrier is not the oxygen command"),
            )), Locator(page=1, table="I", record="carrier")),
        ),
    )
    identity = replace(
        F.psat_identity("O2"),
        quantity=State.of(Quantity.P_PARTIAL),
        reservoir=None,
        composition=borisov_redox_row.identity.composition,
        fO2_Pa=State.unknown("oxygen not printed on this partial-pressure row"),
        total_pressure_Pa=State.of(Decimal("101325")),
    )
    row = replace(
        F.observation("partial-oxygen", run.experiment_id, identity, Decimal("10")),
        locator=location,
    )
    bench = Bench("test-bench", run.work_id, BenchIdentity(BenchIdentityBasis.DESCRIBED_IN_THIS_WORK))
    _, filtered, notices = score_module._redox_input_view(row, Quantity.P_PARTIAL, run)
    assert filtered.fO2_control.oxygen_partial_pressure_Pa is None
    assert any(
        notice.kind is NoticeKind.CONDITION_EXCLUDED_AMBIGUOUS_TARGET_CELL
        for notice in notices
    )
    calls = _patch_melts_cell(monkeypatch, lambda _handle: _ok_cell())
    seen = {}
    oxygen_request = score_module._oxygen_input_request

    def spy(**kwargs):
        seen["experiment"] = kwargs["experiment"]
        decision = oxygen_request(**kwargs)
        seen["decision"] = decision
        return decision

    monkeypatch.setattr(score_module, "_oxygen_input_request", spy)
    prediction = predict_with_engine(
        Engine.ALPHAMELTS, row, experiment=run, bench=bench, isolated=False,
    )
    # The ordinary cell filters before pressure and before this request.
    # The builder must not put the excluded 10 Pa command back.
    supplied = seen["experiment"].fO2_control.oxygen_partial_pressure_Pa
    assert supplied is None or not supplied.state.is_value
    decision = seen["decision"]
    assert not isinstance(decision, score_module.EnginePrediction)
    command_bar = float(Decimal(10) / Decimal(100000))
    assert decision.po2_bar is not None
    assert decision.po2_bar != pytest.approx(command_bar)
    assert calls
    assert calls[0]["po2"].po2_bar == pytest.approx(decision.po2_bar)
    assert any(
        notice.kind is NoticeKind.CONDITION_EXCLUDED_AMBIGUOUS_TARGET_CELL
        for notice in prediction.notices
    )
    assert NoticeKind.TARGET_IS_IMPOSED_CONTROL not in {notice.kind for notice in prediction.notices}


def test_redox_keeps_a_reference_to_its_independent_run_temperature():
    row = _without_printed_fo2(_borisov_row4())
    temperature = Located(State.of(Decimal("1500")), Locator(page=7, record="thermocouple"))
    oxygen = Located(
        State.of(Decimal("-0.68")), Locator(page=7, record="oxygen setup"),
        Derivation("temperature-dependent setpoint", (
            f"observation[{row.observation_id}].point_conditions.temperature_K",
        ), (), "1"),
    )
    row = replace(row, point_conditions={"temperature_K": temperature, "fO2_log": oxygen})

    view, _, notices = score_module._redox_input_view(row, Quantity.FE3_FE2_RATIO, None)

    assert view.point_conditions["fO2_log"] == oxygen
    assert not notices


@pytest.mark.parametrize("source", [
    "borisov-2018-compilation",
    "kress-carmichael-1988-iron-oxidation-stoichiometry",
    "sossi-2020-magma-ocean-redox",
    "aithala-2026-magmatic-iron-redox-to-2100c",
])
def test_redox_target_provenance_census(source, capsys, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    migrator = migrate_one_extract(root, root / f"data/literature/extracts/{source}.yaml")
    migrator.finalize()
    counts = defaultdict(set)
    original = provenance.classify_target_provenance

    def count_relation(target, candidate):
        result = original(target, candidate)
        counts[result.relation].add(target.observation_id)
        return result

    monkeypatch.setattr(provenance, "classify_target_provenance", count_relation)
    for row in migrator.result.observations.values():
        quantity = score_module.quantity_token(row.identity)
        if quantity in {Quantity.FE3_FE2_RATIO, Quantity.VALENCE_RATIO, Quantity.FUGACITY, Quantity.P_PARTIAL}:
            run = migrator.result.experiments.get(row.experiment_id)
            score_module._redox_input_view(row, quantity, run)
    assert counts[provenance.TargetRelation.INDEPENDENT_RUN_CONTROL]
    with capsys.disabled():
        print(source, {relation.value: len(counts[relation]) for relation in provenance.TargetRelation})


@pytest.mark.parametrize("consumer", [
    "redox-input", "identity-projection", "printed-cell", "setpoint-exemption", "scorer",
    "ambiguous-setpoint", "apparatus-setpoint", "default-headline",
    "unfiltered-command",
])
def test_provenance_regressions_detect_bypassing_each_consumer(consumer, monkeypatch, borisov_redox_row):
    original = provenance.classify_target_provenance
    replacement = provenance.TargetRelation.INDEPENDENT
    bypass = None
    if consumer == "redox-input":
        check = partial(test_redox_excludes_condition_derived_from_named_target_observation, "bare")
        bypass = provenance.TargetRelation.DERIVED_FROM_TARGET
    elif consumer == "identity-projection":
        check = partial(
            test_redox_scoring_follows_identity_projection_to_located_source,
            borisov_redox_row, "total_pressure_Pa", True,
        )
        bypass = provenance.TargetRelation.DERIVED_FROM_TARGET
    elif consumer == "printed-cell":
        check = partial(
            test_redox_routes_share_printed_cell_identity, borisov_redox_row,
            "condition-value", "result", True, False, True,
        )
        bypass = provenance.TargetRelation.SAME_PRINTED_CELL
    elif consumer == "default-headline":
        check = partial(test_redox_pressure_roles_reach_scoring_and_headline, borisov_redox_row, "point", "unknown")
    elif consumer in {"ambiguous-setpoint", "apparatus-setpoint"}:
        ambiguous = consumer == "ambiguous-setpoint"
        check = partial(test_measured_oxygen_cannot_use_setpoint_exemption,
                        "ambiguous" if ambiguous else "apparatus-operand")
        bypass = (provenance.TargetRelation.SAME_PRINTED_CELL if ambiguous else
                  provenance.TargetRelation.INDEPENDENT_RUN_CONTROL)
        replacement = (provenance.TargetRelation.INDEPENDENT if ambiguous else
                       provenance.TargetRelation.SAME_PRINTED_CELL)
    elif consumer in {"setpoint-exemption", "scorer"}:
        check = partial(
            test_imposed_oxygen_target_predicts_but_is_outside_accuracy_headline, "O2 setpoint",
        )
        bypass = provenance.TargetRelation.SAME_PRINTED_CELL
    elif consumer == "unfiltered-command":
        check = partial(
            test_excluded_oxygen_command_does_not_reach_partial_pressure_cell,
            monkeypatch, borisov_redox_row,
        )
    else:
        raise AssertionError(consumer)
    check()

    def skip_relation(target, candidate):
        result = original(target, candidate)
        if result.relation is bypass and (
            consumer != "identity-projection" or candidate.field == "fO2_log"
        ):
            return provenance.TargetProvenance(replacement)
        return result

    def passthrough(observation, quantity, experiment):
        return observation, experiment, ()

    if consumer == "default-headline":
        admit = score_module._headline_payload_admits

        def admit_defaults(row, *, tier):
            return (
                NoticeKind.ASSUMED_PRESSURE.value in score_module._flagged_payload_strata(row)
                or admit(row, tier=tier)
            )

        monkeypatch.setattr(score_module, "_headline_payload_admits", admit_defaults)
    elif consumer in {"scorer", "unfiltered-command"}:
        monkeypatch.setattr(score_module, "_redox_input_view", passthrough)
    else:
        monkeypatch.setattr(provenance, "classify_target_provenance", skip_relation)
    with pytest.raises(AssertionError):
        check()


@pytest.fixture(scope="module")
def borisov_redox_row():
    return _borisov_row4()


@pytest.mark.parametrize(("route", "column", "equal", "reduced", "matches"), [
    pytest.param(
        route, column, equal, reduced, matches,
        id=f"{route}-{address}-{comparison}-{form}",
    )
    for route in ("condition-value", "derivation-operand", "experiment-control", "imposed-control")
    for address, column, expectations in (
        ("explicit", "result", (True, True)),
        ("omitted", None, (True, False)),
        ("different-column", "independent", (False, False)),
    )
    for (comparison, equal), matches in zip((("equal", True), ("different", False)), expectations)
    for form, reduced in (("raw", False), ("normalised", True))
] + [
    pytest.param("pressure-interval", column, equal, False, matches,
                 id=f"pressure-interval-{address}-{comparison}")
    for address, column, expectations in (
        ("same-cell", "result", (True, True)),
        ("row-only", None, (True, False)),
        ("different-cell", "independent", (False, False)),
    )
    for (comparison, equal), matches in zip((("equal", True), ("different", False)), expectations)
] + [
    pytest.param("scalar-unit-bar", None, True, True, False, id="scalar-unit-bar-independent-cell"),
    pytest.param("scalar-unit-bars", None, True, True, False, id="scalar-unit-bars-independent-cell"),
    pytest.param("scalar-unit-MPa", None, True, True, False, id="scalar-unit-MPa-independent-cell"),
] + [
    pytest.param("interval-unit-bar", None, True, True, True, id="interval-unit-bar-row-only"),
    pytest.param("interval-unit-bars", None, True, True, True, id="interval-unit-bars-row-only"),
    pytest.param("interval-unit-bars", "result", True, True, True, id="interval-unit-bars-same-column"),
    pytest.param("interval-unit-bars", "independent", True, True, False, id="interval-unit-bars-different-column"),
    pytest.param("interval-unit-MPa", None, True, True, False, id="interval-unit-MPa-row-only"),
    pytest.param("pressure-interval", "result", False, True, True, id="review-target-pressure-interval"),
    pytest.param("pressure-interval", "independent", False, True, False, id="review-independent-pressure-interval"),
    pytest.param("borisov-real-oxygen", None, False, True, False, id="borisov-real-row"),
    pytest.param("condition-value", None, True, True, True, id="review-borisov-raw-copy"),
    pytest.param("derivation-operand", None, True, False, True, id="review-located-operand"),
    pytest.param("experiment-correction", None, False, True, False, id="review-experiment-correction"),
    pytest.param("imposed-control", None, True, False, True, id="review-imposed-row-copy"),
    pytest.param("experiment-log-oxygen", "result", False, False, True, id="review-experiment-log-oxygen"),
    pytest.param("independent-log-oxygen", "result", False, False, False, id="review-independent-log-oxygen"),
    pytest.param("celsius-operand", "result", False, False, True, id="review-explicit-celsius-operand"),
    pytest.param("composition-operand", "result", False, False, True, id="review-explicit-composition-operand"),
    pytest.param("own-condition-address", "result", False, False, True, id="review-explicit-condition-address"),
    pytest.param("normalised-target-address", "result", False, True, True, id="review-explicit-normalised-target-address"),
])
def test_redox_routes_share_printed_cell_identity(borisov_redox_row, route, column, equal, reduced, matches):
    real = borisov_redox_row
    original = dict(real.derivation.parameters)["original"]
    raw = original.state.value
    address = replace(original.locator, note="column=result" if column else None)
    input_address = replace(address, note=f"column={column}" if column else None)
    operands = Located(State.of(raw if equal else Decimal("0.5")), input_address)
    target = replace(_without_printed_fo2(real), locator=address,
                     value=real.value if reduced else Value.point_of(raw),
                     derivation=replace(real.derivation, parameters=(("original", replace(
                         original, locator=address,
                     )),)) if reduced else None)
    experiment = F.tabulation_experiment(experiment_id=real.experiment_id)
    quantity = Quantity.FE3_FE2_RATIO
    if route == "borisov-real-oxygen":
        target = real
    elif route.startswith("scalar-unit-"):
        unit = route.removeprefix("scalar-unit-")
        input_address = replace(address, note="column=run pressure")
        control = Located(State.of(Decimal("25000000")), replace(address, note="column=original pressure"))
        original_address = replace(address, note="column=result")
        original = Located(
            State.of(Decimal("400")), located_printed_cell(original_address, "400", "bar"),
        )
        target = replace(
            target, locator=original_address, provenance=None, point_conditions={"total_pressure_Pa": control},
            identity=replace(target.identity, total_pressure_Pa=control.state),
            derivation=Derivation(
                "pressure correction", (), (("original", original), ("original_total_pressure_Pa", control)), "1",
            ),
        )
        scale = BAR_PA_DECIMAL if unit != "MPa" else Decimal("1000000")
        payload = to_plain(experiment)
        payload["pressure_environment"]["total_pressure_Pa"] = {
            "state": {"tag": "value", "value": {"kind": "point", "point": str(400 * scale)}},
            "as_published": {"value": "400", "units": unit},
            "locator": to_plain(input_address),
        }
        experiment = experiment_from_plain(payload)
        assert _printed_cell(experiment.pressure_environment.total_pressure_Pa).unit == unit
    elif route.startswith("interval-unit-"):
        unit = route.removeprefix("interval-unit-")
        control = Located(State.of(Decimal("25000000")), replace(address, note="column=original pressure"))
        original_address = replace(address, note="column=result")
        original = Located(
            State.of(Value(ValueKind.INTERVAL, interval_low=Decimal("400"), interval_high=Decimal("900"))),
            located_printed_cell(original_address, "400 to 900", "bar"),
        )
        target = replace(
            target, locator=original_address, provenance=None, point_conditions={"total_pressure_Pa": control},
            identity=replace(target.identity, total_pressure_Pa=control.state),
            derivation=Derivation(
                "pressure correction", (), (("original", original), ("original_total_pressure_Pa", control)), "1",
            ),
        )
        scale = BAR_PA_DECIMAL if unit != "MPa" else Decimal("1000000")
        payload = to_plain(experiment)
        payload["pressure_environment"]["total_pressure_Pa"] = {
            "state": {"tag": "value", "value": {
                "kind": "interval", "interval_low": str(400 * scale), "interval_high": str(900 * scale),
            }},
            "as_published": {"low": "400", "high": "900", "units": unit},
            "as_printed": "400 to 900", "locator": to_plain(input_address),
        }
        experiment = experiment_from_plain(payload)
        assert _printed_cell(experiment.pressure_environment.total_pressure_Pa).unit == unit
    elif route == "pressure-interval":
        raw_interval = {
            "kind": "interval", "interval_low": "400", "interval_high": "900", "approximate": False,
        }
        payload = {
            "state": {"tag": "value", "value": raw_interval},
            "locator": to_plain(input_address), "units": "bar", "as_printed": "400 to 900",
        }
        condition = _point_condition_from_plain(payload, key="P_total_bar", retain_print=True)
        if reduced:
            # The reviewer's old record only retains the typed range and address.
            condition = replace(condition, locator=input_address)
        else:
            printed = _printed_cell(condition)
            assert (printed.value, printed.unit) == ("400 to 900", "bar")
        control = Located(State.of(Decimal("25000000")), replace(address, note="column=original pressure"))
        target_value = real.value if reduced else Value(
            ValueKind.INTERVAL, interval_low=Decimal("400"),
            interval_high=Decimal("900" if equal else "800"),
        )
        provenance = None
        if not reduced:
            selected = SourceSelection(target_value, field_name="result")
            provenance = _with_target_print(None, selected, {"result": {
                "kind": "interval", "as_printed": "400 to 900" if equal else "400 to 800",
                "locator": to_plain(address),
            }}, "bar", target.identity)
        target = replace(
            target, value=target_value, provenance=provenance,
            point_conditions={"total_pressure_Pa": control, "P_total_bar": condition},
            identity=replace(target.identity, total_pressure_Pa=control.state),
            derivation=Derivation(
                "pressure correction", (), (("original_total_pressure_Pa", control),), "1",
            ),
        )
        experiment = None
    elif route in {"condition-value", "normalised-target-address"}:
        target = replace(target, point_conditions={**target.point_conditions, "fO2_log": operands})
        if route == "normalised-target-address":
            target = replace(
                target, identity=replace(target.identity, fO2_Pa=State.of(log10_fo2_to_pa(operands.state.value))),
                derivation=replace(target.derivation, parameters=(
                    ("original", replace(original, locator=replace(address, note="column=raw"))),
                )),
            )
    elif route in {"experiment-log-oxygen", "independent-log-oxygen"}:
        independent_oxygen = route == "independent-log-oxygen"
        point_oxygen = {"fO2_log": real.point_conditions["fO2_log"]} if independent_oxygen else {}
        projected_oxygen = (
            real.identity.fO2_Pa if independent_oxygen
            else State.of(log10_fo2_to_pa(operands.state.value))
        )
        target = replace(
            target,
            point_conditions=point_oxygen,
            identity=replace(
                target.identity, total_pressure_Pa=State.of(BAR_PA_DECIMAL), fO2_Pa=projected_oxygen,
            ),
        )
        experiment = replace(experiment, conditions={"fO2_log": operands})
    elif route in {"celsius-operand", "composition-operand", "own-condition-address"}:
        if route == "celsius-operand":
            field, projected = "temperature_K", State.of(Decimal("1473.15"))
            relation, unit = "celsius_to_kelvin", "K"
            operands = replace(operands, state=State.of(Decimal("1200")))
        elif route == "composition-operand":
            field, projected = "composition", target.identity.composition
            relation, unit = "composition closure", "1"
        else:
            field, projected = "total_pressure_Pa", State.of(Decimal("25000000"))
            relation, unit = "other transform", "Pa"
            operands = replace(operands, locator=replace(input_address, record="another run"))
        projection_address = input_address if route == "own-condition-address" else replace(input_address, note=None)
        condition = Located(projected, projection_address, Derivation(relation, (), (("original", operands),), unit))
        target = replace(target, point_conditions={field: condition},
                         identity=replace(target.identity, **{field: projected}))
        experiment = None
    elif route == "derivation-operand":
        condition = Located(State.of(Decimal("25000000")), replace(address, record="another run"),
                            Derivation("operand transform", (), (("input", operands),), "Pa"))
        target = replace(target, point_conditions={"total_pressure_Pa": condition},
                         identity=replace(target.identity, total_pressure_Pa=condition.state))
    elif route in {"experiment-control", "experiment-correction"}:
        pressure = operands
        if route == "experiment-control":
            target = replace(target, identity=replace(target.identity, total_pressure_Pa=pressure.state))
        else:
            original_pressure = Located(State.of(Decimal("25000000")), Locator(page=3, record="old"))
            target = replace(
                target,
                point_conditions={"total_pressure_Pa": original_pressure},
                identity=replace(target.identity, total_pressure_Pa=original_pressure.state),
                derivation=Derivation("pressure correction", (), (
                    ("original_total_pressure_Pa", original_pressure),
                ), "1"),
            )
            pressure = Located(State.of(Decimal("100000000")), Locator(page=4, record="run"))
        pressure = replace(pressure, state=State.of(Value.point_of(pressure.state.value)))
        experiment = replace(experiment, pressure_environment=replace(
            experiment.pressure_environment, total_pressure_Pa=pressure,
        ))
    else:
        quantity = Quantity.FUGACITY
        target = replace(target, identity=replace(
            F.psat_identity("O2"), quantity=State.of(quantity),
            reservoir=None, total_pressure_Pa=None,
        ), point_conditions={})
        control = replace(operands, state=State.of(Value.point_of(operands.state.value)))
        experiment = replace(experiment, fO2_control=FO2Control(
            State.of(FO2Channel.COMMANDED), oxygen_partial_pressure_Pa=control,
        ))
    view, run, notices = score_module._redox_input_view(target, quantity, experiment)
    if route == "imposed-control":
        prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, target, experiment=experiment, isolated=False)
        assert "target_is_imposed_control" not in score_module.flagged_strata(prediction.notices)
        assert (run.fO2_control.oxygen_partial_pressure_Pa is None) is matches
        assert prediction.execution.call_evidence != "experiment.fO2_control"
        if matches:
            expected = (
                NoticeKind.CONDITION_EXCLUDED_AMBIGUOUS_TARGET_CELL if column is None
                else NoticeKind.CONDITION_EXCLUDED_TARGET_DEPENDENCY
            )
            assert [notice.kind for notice in notices] == [expected]
            assert prediction.refusal_reason is None
            assert any(notice.policy and notice.policy.id == "DP-010" for notice in prediction.notices)
        else:
            assert not notices
            resolved = resolve_row_fo2(run, None, view, quantity=Quantity.FUGACITY)
            assert resolved is not None and resolved.po2_bar is not None
            assert resolved.route == "dp010_ambient_air_unprinted_atmosphere"
            assert prediction.refusal_reason is None
            assert prediction.value == (
                Decimal(str(resolved.po2_bar)) * score_module.PA_PER_BAR_DEC
            )
            assert any(notice.policy and notice.policy.id == "DP-010" for notice in prediction.notices)
    elif route == "borisov-real-oxygen":
        assert view.point_conditions["fO2_log"].state.value == Decimal("-0.68")
        assert not notices
    elif route == "experiment-correction":
        pressure_bar, _, _, invalid = score_module._resolve_score_total_pressure(
            view.identity, quantity, observation=view, experiment=run,
        )
        assert (pressure_bar, invalid) == (1000, None)
        assert [n.kind for n in notices] == [NoticeKind.CONDITION_EXCLUDED_ORIGINAL_RUN_MISMATCH]
    elif route == "pressure-interval":
        bar, _, notice, invalid = score_module._resolve_score_total_pressure(
            view.identity, quantity, observation=view, experiment=run,
        )
        assert invalid is None
        assert ("P_total_bar" not in view.point_conditions) is matches
        if matches:
            assert (bar, notice) == (250.0, None)
            expected = (NoticeKind.CONDITION_EXCLUDED_TARGET_DEPENDENCY if column else
                        NoticeKind.CONDITION_EXCLUDED_AMBIGUOUS_TARGET_CELL)
        else:
            assert bar == 600.0 and notice.policy.id == "DP-114"
            expected = NoticeKind.CONDITION_EXCLUDED_ORIGINAL_RUN_MISMATCH
        assert [n.kind for n in notices] == [expected]
    elif route.startswith("interval-unit-"):
        bar, _, notice, invalid = score_module._resolve_score_total_pressure(
            view.identity, quantity, observation=view, experiment=run,
        )
        assert invalid is None
        assert (not run.pressure_environment.total_pressure_Pa.state.is_value) is matches
        if matches:
            assert (bar, notice) == (250.0, None)
            expected = (NoticeKind.CONDITION_EXCLUDED_TARGET_DEPENDENCY if column else
                        NoticeKind.CONDITION_EXCLUDED_AMBIGUOUS_TARGET_CELL)
        else:
            assert bar == (6000.0 if unit == "MPa" else 600.0) and notice.policy.id == "DP-114"
            expected = NoticeKind.CONDITION_EXCLUDED_ORIGINAL_RUN_MISMATCH
    elif route.startswith("scalar-unit-"):
        bar, _, notice, invalid = score_module._resolve_score_total_pressure(
            view.identity, quantity, observation=view, experiment=run,
        )
        assert invalid is None
        assert run.pressure_environment.total_pressure_Pa.state.is_value is (not matches)
        if matches:
            assert (bar, notice) == (250.0, None)
            expected = NoticeKind.CONDITION_EXCLUDED_AMBIGUOUS_TARGET_CELL
        else:
            assert bar == (4000.0 if unit == "MPa" else 400.0)
            assert notice is None
            expected = NoticeKind.CONDITION_EXCLUDED_ORIGINAL_RUN_MISMATCH
        from tests.battery.census_cvpress_round18_round20 import actual_engine_request

        backend_request = actual_engine_request(
            score_module, target, experiment, None,
        )
        assert backend_request[0] == "backend_call", backend_request
        assert backend_request[1] == pytest.approx(bar)
        assert [n.kind for n in notices] == [expected]
    elif route == "independent-log-oxygen":
        assert not run.conditions["fO2_log"].state.is_value
        assert view.identity.fO2_Pa == real.identity.fO2_Pa
        assert view.point_conditions["fO2_log"] == real.point_conditions["fO2_log"]
        assert [n.kind for n in notices] == [NoticeKind.CONDITION_EXCLUDED_TARGET_DEPENDENCY]
    else:
        if route == "experiment-control":
            retained = run.pressure_environment.total_pressure_Pa.state.is_value
            assert (view.identity.total_pressure_Pa is None) is matches
        elif route == "experiment-log-oxygen":
            retained = run.conditions["fO2_log"].state.is_value
            assert view.identity.fO2_Pa is None
            prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, target, experiment=experiment, isolated=False)
            assert prediction.value == Decimal("1.8449575445556925")
            assert any(n.policy and n.policy.id == "DP-010" for n in prediction.notices)
        elif route in {"celsius-operand", "composition-operand", "own-condition-address"}:
            retained = field in view.point_conditions
            assert getattr(view.identity, field) is None
        else:
            field = "fO2_log" if route in {"condition-value", "normalised-target-address"} else "total_pressure_Pa"
            retained = field in view.point_conditions
            if route == "normalised-target-address":
                assert view.identity.fO2_Pa is None
        assert retained is not matches
        expected = (NoticeKind.CONDITION_EXCLUDED_AMBIGUOUS_TARGET_CELL if column is None
                    else NoticeKind.CONDITION_EXCLUDED_TARGET_DEPENDENCY)
        assert [n.kind for n in notices] == ([expected] if matches else [])


def test_melts_fe_redox_uses_dp010_without_independent_oxygen(monkeypatch):
    row4 = _without_printed_fo2(_borisov_row4())
    calls = _patch_melts_cell(
        monkeypatch,
        lambda _handle: _ok_cell(
            liquid_composition_wt_pct={"FeO": 9.0, "Fe2O3": 1.0},
        ),
    )
    expected = fe3_fe2_ratio_from_oxide_wt_pct(Decimal("1.0"), Decimal("9.0"))
    alphamelts = predict_with_engine(Engine.ALPHAMELTS, row4, isolated=False)
    assert alphamelts.value is not None
    assert alphamelts.refusal_reason is None
    assert alphamelts.value == expected
    assert alphamelts.identity is not None
    assert alphamelts.identity.fO2_Pa is not None
    assert alphamelts.identity.fO2_Pa.is_value
    assert any(notice.policy and notice.policy.id == "DP-010" for notice in alphamelts.notices)
    assert not any(
        notice.kind is NoticeKind.FO2_FROM_PRINTED_FERRIC_RATIO
        for notice in alphamelts.notices
    )
    assert len(calls) == 1
    admitted_pa = alphamelts.identity.fO2_Pa.value
    assert isinstance(admitted_pa, Decimal) and admitted_pa > 0.0

    thermoengine = predict_with_engine(Engine.THERMOENGINE, row4, isolated=False)
    assert thermoengine.value == expected
    assert thermoengine.refusal_reason is None
    assert thermoengine.identity is not None
    assert thermoengine.identity.fO2_Pa is not None
    assert thermoengine.identity.fO2_Pa.is_value
    assert len(calls) == 2
    assert thermoengine.identity.fO2_Pa.value == admitted_pa
    for call in calls:
        assert call["po2"].mode == "commanded"
        assert call["po2"].po2_bar == pytest.approx(
            float(admitted_pa / BAR_PA_DECIMAL)
        )
        assert call["physical_pressure_bar"] == pytest.approx(1.01325)
    assert calls[1]["po2"].mode == "commanded"
    assert calls[1]["po2"].po2_bar > 0.0
    assert calls[1]["physical_pressure_bar"] == pytest.approx(1.01325)


def test_melts_accepts_dp010_when_handle_takes_imposed_oxygen(monkeypatch):
    """A non-intrinsic MELTS handle receives the shared DP-010 decision."""

    row4 = _without_printed_fo2(_borisov_row4())
    calls = []

    def _open(name):
        return SimpleNamespace(
            name=name,
            available=True,
            unavailable_reason=None,
            backend=object(),
            supports_intrinsic_fo2=False,
            takes_fo2=True,
        )

    def _cell(handle, pot, **kwargs):
        calls.append({"handle": handle, "pot": pot, **kwargs})
        return _ok_cell(
            fe_redox_split={"FeO_wt_pct": 9.0, "Fe2O3_wt_pct": 1.0},
        )

    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.open_battery_engine",
        _open,
    )
    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.equilibrate_cell",
        _cell,
    )
    prediction = predict_with_engine(Engine.ALPHAMELTS, row4, isolated=False)
    assert prediction.value == fe3_fe2_ratio_from_oxide_wt_pct(
        Decimal("1.0"), Decimal("9.0")
    )
    assert len(calls) == 1
    assert calls[0]["po2"].mode == "commanded"
    assert calls[0]["po2"].po2_bar is not None
    oxygen = [
        notice for notice in prediction.notices if notice.origin == "fo2_ladder"
    ]
    assert len(oxygen) == 1
    assert oxygen[0].kind is NoticeKind.FO2_DEFAULT_AMBIENT_AIR_UNPRINTED_ATMOSPHERE
    assert any(notice.policy and notice.policy.id == "DP-010" for notice in oxygen)
    assert Quantity.FE3_FE2_RATIO in oxygen[0].affected_quantities
    assert "pO2=0.21 atm" in oxygen[0].reason
    selected = score_module._selected_shared_ladder_oxygen(prediction)
    assert selected is not None
    _oxygen_pa, tier, _physics_rung, route = selected
    assert tier == 4
    assert route == "dp010_ambient_air_unprinted_atmosphere"
    assert "kress_inverse" not in route


def test_melts_fe_redox_commissioning_notice_is_the_only_extrapolated_flag(monkeypatch):
    row4 = _borisov_row4()
    _patch_melts_cell(
        monkeypatch,
        lambda _handle: _ok_cell(
            fe_redox_split={"FeO_wt_pct": 9.0, "Fe2O3_wt_pct": 1.0},
            authority="extrapolated",
            certified_band={"temperature_K": [1473.15, 1903.15]},
            notices=[
                {
                    "kind": "out_of_certified_band",
                    "authority": "extrapolated",
                    "reason": "melts above the certified band",
                    "certified_band": {"temperature_K": [1473.15, 1903.15]},
                }
            ],
        ),
    )
    prediction = predict_with_engine(Engine.THERMOENGINE, row4, isolated=False)
    assert prediction.value is not None
    assert prediction.authority is Authority.EXTRAPOLATED
    extrapolated = [
        notice
        for notice in prediction.notices
        if notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
    ]
    assert len(extrapolated) == 1
    assert any(
        notice.kind is NoticeKind.ASSUMED_PRESSURE
        and notice.policy is not None
        and notice.policy.id == "DP-001"
        for notice in prediction.notices
    )


def test_melts_fe_redox_timeout_is_attempted_unavailable(monkeypatch):
    row4 = _borisov_row4()
    _patch_melts_cell(
        monkeypatch,
        lambda _handle: _ok_cell(
            status="refusal",
            refusal_reason="engine_timeout",
            engine_reason="equilibrate exceeded hard timeout",
        ),
    )
    prediction = predict_with_engine(Engine.ALPHAMELTS, row4, isolated=False)
    assert prediction.value is None
    assert prediction.refusal_reason is RefusalReason.ATTEMPTED_UNAVAILABLE
    assert prediction.refusal_detail["refusal_reason"] == "engine_timeout"


def test_engines_without_a_ferric_split_do_not_equilibrate(monkeypatch):
    row4 = _borisov_row4()

    def _boom(*_args, **_kwargs):
        raise AssertionError("fe redox must not open or equilibrate this engine")

    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.open_battery_engine",
        _boom,
    )
    monkeypatch.setattr(
        "simulator.diagnostic_helpers.binary_pot_battery.equilibrate_cell",
        _boom,
    )
    for engine in (Engine.MAGEMIN, Engine.VAPOROCK, Engine.NASA_CEA_9):
        prediction = predict_with_engine(engine, row4)
        assert prediction.value is None
        assert prediction.refusal_reason is RefusalReason.ENGINE_DOES_NOT_REPORT_FE_REDOX
        assert prediction.coefficient_sources == (
            "Kress and Carmichael 1991, doi:10.1007/BF00307328",
        )
        assert prediction.refusal_detail == {
            "reason": "engine_does_not_report_fe_redox",
            "engine": engine.value,
            "detail": (
                "no fixed-T/fO2/composition ferric output without "
                "phase-equilibrium execution"
            ),
        }
    kress = predict_with_engine(Engine.INTERNAL_ANALYTICAL, row4)
    assert kress.refusal_reason is None
    assert kress.value is not None
