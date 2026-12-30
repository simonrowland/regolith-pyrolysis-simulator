from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from simulator.battery import score
from simulator.battery.enums import (
    AdmissionStatus,
    AmountBasis,
    Authority,
    Engine,
    EvidenceClass,
    ExecutionState,
    FO2Channel,
    Fo2Mode,
    MethodToken,
    NoticeKind,
    Phase,
    Quantity,
    Rail,
    RefusalReason,
    ResidualStatus,
)
from simulator.battery.records import Composition, State, SweepGas
from simulator.battery.score import (
    FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION,
    FLAGGED_STRATUM_REFERENCE_POLYMORPH_INFERRED,
    FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
    FLAGGED_STRATUM_STATED_DEFAULT,
    ScoreContext,
    _measured_residuals,
    flagged_strata,
    fusion_comparison_reference,
    headline_rows,
    score_store,
)
from simulator.battery.waypoints import GapReason, oxygen_condition
from tests.battery.test_migrate import _migrate_real_extract
from tests.battery.test_waypoints import _bench


@pytest.mark.parametrize(
    ("filename", "observation_selectors", "page", "pdf_page_index", "published_page"),
    [
        (
            "kume-2000-cao-activities.yaml",
            ("kume_2000_table2_sample_101",),
            2,
            1,
            562,
        ),
        (
            "ohta-1996-cao-mgo-al2o3-activities.yaml",
            (
                "ohta_1996_al2o3_activity_mgo_spinel_saturation_1873",
                "ohta_1996_al2o3_activity_mgo_spinel_saturation_1823",
                "ohta_1996_al2o3_activity_ca2_spinel_saturation_1873",
                "ohta_1996_al2o3_activity_ca2_spinel_saturation_1823",
            ),
            1,
            0,
            983,
        ),
        (
            "seki-2011-ca-o-solubility-fe-cao-al2o3.yaml",
            ("seki_2011_table3_calculated_a_CaO",),
            2,
            1,
            1370,
        ),
    ],
)
def test_printed_quench_equilibration_reaches_melt_activity_rows(
    tmp_path: Path,
    filename: str,
    observation_selectors: tuple[str, ...],
    page: int,
    pdf_page_index: int,
    published_page: int,
) -> None:
    migrated = _migrate_real_extract(tmp_path, filename)
    observations = [
        observation
        for observation in migrated.observations.values()
        if any(
            selector in observation.observation_id
            and (
                filename == "seki-2011-ca-o-solubility-fe-cao-al2o3.yaml"
                or observation.observation_id.endswith(f"::{selector}")
            )
            for selector in observation_selectors
        )
    ]
    assert observations
    for observation in observations:
        experiment = migrated.experiments[observation.experiment_id]
        assert experiment.method.is_value
        assert experiment.method.value is MethodToken.QUENCH_EQUILIBRATION
        assert experiment.locator is not None
        assert experiment.locator.page == page
        assert experiment.locator.pdf_page_index == pdf_page_index
        assert experiment.locator.published_page == published_page
        assert experiment.locator.paragraph

    context = ScoreContext(
        works=migrated.works,
        experiments=migrated.experiments,
        observations=migrated.observations,
        benches=migrated.benches,
    )
    residuals, _ = score_store(
        context, rail=Rail.MELT_ACTIVITY, engines=(Engine.INTERNAL_ANALYTICAL,)
    )
    target_ids = {observation.observation_id for observation in observations}
    scored = {residual.reference: residual for residual in residuals}
    assert target_ids <= scored.keys()
    assert all(
        residual.refusal is None or residual.refusal.reason.value != "method_unknown"
        for residual in (scored[reference] for reference in target_ids)
    )
    if filename == "kume-2000-cao-activities.yaml":
        observation = observations[0]
        assert observation.identity.composition.is_value
        assert not any(
            notice.stated_default and notice.stated_default.axis == "composition"
            for row in residuals if row.reference == observation.observation_id
            for notice in row.notices
        )
        experiment = migrated.experiments[observation.experiment_id]
        oxygen = oxygen_condition(experiment, _bench(), observation)
        assert oxygen.selected is None
        assert oxygen.absence is not None
        assert oxygen.absence.reason is GapReason.MISSING_EVIDENCE
        converted = fusion_comparison_reference(
            observation, engine=Engine.INTERNAL_ANALYTICAL
        )
        assert converted.identity.reference_state is not None
        assert converted.identity.reference_state.is_value
        # d-338: CaO(s) with no polymorph is the only JANAF solid (lime).
        # The liquid activity is the pre-d-165 fusion pin of the printed
        # 0.000228. The record itself stays unknown.
        assert observation.value.point == Decimal("0.000228")
        assert (
            observation.identity.reference_state.value.endmember.polymorph.is_unknown
        )
        assert converted.identity.reference_state.value.endmember.phase.value is Phase.L
        assert converted.value.point == Decimal(
            "0.00002451128698546067397078399944"
        )
        assert any(
            notice.reason.startswith(
                'reference_polymorph_inferred_stable_phase:'
                '{"comparison_phase": null, "comparison_table_id": null, '
                '"phase": "lime", "sizing_dex": "not sized", "table_id": "Ca-027"}'
            )
            for notice in converted.notices
        )
        own_row = scored[observation.observation_id]
        assert own_row.numeric is not None
        assert own_row.status is ResidualStatus.NO_BAND
        assert own_row.refusal is not None
        assert own_row.refusal.reason is not RefusalReason.IDENTITY_INCOMPLETE
        assert own_row.refusal.detail["reason"] == "conversion_uncertainty_unprinted"
        assert any(
            notice.reason.startswith("reference_polymorph_inferred_stable_phase:")
            for notice in own_row.notices
        )


def test_rein_chipman_quote_flags_unknown_method(tmp_path: Path) -> None:
    migrated = _migrate_real_extract(tmp_path, "kume-2000-cao-activities.yaml")
    observation = next(
        row
        for row in migrated.observations.values()
        if row.observation_id.endswith("::kume_2000_table4_sample_301_sio2_activity")
    )
    experiment = migrated.experiments[observation.experiment_id]
    assert not experiment.method.is_value

    context = ScoreContext(
        works=migrated.works,
        experiments=migrated.experiments,
        observations=migrated.observations,
        benches=migrated.benches,
    )
    residuals, _ = score_store(
        context, rail=Rail.MELT_ACTIVITY, engines=(Engine.INTERNAL_ANALYTICAL,)
    )
    residual = next(row for row in residuals if row.reference == observation.observation_id)
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.score_eligible is False
    assert flagged_strata(residual.notices) == (
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
        FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION,
        FLAGGED_STRATUM_REFERENCE_POLYMORPH_INFERRED,
    )
    method_notice = next(
        notice
        for notice in residual.notices
        if notice.kind is NoticeKind.UNVERIFIED_APPARATUS
    )
    assert method_notice.reason.startswith("method_unknown:")
    headline = next(
        row
        for row in headline_rows(
            (residual,), context=context, engines=(Engine.INTERNAL_ANALYTICAL,)
        )
        if row["rail"] == residual.rail.value
    )
    assert headline["n"] == 0
    assert any(
        notice.reason.startswith("reference_polymorph_inferred_stable_phase:")
        for notice in residual.notices
    )


def test_kume_own_experiments_keep_published_deoxidized_argon_control(
    tmp_path: Path,
) -> None:
    migrated = _migrate_real_extract(tmp_path, "kume-2000-cao-activities.yaml")
    experiments = {
        experiment.experiment_id.rsplit("::", 1)[-1]: experiment
        for experiment in migrated.experiments.values()
    }
    own_experiments = (
        "kume-2000-table2-1823k",
        "kume-2000-table3-1873k",
        "kume-2000-table4-1873k",
    )

    for experiment_id in own_experiments:
        experiment = experiments[experiment_id]
        assert experiment.fO2_control is not None
        control = experiment.fO2_control
        assert control.channel.is_value
        assert control.channel.value is FO2Channel.GAS_MIX
        assert control.oxygen_partial_pressure_Pa is not None
        assert control.oxygen_partial_pressure_Pa.state.is_unknown
        assert control.oxygen_partial_pressure_Pa.state.reason == "not_published"
        assert control.oxygen_partial_pressure_Pa.locator is not None
        assert control.oxygen_partial_pressure_Pa.locator.published_page == 555

        environment = experiment.pressure_environment
        assert environment.total_pressure_Pa is not None
        assert environment.total_pressure_Pa.state.is_unknown
        assert environment.total_pressure_Pa.state.reason == "not_published"
        sweep = environment.sweep_gas
        assert sweep.state.is_value
        assert isinstance(sweep.state.value, SweepGas)
        assert sweep.state.value.species == "Ar"
        assert sweep.state.value.flow_sccm.is_unknown
        assert sweep.state.value.flow_sccm.reason == "not_published"
        assert sweep.state.value.partial_pressure_Pa.is_unknown
        assert sweep.state.value.partial_pressure_Pa.reason == "not_published"
        assert sweep.locator is not None
        assert sweep.locator.published_page == 555
        assert '"equilibrated under a deoxidized argon atmosphere"' in sweep.locator.note

    own_experiment_ids = {experiment.experiment_id for experiment in experiments.values()
                          if experiment.experiment_id.rsplit("::", 1)[-1] in own_experiments}
    linked_observations = [
        observation
        for observation in migrated.observations.values()
        if observation.experiment_id in own_experiment_ids
    ]
    assert linked_observations
    for observation in linked_observations:
        experiment = migrated.experiments[observation.experiment_id]
        oxygen = oxygen_condition(experiment, _bench(), observation)
        assert oxygen.selected is None
        assert oxygen.absence is not None
        assert oxygen.absence.reason is GapReason.MISSING_EVIDENCE

    excluded_experiments = (
        "kume-2000-table1-1823k",
        "kume-2000-table1-1873k",
        "kume-2000-table4-rein-chipman-1873k",
    )
    for experiment_id in excluded_experiments:
        assert experiments[experiment_id].fO2_control is None


def test_derived_slag_disclosed_in_both_activity_modes(tmp_path: Path) -> None:
    migrated = _migrate_real_extract(tmp_path, "di-donato-granati-2000.yaml")
    context = ScoreContext(
        works=migrated.works,
        experiments=migrated.experiments,
        observations=migrated.observations,
        benches=migrated.benches,
    )
    rows, _ = score_store(
        context, rail=Rail.MELT_ACTIVITY, engines=(Engine.INTERNAL_ANALYTICAL,)
    )
    assert {(row.reference, row.fo2_mode) for row in rows} == {
        (reference, mode)
        for reference in migrated.observations
        for mode in (Fo2Mode.SHARED_LADDER, Fo2Mode.ENGINE_INTRINSIC)
    }
    for row in rows:
        assert row.numeric is not None
        defaults = [
            n for n in row.notices
            if n.kind is NoticeKind.STATED_DEFAULT and n.stated_default.axis == "composition"
        ]
        assert len(defaults) == 1
        notice = defaults[0]
        point = migrated.observations[row.reference].point_conditions["composition"]
        assert point.locator.note in notice.reason
        assert "master-slag oxide ratios conserved" in notice.reason
        assert "final-slag mass percent" in notice.reason
        assert f"Table {point.locator.table} row " in notice.reason
        assert FLAGGED_STRATUM_STATED_DEFAULT in flagged_strata((notice,))
    assert not _measured_residuals(rows, context)


@pytest.mark.parametrize(
    ("point_basis", "identity_basis"),
    [
        ("derived_composition", "printed_oxides"),
        ("derived_composition", None),
        ("printed_oxides", "derived_composition"),
        ("derived_composition", "derived_composition"),
        (None, "derived_composition"),
    ],
)
def test_activity_notice_follows_selected_point(tmp_path, point_basis, identity_basis):
    from simulator.battery.generators.bench import activity_request_for_engine

    migrated = _migrate_real_extract(tmp_path, "di-donato-granati-2000.yaml")
    row, other = list(migrated.observations.values())[:2]
    point = row.point_conditions["composition"]
    identity = (
        State.of(replace(other.identity.composition.value, basis=identity_basis))
        if identity_basis else None
    )
    state = (
        State.of(replace(point.state.value, basis=point_basis))
        if point_basis else State.unknown("invalid row composition")
    )
    row = replace(
        row,
        identity=replace(row.identity, composition=identity),
        point_conditions={**row.point_conditions, "composition": replace(point, state=state)},
    )
    request = activity_request_for_engine(
        migrated.experiments[row.experiment_id],
        fusion_comparison_reference(row, engine=Engine.INTERNAL_ANALYTICAL),
        Engine.INTERNAL_ANALYTICAL.value,
    )
    context = ScoreContext(
        migrated.works, migrated.experiments, {row.observation_id: row}, benches=migrated.benches
    )
    rows, _ = score_store(context, rail=Rail.MELT_ACTIVITY, engines=(Engine.INTERNAL_ANALYTICAL,))
    assert rows
    if point_basis is None:
        assert request.payload is None
        assert all(r.refusal and r.numeric is None for r in rows)
    else:
        assert request.payload["composition_mol"] == {
            name: float(amount) for name, amount in point.state.value.components
        }
        if identity_basis is None:
            # The request consumes the point before comparison checks identity.
            assert all(r.execution.state is ExecutionState.PRODUCED for r in rows), rows
            assert all(r.refusal and "identity_equal" in r.exclusions for r in rows), rows
        else:
            assert all(r.numeric is not None for r in rows)
    for residual in rows:
        defaults = [
            n for n in residual.notices
            if n.stated_default and n.stated_default.axis == "composition"
        ]
        if point_basis == "derived_composition":
            assert len(defaults) == 1
            assert point.locator.note in defaults[0].reason
        else:
            assert not defaults


def test_shornikov_figure_activity_defaults_are_scoring_only(tmp_path, monkeypatch):
    migrated = _migrate_real_extract(tmp_path, "shornikov-2016-cao-mgo-silicate.yaml")
    rows = [
        row for row in migrated.observations.values()
        if "_SiO2_rein1965_activity::" in row.observation_id
    ]
    assert len(rows) == 25
    context = ScoreContext(
        migrated.works,
        migrated.experiments,
        migrated.observations,
        benches=migrated.benches,
    )
    # Green lacks located mole fractions. Exercise the series point route
    # with a synthetic ternary melt until the printed compositions land.
    composition = Composition(
        "printed_oxides",
        (("CaO", Decimal("0.2")), ("MgO", Decimal("0.3")), ("SiO2", Decimal("0.5"))),
        AmountBasis.MOLE_FRACTION,
    )
    engine = Engine.INTERNAL_ANALYTICAL

    def check(row):
        residual, candidate = score.compile_residual(row, engine, context=context)
        assert residual.numeric is not None, residual.refusal
        assert candidate.value.point > 0
        assert not residual.score_eligible
        assert FLAGGED_STRATUM_UNVERIFIED_APPARATUS in flagged_strata(residual.notices)
        method = next(n for n in residual.notices if n.reason.startswith("method_unknown:"))
        assert method.authority is Authority.EXTRAPOLATED
        assert "engine-native equilibrium activity" in method.reason
        assert migrated.experiments[row.experiment_id].method.reason in method.reason
        standard = next(n for n in residual.notices if n.kind is NoticeKind.STATED_DEFAULT)
        assert standard.authority is Authority.EXTRAPOLATED
        assert standard.stated_default.original_reason == row.identity.reference_state.reason
        assert "Raoultian pure liquid SiO2" in standard.stated_default.assumed_value
        assert candidate.identity.reference_state.value.endmember.phase.value is Phase.L
        assert row.identity.reference_state.is_unknown
        return residual

    residuals = []
    for row in rows:
        assert row.evidence.class_.value is EvidenceClass.FIGURE_ONLY
        point = row.point_conditions["composition"]
        if point.state.is_unknown:
            missing, _ = score.compile_residual(row, engine, context=context)
            assert missing.numeric is None
            assert missing.refusal.reason is RefusalReason.INVALID_SOURCE
            assert "composition" in str(missing.refusal.detail["gaps"])
            row = replace(
                row,
                point_conditions={
                    **row.point_conditions,
                    "composition": replace(point, state=State.of(composition)),
                },
            )
        # Store loading can promote an undecided numeric point to admitted.
        # Keep the original pending comparison path covered explicitly.
        row = replace(row, admission=replace(row.admission, status=AdmissionStatus.PENDING))
        residuals.append(check(row))

    assert all(
        entry["n"] == 0
        for entry in headline_rows(residuals, context=context, engines=(engine,))
    )
    monkeypatch.setattr(score, "_method_default_applies", lambda *args, **kwargs: False)
    refused, _ = score.compile_residual(row, engine, context=context)
    assert refused.refusal.reason is RefusalReason.METHOD_UNKNOWN
    with pytest.raises(AssertionError):
        check(row)


def test_unknown_method_coefficients_reach_the_engine_contract():
    sources = {
        "mathieu-2011-na2o-cms-solubility": 24,
        "ostrovski-2000-cao-tio2-sio2": 7,
        "park-2009-tio2-activity-steel-slag": 9,
    }
    context = score.load_score_context(sources=tuple(sources))
    for source, count in sources.items():
        rows = [
            row for row in context.observations.values()
            if row.source_id == source
            and score.quantity_token(row.identity) is Quantity.ACTIVITY_COEFFICIENT
            and row.evidence.class_.value is not EvidenceClass.QUOTED_UNATTRIBUTED
        ]
        assert len(rows) == count
        for row in rows:
            experiment = context.experiments[row.experiment_id]
            assert experiment.method.is_unknown and row.identity.reference_state.is_unknown
            residual, _ = score.compile_residual(row, Engine.OPENIMCC, context=context)
            default = next(n.stated_default for n in residual.notices if n.stated_default)
            assert default.axis == "reference_state"
            assert row.identity.reference_state.reason in default.original_reason
            assert f"Raoultian pure liquid {row.identity.species.formula}" in default.assumed_value
            assert "sample compared as melt" in default.assumed_value
            assert not residual.score_eligible
            if source.startswith("ostrovski"):
                assert residual.numeric is not None
                assert FLAGGED_STRATUM_UNVERIFIED_APPARATUS in flagged_strata(residual.notices)
            else:
                # No parent Na2O coefficient or supported TiO2 output.
                assert residual.refusal.detail["reason"] == (
                    "species_unmatched_in_engine_output"
                    if source.startswith("mathieu")
                    else "outside_supported_species"
                )
