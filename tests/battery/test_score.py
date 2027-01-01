"""v2.1 scorer: score_eligible conjuncts, refusals, IMCC set, pins, determinism.

Expected values come from the schema contract, never from the code under test.
"""

from __future__ import annotations

import ast
import hashlib
import importlib
import inspect
import json
import math
import os
import shutil
import subprocess
import sys
import warnings
from collections import Counter
from collections.abc import Mapping
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Mapping

import pytest
import yaml

from simulator.physical_constants import PA_PER_BAR
from simulator.battery.enums import (
    AdmissionStatus,
    AmountBasis,
    Authority,
    BoundDirection,
    BoundInclusivity,
    Engine,
    EvidenceClass,
    ExecutionState,
    Fo2Mode,
    IdentityEqualKind,
    MethodToken,
    MetricOperation,
    NoticeKind,
    PerBasis,
    Phase,
    PhaseRole,
    Polymorph,
    Quantity,
    QUANTITY_UNITS,
    Rail,
    RefusalReason,
    ResidualExclusionKind,
    ResidualStatus,
    SourceRelation,
    UncertaintyKind,
    ValueKind,
)
from simulator.battery.pins import (
    PinBandRecord,
    PinWidenError,
    assert_never_widen,
    pin_failures,
    tombstone_for_changed_identity,
)
from simulator.battery.identity import (
    Exposure,
    Identity,
    SweepIdentity,
    identity_equal,
    profile_for,
    quantity_token,
    validate_quantity_profile,
)
from simulator.battery.records import (
    Apparatus,
    ApparatusGeometry,
    INITIAL_CHARGE_ONLY_PROXY_FLAG,
    Composition,
    Derivation,
    EngineTrace,
    Experiment,
    Execution,
    Located,
    Notice,
    Observation,
    Residual,
    ResidualExclusion,
    ResidualNumeric,
    DecisionBand,
    Species,
    SourceMethodUncertainty,
    State,
    Uncertainty,
    Value,
)
from simulator.battery.validity import (
    apparatus_geometry_interval_notice,
    effusion_regime_unverified,
    knudsen_effusion_pressure_from_mass_rate,
    run_validity_gates,
    underdetermined_apparatus,
)
from simulator.melt_backend.magemin import MAGEMIN_WORKER_LIFECYCLE_REASONS
import simulator.battery.validity as validity_mod
import simulator.battery.score as score_mod
from simulator.battery.score import (
    SCORE_ELIGIBLE_CONJUNCTS,
    SCORE_ENGINE_SET,
    EligibleConjuncts,
    EnginePrediction,
    ScoreContext,
    SINGLE_CATION_COEFFICIENT_BASIS,
    SINGLE_LIQUID_ENGINES,
    _catalog_score_rows,
    _janaf_pure_solid_table_index,
    _battery_hero_minor_foulant_facets,
    _battery_hero_sio2_mole_fraction,
    _battery_hero_sweet_spot_records,
    _paired_engine_rail_comparisons,
    _residual_engine_observable,
    compile_residual,
    compute_metric,
    dumps_residual_line,
    engines_from_names,
    flagged_stratum_payloads,
    headline_payloads,
    load_score_context,
    measured_engine_rail_records,
    parse_species_formula,
    predict_with_engine,
    resolve_source_relation,
    residual_to_plain,
    score_eligible_from_conjuncts,
    score_store,
)
from simulator.battery.validate import validate_corpus, validate_residual
from tests.battery import factories as F


def _green_conjuncts() -> EligibleConjuncts:
    return EligibleConjuncts(
        status=ResidualStatus.MATCH,
        finite_numeric_point_endpoints=True,
        valid_metric_domain=True,
        reference_measured_evidence=True,
        admission_admitted=True,
        extract_review_permits_use=True,
        validity_gates_pass=True,
        identity_equal=True,
        source_relation_independent_complete_ancestry=True,
        candidate_engine_prediction_authority_allowed=True,
        no_blocking_qualification=True,
        selected_independent_lineage_level=True,
    )


def test_score_eligible_conjuncts_cover_the_spec() -> None:
    assert SCORE_ELIGIBLE_CONJUNCTS == tuple(_green_conjuncts().as_mapping())
    assert score_eligible_from_conjuncts(_green_conjuncts()) is True


@pytest.mark.parametrize("conjunct", SCORE_ELIGIBLE_CONJUNCTS)
def test_score_eligible_conjunct_red_then_green(conjunct: str) -> None:
    green = _green_conjuncts()
    mapping = green.as_mapping()
    assert mapping[conjunct] is True
    # Mutate the named conjunct off. status is ResidualStatus, not a bool.
    if conjunct == "status_match_or_mismatch":
        red = replace(green, status=ResidualStatus.REFUSED)
    else:
        field = conjunct
        red = replace(green, **{field: False})
    assert score_eligible_from_conjuncts(red) is False
    assert conjunct in red.exclusions()
    assert score_eligible_from_conjuncts(green) is True


def test_retired_imcc_engines_are_excluded_from_score_set() -> None:
    assert SCORE_ENGINE_SET == (
        Engine.VAPOROCK,
        Engine.ALPHAMELTS,
        Engine.THERMOENGINE,
        Engine.MAGEMIN,
        Engine.OPENIMCC,
        Engine.INTERNAL_ANALYTICAL,
        Engine.NASA_CEA_9,
        Engine.CATALOG_EVALUATOR,
    )
    assert {engine.value for engine in SCORE_ENGINE_SET}.isdisjoint(
        {"imcc_sf04", "imcc_sf04_ext"}
    )
    from simulator.battery import score as score_mod

    tree = ast.parse(inspect.getsource(score_mod))
    assignment = None
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == "SCORE_ENGINE_SET":
            assignment = node.value
            break
        if isinstance(node, ast.Assign):
            if any(getattr(t, "id", None) == "SCORE_ENGINE_SET" for t in node.targets):
                assignment = node.value
                break
    assert assignment is not None
    src = ast.dump(assignment)
    assert "resolve_backend" not in src
    assert "Call" not in src
    assert engines_from_names(["nasa_cea_9"]) == (Engine.NASA_CEA_9,)
    assert engines_from_names(["catalog_evaluator"]) == (Engine.CATALOG_EVALUATOR,)


def test_engine_payload_source_precedence_and_residual_key_tokens_are_pinned() -> None:
    from simulator.battery.score import _engine_from_payload

    assert _engine_from_payload(
        {
            "candidate_request": {"engine": Engine.OPENIMCC.value},
            "candidate": "engine:vaporock",
            "key": "row::T=1500::p_sat::vapour::thermoengine",
        }
    ) == Engine.OPENIMCC.value
    assert _engine_from_payload(
        {
            "candidate": "engine:vaporock",
            "key": "row::T=1500::p_sat::vapour::thermoengine",
        }
    ) == Engine.VAPOROCK.value
    assert _engine_from_payload(
        {"key": "row::T=1500::p_sat::vapour::thermoengine::fo2_mode=shared_ladder"}
    ) == Engine.THERMOENGINE.value
    assert _engine_from_payload({}) == "unknown"


def _rename_janaf_confidence_diagnostic(
    monkeypatch: pytest.MonkeyPatch, flag: object
) -> None:
    flag_type = type(flag)
    diagnostic_property = flag_type.diagnostic
    assert isinstance(diagnostic_property, property)
    render_diagnostic = diagnostic_property.fget
    assert render_diagnostic is not None
    monkeypatch.setattr(
        flag_type,
        "diagnostic",
        property(
            lambda value: render_diagnostic(value).replace(
                "reading=1sigma_default", "interpretation=1sigma_default"
            )
        ),
    )


@pytest.mark.parametrize(
    "cache_name, owner_cache",
    (
        ("_janaf_pure_solid_table_index", _janaf_pure_solid_table_index),
        ("_catalog_score_rows", _catalog_score_rows),
    ),
)
def test_score_lru_cache_keeps_one_wrapper_and_cached_value(
    cache_name: str, owner_cache
) -> None:
    if cache_name == "_catalog_score_rows":
        # This is the only other module that imports this cache by name.
        importlib.import_module("tests.battery.test_catalog_evaluator_battery_engine")

    bindings = {
        f"{module_name}.{cache_name}": binding
        for module_name, module in tuple(sys.modules.items())
        if module is not None
        and (binding := vars(module).get(cache_name)) is not None
        and getattr(binding, "__module__", None) == owner_cache.__module__
    }
    assert f"{owner_cache.__module__}.{cache_name}" in bindings
    assert bindings
    assert all(binding is owner_cache for binding in bindings.values()), bindings

    owner_cache.cache_clear()

    first = owner_cache()
    after_first = owner_cache.cache_info()
    second = owner_cache()
    after_second = owner_cache.cache_info()

    assert second is first
    assert after_second.misses == after_first.misses
    assert after_second.hits == after_first.hits + 1


def test_catalog_public_scoring_path_uses_the_owner_cache() -> None:
    temperature_K = Decimal("180")
    experiment = F.tabulation_experiment(
        experiment_id="catalog-cache-exp",
        work_id="catalog-cache-work",
        T_K=temperature_K,
    )
    observation = F.observation(
        "catalog-cache-reference",
        experiment.experiment_id,
        F.psat_identity("H2O", T_K=temperature_K, reservoir_phase=Phase.CR),
        Decimal("1"),
    )
    owner_cache = _catalog_score_rows
    owner_cache.cache_clear()
    before = owner_cache.cache_info()

    predictions = tuple(
        predict_with_engine(
            Engine.CATALOG_EVALUATOR, observation, experiment=experiment
        )
        for _ in range(2)
    )

    after = owner_cache.cache_info()
    assert all(
        prediction.engine is Engine.CATALOG_EVALUATOR for prediction in predictions
    )
    assert after.misses == before.misses + 1
    assert after.hits == before.hits + 1


def test_catalog_score_rows_share_the_catalog_module_cache() -> None:
    from simulator.vapour_rail import catalog as catalog_mod

    compile_cache = catalog_mod._COMPILE_CACHE
    score_mod._catalog_score_rows.cache_clear()
    rows, error = score_mod._catalog_score_rows()

    assert error is None
    assert rows
    assert catalog_mod._COMPILE_CACHE is compile_cache
    assert all(
        any(
            row.species is species
            for compiled in compile_cache.values()
            for species in compiled.species.values()
        )
        for row in rows
    )


@pytest.mark.parametrize("name", ("imcc_sf04", "imcc_sf04_ext"))
def test_retired_imcc_engines_cannot_be_selected_for_scoring(name: str) -> None:
    from simulator.battery.score import engines_from_names

    with pytest.raises(ValueError, match="retired; use 'openimcc'"):
        engines_from_names((name,))


def _context(work=None, experiment=None, *observations, review=None) -> ScoreContext:
    w = work or F.work()
    exp = experiment or F.tabulation_experiment()
    obs = {o.observation_id: o for o in observations}
    extract_review = {"": review, "janaf-4th": review}
    for item in observations:
        if item.source_id:
            extract_review[item.source_id] = review
    return ScoreContext(
        works={w.work_id: w},
        experiments={exp.experiment_id: exp},
        observations=obs,
        extract_review=extract_review,
        hostname="test",
    )


def _assert_score_store_matches_compile_jsonl(
    context: ScoreContext,
    reference: Observation,
    *,
    engines: tuple[Engine, ...],
    predict=None,
) -> dict[Engine, tuple[Residual, Observation | None]]:
    compiled_rows = {}
    for engine in engines:
        scored, candidates = score_store(
            context,
            engines=(engine,),
            include_diagnostics=False,
            predict=predict,
        )
        assert len(scored) == 1
        scored_residual = scored[0]
        scored_candidate = candidates.get(scored_residual.candidate or "")
        compiled_residual, compiled_candidate = compile_residual(
            reference,
            engine,
            context=context,
            comparison_ids={reference.observation_id},
            predict=predict,
        )
        assert dumps_residual_line(
            scored_residual, scored_candidate
        ).encode("utf-8") == dumps_residual_line(
            compiled_residual, compiled_candidate
        ).encode("utf-8"), engine.value
        compiled_rows[engine] = (compiled_residual, compiled_candidate)
    return compiled_rows


def _with_activity_reference_polymorph(
    identity: Identity, polymorph: str | None
) -> Identity:
    reference_state = identity.reference_state
    assert reference_state is not None and reference_state.is_value
    assert reference_state.value is not None
    endmember = reference_state.value.endmember
    polymorph_state = (
        State.unknown("solid-reference polymorph is not established")
        if polymorph is None
        else State.of(polymorph)
    )
    return replace(
        identity,
        reference_state=State.of(
            replace(
                reference_state.value,
                endmember=replace(endmember, polymorph=polymorph_state),
            )
        ),
    )


def _without_activity_reference_polymorph(identity: Identity) -> Identity:
    """Pure solid whose polymorph axis was never set.

    ``polymorph is None`` is the melt-benchmark solid. An omitted source
    polymorph (``State.unknown``) is the printed record and is decided by
    d-338, not by this helper.
    """

    reference_state = identity.reference_state
    assert reference_state is not None and reference_state.is_value
    assert reference_state.value is not None
    endmember = reference_state.value.endmember
    return replace(
        identity,
        reference_state=State.of(
            replace(
                reference_state.value,
                endmember=replace(endmember, polymorph=None),
            )
        ),
    )


def _openimcc_activity_sources():
    from simulator.diagnostic_helpers.binary_pot_battery import _OpenImccBatteryBackend
    from simulator.battery.source_lineage import openimcc_engine_identity_sources

    identity = _OpenImccBatteryBackend("openimcc")._identity
    return (
        "nasa-cea-thermo",
        f"openimcc-pack-version:{identity['pack_version']}",
        f"openimcc-pack-digest:{identity['pack_digest']}",
        *openimcc_engine_identity_sources(identity["engine_binding_identity"]),
    )


def _predict(value: Decimal, identity, **kwargs) -> EnginePrediction:
    quantity = quantity_token(identity)
    assert quantity is not None
    return EnginePrediction(
        engine=Engine.INTERNAL_ANALYTICAL,
        channel="internal-analytical",
        execution=Execution(state=ExecutionState.PRODUCED, call_evidence="test:predict"),
        value=value,
        unit=QUANTITY_UNITS[quantity],
        authority=kwargs.get("authority", Authority.CERTIFIED),
        notices=kwargs.get("notices", ()),
        coefficient_sources=kwargs.get("coefficient_sources", ("nasa-cea-thermo",)),
        lineage_complete=kwargs.get("lineage_complete", True),
        identity=identity,
        refusal_reason=kwargs.get("refusal_reason"),
        refusal_detail=kwargs.get("refusal_detail", {}),
    )


def test_prediction_refusal_reports_unknown_composition_component() -> None:
    reason = "printed oxide wt% map has unsupported numeric component(s): XxO"
    identity = replace(
        F.activity_identity(), composition=State.unknown(reason)
    )
    observation = F.observation(
        "activity-unknown-composition",
        "fixture-experiment",
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )

    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, observation)

    assert prediction.refusal_detail["reason"] == "composition_incomplete"
    assert prediction.refusal_detail["detail"] == reason


def test_feot_conversion_notice_reaches_scorer_residual() -> None:
    experiment = F.tabulation_experiment()
    identity = F.activity_identity()
    notice = Notice(
        kind=NoticeKind.TOTAL_IRON_REPORTED_AS_FEO,
        affected_quantities=(Quantity.ACTIVITY,),
        reason="FeOT (total iron) treated as FeO for conversion; printed key FeOT",
        origin="feot-observation",
    )
    reference = F.observation(
        "feot-observation",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        notices=(notice,),
    )

    residual, _candidate = _compile(
        reference,
        experiment,
        _predict(Decimal("0.2"), identity),
    )

    assert notice in residual.notices


def _compile(reference, experiment, predict, review=None, extra_obs=()):
    ctx = _context(F.work(), experiment, reference, *extra_obs, review=review)
    return compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=ctx,
        comparison_ids={reference.observation_id, *(o.observation_id for o in extra_obs)},
        predict=lambda engine, obs, **kw: predict,
    )


def _partial_identity(*, phase_reason: str | None = None):
    identity = replace(
        F.pref_identity(),
        quantity=Quantity.P_PARTIAL,
        composition=F.activity_identity().composition,
    )
    if phase_reason is not None:
        identity = replace(
            identity,
            species=Species("Na", State.unknown(phase_reason)),
        )
    return identity


def _mathieu_pressure_context() -> tuple[ScoreContext, tuple[Observation, ...]]:
    from simulator.battery.migrate import Migrator

    root = Path(__file__).parents[2]
    migrator = Migrator(root=root, index={}, aliases={})
    migrator._migrate_extract(
        root / "data/literature/extracts/mathieu-2009-sodium-solubility-thesis.yaml"
    )
    migrator.finalize()
    rows = tuple(
        sorted(
            (
                observation
                for observation in migrator.result.observations.values()
                if isinstance(observation.identity, Identity)
                and quantity_token(observation.identity) is Quantity.P_PARTIAL
                and observation.identity.species.formula == "Na"
            ),
            key=lambda observation: observation.observation_id,
        )
    )
    assert len(rows) == 212
    admitted = tuple(
        observation
        for observation in rows
        if observation.admission.status is AdmissionStatus.ADMITTED
    )
    # The previous 63 included 23 Tableau III.2 rows whose own reasons reject
    # them; two Table IV.6 rows also lack run-condition fO2. Removing those 25
    # leaves the 38 source-admitted rows.
    assert len(admitted) == 38
    assert all(
        observation.identity.fO2_Pa is not None
        and observation.identity.fO2_Pa.is_value
        for observation in admitted
    )
    context = ScoreContext(
        works=migrator.result.works,
        experiments=migrator.result.experiments,
        observations=migrator.result.observations,
        benches=migrator.result.benches,
        root=root,
    )
    return context, admitted


@pytest.mark.parametrize(
    "engine", (Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL)
)
def test_mathieu_unknown_total_pressure_comparison_is_scored_and_flagged(engine) -> None:
    context, admitted = _mathieu_pressure_context()
    reference = admitted[0]
    assumed_bar, assumption_notice, invalid = score_mod.total_pressure_bar_for_score(
        reference.identity, Quantity.P_PARTIAL
    )
    assert assumed_bar == 1e-6
    assert assumption_notice is not None
    assert invalid is None
    prediction = replace(
        _partial_prediction(engine, reference),
        identity=replace(
            reference.identity,
            total_pressure_Pa=State.of(Decimal("0.1")),
        ),
        notices=(assumption_notice,),
    )

    residual, _candidate = compile_residual(
        reference, engine, context=context, prediction=prediction
    )

    assert residual.status is not ResidualStatus.REFUSED
    assert residual.numeric is not None
    assert residual.refusal is None
    assert assumption_notice in residual.notices
    assert any(
        notice.kind is NoticeKind.PRESSURE_PROVENANCE_UNKNOWN
        and "total-pressure-independent" in notice.reason
        for notice in residual.notices
    )


@pytest.mark.parametrize(
    "engine", (Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL)
)
def test_mathieu_partial_pressure_prediction_is_independent_of_total_pressure(
    engine,
) -> None:
    context, admitted = _mathieu_pressure_context()
    reference = admitted[0]
    experiment = context.experiments[reference.experiment_id]
    predictions = []
    internal_backend = None
    if engine is Engine.INTERNAL_ANALYTICAL:
        from simulator.diagnostic_helpers.binary_pot_battery import (
            PO2_COMMANDED,
            Po2Request,
            _InternalAnalyticalBatteryBackend,
        )

        internal_backend = _InternalAnalyticalBatteryBackend()
        assert reference.identity.composition is not None
        assert reference.identity.composition.is_value
        composition_wt = score_mod.composition_wt_pct(
            reference.identity.composition.value
        )
        assert composition_wt is not None
        composition_kg = {name: value / 100.0 for name, value in composition_wt.items()}
        assert reference.identity.temperature_K is not None
        assert reference.identity.temperature_K.is_value
        temperature_C = float(reference.identity.temperature_K.value) - 273.15
        assert reference.identity.fO2_Pa is not None
        assert reference.identity.fO2_Pa.is_value
        po2_bar = float(reference.identity.fO2_Pa.value) / PA_PER_BAR
        po2_request = Po2Request(mode=PO2_COMMANDED, po2_bar=po2_bar)
    for pressure_pa in (Decimal("0.1"), Decimal("100000")):
        pressure_bar = float(pressure_pa) / PA_PER_BAR
        if engine is Engine.INTERNAL_ANALYTICAL:
            assert internal_backend is not None
            result = internal_backend.equilibrate(
                temperature_C=temperature_C,
                composition_kg=composition_kg,
                fO2_log=math.log10(po2_bar),
                pressure_bar=pressure_bar,
                po2_request=po2_request,
            )
            assert result.status == "ok"
            predictions.append(Decimal(str(result.vapor_pressures_Pa["Na"])))
        else:
            pressured = replace(
                reference,
                identity=replace(
                    reference.identity,
                    total_pressure_Pa=State.of(pressure_pa),
                ),
            )
            prediction = predict_with_engine(
                engine,
                pressured,
                experiment=experiment,
                bench=context.benches.get(experiment.bench_id or ""),
            )
            assert prediction.execution.state is ExecutionState.PRODUCED
            assert prediction.value is not None
            predictions.append(prediction.value)

    assert predictions[0] == predictions[1]


def test_known_total_pressure_mismatch_still_refuses() -> None:
    experiment = F.kems_experiment()
    identity = replace(
        _partial_identity(),
        fO2_Pa=State.of(Decimal("100000")),
        total_pressure_Pa=State.of(Decimal("100000")),
    )
    reference = F.observation(
        "known-pressure-mismatch",
        experiment.experiment_id,
        identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="other-source",
    )
    prediction = replace(
        _partial_prediction(Engine.INTERNAL_ANALYTICAL, reference),
        identity=replace(
            identity, total_pressure_Pa=State.of(Decimal("0.1"))
        ),
    )

    residual, _candidate = _compile(reference, experiment, prediction)

    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_MISMATCH
    assert residual.refusal.detail["fields"] == ["total_pressure_Pa"]


def test_pressure_dependent_prediction_still_refuses_unknown_total_pressure() -> None:
    experiment = F.kems_experiment()
    identity = replace(
        _partial_identity(),
        fO2_Pa=State.of(Decimal("100000")),
        total_pressure_Pa=State.unknown("not printed"),
    )
    reference = F.observation(
        "pressure-dependent-unknown-pressure",
        experiment.experiment_id,
        identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="other-source",
    )
    reference = replace(reference, point_conditions=None)
    prediction = replace(
        _partial_prediction(Engine.VAPOROCK, reference),
        notices=(
            Notice(
                kind=NoticeKind.FALLBACK,
                affected_quantities=(Quantity.P_PARTIAL,),
                reason=(
                    "fo2_tier=3; physics_rung=2:measured_same_cell_oxygen; "
                    "route=source_linked_oxygen_condition"
                ),
                origin="fo2_ladder",
                fo2_mode=Fo2Mode.SHARED_LADDER,
            ),
        ),
        identity=replace(
            identity, total_pressure_Pa=State.of(Decimal("0.1"))
        ),
    )
    context = _context(F.work(), experiment, reference)

    residual, _candidate = compile_residual(
        reference,
        Engine.VAPOROCK,
        context=context,
        prediction=prediction,
    )

    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_UNKNOWN
    assert residual.refusal.detail["fields"] == ["total_pressure_Pa"]


def test_unknown_total_pressure_refusal_is_pinned_on_non_mathieu_row() -> None:
    identity = replace(
        _partial_identity(),
        fO2_Pa=State.of(Decimal("100000")),
        total_pressure_Pa=State.unknown("not printed"),
    )
    reference = F.observation(
        "other-source-p-partial-unknown-pressure",
        "other-source-experiment",
        identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="other-source",
    )
    candidate_identity = replace(
        reference.identity, total_pressure_Pa=State.of(Decimal("0.1"))
    )

    outcome = identity_equal(reference.identity, candidate_identity)

    assert outcome.kind is IdentityEqualKind.IDENTITY_UNKNOWN
    assert outcome.fields == ("total_pressure_Pa",)


def test_unknown_total_pressure_independent_path_scores_non_mathieu_row() -> None:
    experiment = F.kems_experiment()
    identity = replace(
        _partial_identity(),
        fO2_Pa=State.of(Decimal("100000")),
        total_pressure_Pa=State.unknown("not printed"),
    )
    reference = F.observation(
        "other-source-score-p-partial-unknown-pressure",
        experiment.experiment_id,
        identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="other-source",
    )
    reference = replace(reference, point_conditions=None)
    assumed_bar, assumption_notice, invalid = score_mod.total_pressure_bar_for_score(
        identity, Quantity.P_PARTIAL
    )
    assert assumed_bar == 1e-6
    assert assumption_notice is not None
    assert invalid is None
    prediction = replace(
        _partial_prediction(Engine.INTERNAL_ANALYTICAL, reference),
        identity=replace(
            identity, total_pressure_Pa=State.of(Decimal("0.1"))
        ),
        notices=(assumption_notice,),
    )

    residual, _candidate = _compile(reference, experiment, prediction)

    assert residual.status is not ResidualStatus.REFUSED
    assert residual.numeric is not None
    assert residual.refusal is None
    assert assumption_notice in residual.notices
    assert any(
        notice.kind is NoticeKind.PRESSURE_PROVENANCE_UNKNOWN
        and "total-pressure-independent" in notice.reason
        for notice in residual.notices
    )


def _partial_prediction(engine, observation, **_kwargs):
    return EnginePrediction(
        engine=engine,
        channel=engine.value,
        execution=Execution(state=ExecutionState.PRODUCED, call_evidence="test:predict"),
        value=Decimal("1"),
        unit="Pa",
        authority=Authority.CERTIFIED,
        coefficient_sources=("nasa-cea-thermo",),
        lineage_complete=True,
        identity=observation.identity,
    )


# d-460: an in-cell regime failure is a typed flag, not a scoring refusal.
# These sentences are the flag text the residual must carry. They are not
# generated by calling the notice builder. No effusion sign is claimed.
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


def _in_cell_regime_notice(residual):
    return next(
        notice
        for notice in residual.notices
        if notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        and notice.reason.startswith(
            "apparatus_unverified:in_cell_partial_pressure_sum;"
        )
    )


def _assert_in_cell_regime_flag(residual, *, token: str, over_limit: bool) -> None:
    notice = _in_cell_regime_notice(residual)
    assert "regime unverified" in notice.reason
    assert token in notice.reason
    assert "pressure_limit_Pa=" in notice.reason
    assert "authority=extrapolated" in notice.reason
    assert notice.authority is Authority.EXTRAPOLATED
    if over_limit:
        assert _CEILING_DOES_NOT_FIX_SIGN in notice.reason
        assert _NO_CLAIMED_BIAS not in notice.reason
    else:
        assert _NO_CLAIMED_BIAS in notice.reason
        assert _CEILING_DOES_NOT_FIX_SIGN not in notice.reason
    for forbidden in _FORBIDDEN_BIAS_SENTENCES:
        assert forbidden not in notice.reason


def _uncalibrated_kems_partial_row(
    experiment, observation_id: str, pressure_Pa: Decimal
):
    identity = replace(
        _partial_identity(),
        total_pressure_Pa=State.of(Decimal("1e-6")),
    )
    observation = F.observation(
        observation_id,
        experiment.experiment_id,
        identity,
        pressure_Pa,
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="halwax_sergeev_mueller_schenk_2024",
    )
    return observation


def _d274_sio_pressure_observation(
    experiment: Experiment,
    observation_id: str,
    pressure_Pa: Decimal,
    *,
    composition: State[Composition],
    temperature: State[Decimal],
    fO2: State[Decimal],
    point_conditions: Mapping[str, Located] | None,
) -> Observation:
    identity = replace(
        _partial_identity(),
        species=Species("SiO", Phase.G),
        temperature_K=temperature,
        fO2_Pa=fO2,
        composition=composition,
        reservoir=State.not_applicable("mixture partial pressure"),
    )
    observation = F.observation(
        observation_id,
        experiment.experiment_id,
        identity,
        pressure_Pa,
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="kems-pressure-gate-test",
    )
    return replace(observation, point_conditions=point_conditions)


def test_compile_residual_refuses_prediction_unit_mismatch() -> None:
    experiment = F.kems_experiment()
    reference = F.observation(
        "unit-mismatch-reference",
        experiment.experiment_id,
        _partial_identity(),
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="plante-1979",
    )
    prediction = replace(
        _partial_prediction(Engine.INTERNAL_ANALYTICAL, reference),
        unit="kJ_per_declared_mol_basis",
    )

    residual, candidate = _compile(reference, experiment, prediction)

    assert candidate is None
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.score_eligible is False
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.UNSUPPORTED
    assert residual.refusal.detail["reason"] == "engine_prediction_unit_mismatch"
    assert residual.refusal.detail["expected_unit"] == "Pa"
    assert residual.refusal.detail["prediction_unit"] == "kJ_per_declared_mol_basis"


def test_condensed_activity_axes_follow_composition_and_pressure() -> None:
    experiment = F.tabulation_experiment()
    ca_alumina = Composition(
        basis="ordered_complete_mole_inventory",
        components=(("CaO", Decimal("0.5")), ("Al2O3", Decimal("0.5"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )

    def ca_al_identity(oxygen: State, pressure: State):
        identity = F.activity_identity(
            formula="Al2O3",
            component_basis="Al2O3",
            composition=ca_alumina,
        )
        return replace(identity, fO2_Pa=oxygen, total_pressure_Pa=pressure)

    unknown_axes = ca_al_identity(
        State.unknown("not printed"), State.unknown("not printed")
    )
    reference = F.observation(
        "ca-al-activity-unknown-axes",
        experiment.experiment_id,
        unknown_axes,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    prediction = replace(
        _predict(Decimal("0.4"), unknown_axes), unit="dimensionless"
    )
    residual, _ = _compile(reference, experiment, prediction)
    assert residual.numeric is not None

    low_left = ca_al_identity(State.of(Decimal("1e-8")), State.of(Decimal("100000")))
    low_right = ca_al_identity(State.of(Decimal("1e-9")), State.of(Decimal("101325")))
    assert identity_equal(low_left, low_right).kind is IdentityEqualKind.EQUAL

    high_pressure = ca_al_identity(
        State.of(Decimal("1e-8")), State.of(Decimal("2000000"))
    )
    high_vs_unknown = identity_equal(
        high_pressure,
        ca_al_identity(State.of(Decimal("1e-8")), State.unknown("not printed")),
    )
    assert high_vs_unknown.kind is IdentityEqualKind.IDENTITY_UNKNOWN
    assert "total_pressure_Pa" in high_vs_unknown.fields

    feo_bearing = Composition(
        basis="ordered_complete_mole_inventory",
        components=(
            ("CaO", Decimal("0.4")),
            ("Al2O3", Decimal("0.5")),
            ("FeO", Decimal("0.1")),
        ),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    feo_unknown_oxygen = replace(
        unknown_axes,
        composition=State.of(feo_bearing),
    )
    feo_outcome = identity_equal(feo_unknown_oxygen, feo_unknown_oxygen)
    assert feo_outcome.kind is IdentityEqualKind.IDENTITY_UNKNOWN
    assert "fO2_Pa" in feo_outcome.fields

    unknown_composition = replace(
        unknown_axes,
        composition=State.unknown("no complete composition"),
    )
    unknown_composition_outcome = identity_equal(
        unknown_composition, unknown_composition
    )
    assert unknown_composition_outcome.kind is IdentityEqualKind.IDENTITY_UNKNOWN
    assert "fO2_Pa" in unknown_composition_outcome.fields

    partial_composition = Composition(
        basis="sample_catalog_proxy",
        components=(("CaO", Decimal("0.5")), ("Al2O3", Decimal("0.5"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
        proxy_flag="composition_from_sample_catalog",
    )
    partial_identity = replace(
        unknown_axes, composition=State.of(partial_composition)
    )
    partial_outcome = identity_equal(partial_identity, partial_identity)
    assert partial_outcome.kind is IdentityEqualKind.IDENTITY_UNKNOWN
    assert "fO2_Pa" in partial_outcome.fields

    vapour = replace(
        _partial_identity(),
        fO2_Pa=State.unknown("not printed"),
        total_pressure_Pa=State.unknown("not printed"),
    )
    vapour_outcome = identity_equal(vapour, vapour)
    assert vapour_outcome.kind is IdentityEqualKind.IDENTITY_UNKNOWN
    assert {"fO2_Pa", "total_pressure_Pa"}.issubset(vapour_outcome.fields)


@pytest.mark.parametrize("axis", ("reaction", "reference_state", "reservoir"))
def test_p_partial_optional_axes_do_not_block_identity_or_score(axis: str) -> None:
    experiment = F.kems_experiment()
    base = replace(
        _partial_identity(),
        fO2_Pa=State.of(Decimal("100000")),
        total_pressure_Pa=State.of(Decimal("100000")),
    )
    profile = profile_for(base)
    assert axis not in profile.required
    assert axis not in profile.permitted_not_applicable
    assert {
        "temperature_K",
        "composition",
        "fO2_Pa",
        "total_pressure_Pa",
    }.issubset(profile.required)
    assert len(base.composition.value.components) > 1

    missing_metadata = replace(base, **{axis: State.unknown("not printed")})
    assert validate_quantity_profile(missing_metadata).kind is IdentityEqualKind.EQUAL
    assert identity_equal(base, missing_metadata).kind is IdentityEqualKind.EQUAL

    reference = F.observation(
        f"p-partial-optional-{axis}",
        experiment.experiment_id,
        missing_metadata,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="plante-1979",
    )
    residual, candidate = _compile(
        reference,
        experiment,
        _partial_prediction(Engine.INTERNAL_ANALYTICAL, reference),
    )
    assert candidate is not None
    assert residual.numeric is not None
    assert residual.refusal is None


def test_migrated_p_partial_optional_axes_are_retained_without_changing_score(
    tmp_path: Path,
) -> None:
    """Source-printed optional axes survive migration and do not affect scoring."""

    from simulator.battery.migrate import migrate
    from tests.battery.test_migrate import _copy_extract, _write_min_tree

    root = _write_min_tree(tmp_path)
    _copy_extract(root, "kems-042-plante-1979.yaml")
    _copy_extract(root, "stolyarova-1995-cao-alumina-kems.yaml")
    migrated = migrate(root, write=False)
    rows = tuple(migrated.observations.values())

    def first_partial_pressure(source_id: str):
        return next(
            observation
            for observation in rows
            if observation.source_id == source_id
            and quantity_token(observation.identity) is Quantity.P_PARTIAL
        )

    plante = first_partial_pressure("kems-042-plante-1979")
    stolyarova = first_partial_pressure("stolyarova-1995-cao-alumina-kems")
    assert all(
        state is not None and state.is_value
        for state in (
            plante.identity.reaction,
            plante.identity.reference_state,
            plante.identity.reservoir,
        )
    )
    assert all(
        state is not None and state.is_unknown
        for state in (
            stolyarova.identity.reaction,
            stolyarova.identity.reference_state,
            stolyarova.identity.reservoir,
        )
    )

    # Apply only the migrated metadata to a shared complete fixture so the
    # identity difference is what each source did or did not print. The real
    # Stolyarova observations remain model-derived and are not score-eligible.
    experiment = F.kems_experiment()
    base = replace(
        _partial_identity(),
        fO2_Pa=State.of(Decimal("100000")),
        total_pressure_Pa=State.of(Decimal("100000")),
    )
    plante_identity = replace(
        base,
        reaction=plante.identity.reaction,
        reference_state=plante.identity.reference_state,
        reservoir=plante.identity.reservoir,
    )
    stolyarova_identity = replace(
        base,
        reaction=stolyarova.identity.reaction,
        reference_state=stolyarova.identity.reference_state,
        reservoir=stolyarova.identity.reservoir,
    )
    assert (
        identity_equal(plante_identity, stolyarova_identity).kind
        is IdentityEqualKind.EQUAL
    )

    for source, identity in (
        ("plante", plante_identity),
        ("stolyarova-1995", stolyarova_identity),
    ):
        reference = F.observation(
            f"migrated-p-partial-{source}",
            experiment.experiment_id,
            identity,
            Decimal("1"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id=f"p-partial-{source}",
        )
        residual, candidate = _compile(
            reference,
            experiment,
            _partial_prediction(Engine.INTERNAL_ANALYTICAL, reference),
        )
        assert candidate is not None
        assert residual.numeric is not None
        assert residual.refusal is None


def test_p_partial_without_composition_still_refuses_identity() -> None:
    base = replace(
        _partial_identity(),
        fO2_Pa=State.of(Decimal("100000")),
        total_pressure_Pa=State.of(Decimal("100000")),
        composition=State.unknown("composition not printed"),
    )
    outcome = identity_equal(base, base)
    assert outcome.kind is IdentityEqualKind.IDENTITY_UNKNOWN
    assert "composition" in outcome.fields










@pytest.mark.parametrize(
    ("typed_not_printed", "expected_notice_detail", "expected_record_status"),
    (
        (
            False,
            "No calibration entry has been recorded yet.",
            "not_recorded",
        ),
        (
            True,
            "The source record says the calibration was not printed.",
            "not_printed",
        ),
    ),
)
def test_uncalibrated_kems_partial_pressure_scores_with_calibration_notice(
    typed_not_printed: bool,
    expected_notice_detail: str,
    expected_record_status: str,
) -> None:
    from simulator.battery.validity import run_validity_gates
    from simulator.battery.score import (
        FLAGGED_STRATUM_CALIBRATION_NOT_GROUNDED,
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
        flagged_strata,
        flagged_stratum_rows,
        render_score_report_from_payloads,
    )

    experiment = F.kems_experiment(kn=None, calibrated=False)
    if typed_not_printed:
        assert experiment.apparatus is not None
        experiment = replace(
            experiment,
            apparatus=replace(
                experiment.apparatus,
                calibration={
                    "standard": Located(
                        State.unknown("not printed"), locator=F.loc(page=271)
                    )
                },
            ),
        )
    reference = _uncalibrated_kems_partial_row(
        experiment, "uncalibrated-kems-pressure", Decimal("10")
    )
    gates = run_validity_gates(
        experiment, reference, point_observations=(reference,)
    )
    pressure_check = next(
        check for check in gates.checks if check.name == "in_cell_partial_pressure_sum"
    )
    assert gates.passed is False
    assert pressure_check.passed is False
    assert pressure_check.detail["reason"] == (
        "incomplete printed species coverage; pressure sum is only a lower bound"
    )
    assert pressure_check.detail["pressure_limit_Pa"]
    calibration_check = next(
        check for check in gates.checks if check.name == "kems_calibration"
    )
    assert calibration_check.passed
    assert (
        calibration_check.detail["calibration_record_status"]
        == expected_record_status
    )
    residual, _ = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        prediction=_partial_prediction(Engine.INTERNAL_ANALYTICAL, reference),
    )

    # d-274 keeps uncomputable in-cell sums scoreable with a flagged tier.
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.score_eligible is False
    notice = next(
        item
        for item in residual.notices
        if item.reason.startswith("calibration_not_grounded:")
    )
    assert notice.reason.startswith(
        "calibration_not_grounded: original_reason="
    )
    assert expected_notice_detail in notice.reason
    assert "KEMS pressure requires a recorded calibration" in notice.reason
    assert "check_detail=" in notice.reason
    assert "authority=extrapolated" in notice.reason
    assert "default=engine-native input path on the unchanged row" in notice.reason
    assert notice.authority is Authority.EXTRAPOLATED
    assert flagged_strata(residual.notices) == (
        FLAGGED_STRATUM_CALIBRATION_NOT_GROUNDED,
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
    )

    diagnostic = flagged_stratum_rows(
        (residual,), engines=(Engine.INTERNAL_ANALYTICAL,)
    )
    assert {row["stratum"]: row["n"] for row in diagnostic} == {
        FLAGGED_STRATUM_CALIBRATION_NOT_GROUNDED: 1,
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS: 1,
    }
    assert all(row["median_dex"] is not None for row in diagnostic)
    assert all(row["rms_dex"] is not None for row in diagnostic)

    payload = residual_to_plain(residual)
    summary_rows = flagged_stratum_payloads(
        (payload,), (Engine.INTERNAL_ANALYTICAL,)
    )
    assert {row["stratum"]: row["n"] for row in summary_rows} == {
        FLAGGED_STRATUM_CALIBRATION_NOT_GROUNDED: 1,
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS: 1,
    }
    assert all(row["median_dex"] is not None for row in summary_rows)
    assert all(row["rms_dex"] is not None for row in summary_rows)
    report = render_score_report_from_payloads(
        (payload,),
        engines=(Engine.INTERNAL_ANALYTICAL,),
        hostname="test",
        observations={},
    )
    assert "calibration-not-grounded | vapour | internal-analytical | 1" in report


@pytest.mark.parametrize("quantity", [Quantity.P_PARTIAL, Quantity.ACTIVITY])
def test_model_caveats_keep_fallback_exclusions(quantity) -> None:
    from types import SimpleNamespace

    cell = SimpleNamespace(notices=[
        {"kind": "fallback", "reason": "unspecified"},
        {"kind": "fallback", "reason": "specified", "from": "a", "to": "b"},
        {"kind": "engine_model_caveat", "reason": "advisory"},
    ])
    missing, complete, advisory = score_mod.cell_notices(quantity, Engine.OPENIMCC, cell)
    assert missing.kind is NoticeKind.ENGINE_MODEL_CAVEAT
    assert complete.kind is NoticeKind.FALLBACK
    assert (complete.source, complete.destination) == ("a", "b")
    band = replace(advisory, origin="decision-band", reason="zero_scatter_aligned_group")
    notices = (missing, complete, advisory, band)
    assert score_mod.blocking_qualifications(quantity, notices) == (missing, complete, band)
    assert score_mod.flagged_strata(notices) == ()
    assert score_mod._owner_no_band_reasons(notices) == (band.reason,)


def test_unmapped_mass_loss_assumption_keeps_its_flagged_stratum() -> None:
    reason = "mass_loss_method_assumption: a wording the table does not know"
    assert score_mod._mass_loss_substitution(reason) == (None, None)
    for kind in (NoticeKind.FALLBACK, NoticeKind.ENGINE_MODEL_CAVEAT):
        notice = Notice(
            kind=kind,
            affected_quantities=(Quantity.MASS_LOSS_FRACTION,),
            reason=reason,
            origin="engine:openimcc",
        )
        assert score_mod.flagged_strata((notice,)) == (
            score_mod.FLAGGED_STRATUM_MASS_LOSS_ASSUMPTION,
        )


def test_mass_loss_substitutions_require_applied_defaults() -> None:
    pair = score_mod._mass_loss_substitution
    carrier = "mass_loss_carrier_unsupported_default:"
    purge = "mass_loss_far_field_species_backpressure_zero_open_purge:"
    rectangle = "mass_loss_preheat_rectangle:"
    failed = "mass_loss_preheat_bound_unavailable:"
    # A printed crucible diameter adds no length assumption, but the film and
    # its substitute carrier are used all the same.
    assert pair(carrier, (carrier,)) == (None, None)
    assert pair(carrier, (carrier, purge)) == ("unsupported carrier", "N2")
    assert pair(rectangle, (rectangle, failed)) == (None, None)
    assert all(pair(rectangle, (rectangle,)))
    assert pair("mass_loss_co2_carrier_redox_unbuffered_open_sink:") == (None, None)
    assert all(pair("mass_loss_co2_carrier_redox_default:"))


def test_every_fallback_notice_says_what_replaced_what() -> None:
    # Full scoring runs are the only other place where a gap would show.
    calls, gaps = 0, []
    for path in sorted(Path(score_mod.__file__).parent.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "NoticeKind.FALLBACK" not in source:
            continue
        for call in ast.walk(ast.parse(source)):
            if not isinstance(call, ast.Call):
                continue
            given = {keyword.arg: keyword.value for keyword in call.keywords}
            if "kind" in given and any(
                isinstance(node, ast.Attribute) and node.attr == "FALLBACK"
                for node in ast.walk(given["kind"])
            ):
                calls += 1
                if not {"source", "destination"} <= given.keys():
                    gaps.append(f"{path.name}:{call.lineno}")
    assert calls > 0
    assert gaps == []


def test_fallback_report_counts_each_incomplete_notice_once_per_row() -> None:
    from simulator.battery.reality_panel import _build_identity_resolver

    resolver = _build_identity_resolver({}, identity_index={})
    missing = {"kind": "fallback", "reason": "no destination", "source": "a"}
    candidate_only = {"kind": "fallback", "reason": "no source", "destination": "b"}
    row = {
        "notices": [missing, dict(missing, destination="b")],
        "candidate_observation": {"notices": [missing, candidate_only]},
    }
    counts = score_mod.notice_backlog_payloads([row, row])
    incomplete = Counter()
    for payload in (row, row):
        score_mod._count_incomplete_fallbacks(payload, incomplete, resolver=resolver, catalog=None)
    assert counts == {"fallback": 4}
    assert incomplete == {"no destination": 2, "no source": 2}
    assert "Fallback notices missing from/to: 4" in score_mod._fallback_report("", incomplete)


def test_admitted_figure_only_kems_partial_pressure_scores_with_apparatus_flag() -> None:
    from simulator.battery.score import (
        FLAGGED_STRATUM_CALIBRATION_NOT_GROUNDED,
        FLAGGED_STRATUM_FIGURE_ONLY,
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
        flagged_strata,
    )

    experiment = F.kems_experiment(kn=None, calibrated=False)
    reference = F.observation(
        "figure-only-kems-pressure",
        experiment.experiment_id,
        replace(
            _partial_identity(),
            total_pressure_Pa=State.of(Decimal("1e-6")),
        ),
        Decimal("10"),
        evidence=EvidenceClass.FIGURE_ONLY,
        source_id="kems-figure-only",
    )
    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        prediction=_partial_prediction(Engine.INTERNAL_ANALYTICAL, reference),
    )

    assert residual.status is ResidualStatus.NO_BAND
    assert residual.execution.state is ExecutionState.PRODUCED
    assert residual.refusal is None
    assert residual.numeric is not None
    assert residual.score_eligible is False
    assert flagged_strata(residual.notices) == (
        FLAGGED_STRATUM_CALIBRATION_NOT_GROUNDED,
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
        FLAGGED_STRATUM_FIGURE_ONLY,
    )


@pytest.mark.parametrize(
    ("source", "standard_field", "standard", "auxiliary_fields"),
    (
        (
            "Ostrovski 2000",
            "reference_substance",
            "Gold 99.999 wt% and anhydrous CaF2 99.9 wt%",
            ("multiplier_isotope_corrections",),
        ),
        (
            "Shults 1994",
            "reference_substance",
            "silver and gold vapors",
            ("ionization_cross_sections", "multiplier_or_isotope_corrections"),
        ),
        (
            "Shults 1995",
            "reference_substances",
            "pure CaO and Al2O3 oxides; I0 currents measured in vapor over those oxides",
            ("pressure_conversion",),
        ),
    ),
)
def test_auxiliary_unpublished_calibration_does_not_flag_printed_standard(
    source: str,
    standard_field: str,
    standard: str,
    auxiliary_fields: tuple[str, ...],
) -> None:
    experiment = F.kems_experiment(calibrated=False)
    assert experiment.apparatus is not None
    calibration = {
        standard_field: Located(
            State.of(standard), locator=F.loc(page=4)
        ),
        **{
            field: Located(State.unknown("not_published"), locator=F.loc(page=4))
            for field in auxiliary_fields
        },
    }
    experiment = replace(
        experiment,
        apparatus=replace(experiment.apparatus, calibration=calibration),
    )
    reference = _uncalibrated_kems_partial_row(
        experiment,
        f"{source.casefold().replace(' ', '-')}-partial-pressure",
        Decimal("1"),
    )

    def must_not_predict(*_args, **_kwargs):
        pytest.fail(
            "an auxiliary not_published reason must not waive calibration refusal"
        )

    residual, _ = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        predict=must_not_predict,
    )

    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.UNDERDETERMINED_APPARATUS
    assert residual.refusal.detail["primary_check"] == "kems_calibration"
    assert not any(
        notice.reason.startswith("calibration_not_grounded:")
        for notice in residual.notices
    )


def test_uncalibrated_kems_residual_matches_between_oxygen_balance_engines() -> None:
    from simulator.battery.score import (
        FLAGGED_STRATUM_CALIBRATION_NOT_GROUNDED,
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
        flagged_strata,
    )

    experiment = F.kems_experiment(kn=None, calibrated=False)
    reference = replace(
        _uncalibrated_kems_partial_row(
            experiment, "uncalibrated-kems-engine-parity", Decimal("10")
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="± 0.01 Pa",
        ),
    )
    context = _context(F.work(), experiment, reference, review="reviewed")
    residuals = {
        engine: compile_residual(
            reference,
            engine,
            context=context,
            prediction=_partial_prediction(engine, reference),
        )[0]
        for engine in (Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL)
    }

    openimcc = residuals[Engine.OPENIMCC]
    internal_analytical = residuals[Engine.INTERNAL_ANALYTICAL]
    assert replace(
        openimcc,
        key=internal_analytical.key,
        candidate=internal_analytical.candidate,
    ) == internal_analytical
    assert openimcc.notices == internal_analytical.notices
    assert openimcc.numeric == internal_analytical.numeric
    assert openimcc.status is internal_analytical.status is ResidualStatus.MISMATCH
    assert openimcc.score_eligible is internal_analytical.score_eligible is False
    assert openimcc.numeric is not None
    assert openimcc.numeric.decision_band is not None
    assert internal_analytical.numeric is not None
    assert internal_analytical.numeric.decision_band is not None
    assert any(
        notice.kind is NoticeKind.INPUT_OMITTED
        and notice.reason == "uncertainty_confidence_level_assumed_1sigma"
        for notice in openimcc.notices
    )
    assert any(
        notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        and notice.reason.startswith("apparatus_unverified:")
        for notice in openimcc.notices
    )
    # d-055/d-488 preserve both apparatus reasons and their printed band.
    assert flagged_strata(openimcc.notices) == (
        FLAGGED_STRATUM_CALIBRATION_NOT_GROUNDED,
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
    )
    assert flagged_strata(internal_analytical.notices) == flagged_strata(
        openimcc.notices
    )


def test_plante_k_partial_pressure_rows_keep_registered_band_after_fresh_migration(
    tmp_path: Path,
) -> None:
    from simulator.battery.score import derive_kems_partial_pressure_band, score_store
    from tests.battery.test_migrate import REPO_ROOT, _migrate_real_extract

    migrated = _migrate_real_extract(tmp_path, "kems-042-plante-1979.yaml")
    assert len(migrated.observations) == 383
    expected = derive_kems_partial_pressure_band(
        migrated.observations,
        migrated.experiments,
        benches=migrated.benches,
    )
    assert expected is not None
    assert expected.value.quantize(Decimal("0.000001")) == Decimal("0.146128")

    context = ScoreContext(
        works=migrated.works,
        experiments=migrated.experiments,
        observations=migrated.observations,
        benches=migrated.benches,
        extract_review={"kems-042-plante-1979": "reviewed"},
    )
    extract = yaml.safe_load(
        (REPO_ROOT / "data/literature/extracts/kems-042-plante-1979.yaml").read_text()
    )
    engine_row_ids = {
        "kems-042-plante-1979::" + row["observation_id"]
        for row in extract["species"]["K"]["observations"]
        if row.get("supersedes")
    }
    references = {
        observation.observation_id: observation
        for observation_id in engine_row_ids
        if (observation := context.observations[observation_id])
        and observation.source_id == "kems-042-plante-1979"
        and quantity_token(observation.identity) is Quantity.P_PARTIAL
        and observation.identity.species.formula == "K"
    }
    assert len(references) == 162
    work_id = migrated.experiments[next(iter(references.values())).experiment_id].work_id
    residuals, _candidates = score_store(
        context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        work_id=work_id,
        rail=Rail.VAPOUR,
        predict=_partial_prediction,
    )
    scored = [row for row in residuals if row.reference in references]
    assert len(scored) == 162
    missing_or_changed = [
        (
            row.reference,
            None
            if row.numeric is None or row.numeric.decision_band is None
            else row.numeric.decision_band.value,
        )
        for row in scored
        if (
            row.numeric is None
            or row.numeric.decision_band is None
            or row.numeric.decision_band.value.quantize(Decimal("0.000001"))
            != expected.value.quantize(Decimal("0.000001"))
        )
    ]
    assert not missing_or_changed, missing_or_changed[:5]


@pytest.mark.parametrize(
    ("source_name", "expected_rail"),
    (
        ("shornikov-1997-cao-alumina-vapor.yaml", Rail.VAPOUR),
        (
            "stolyarova-1996-cao-alumina-silica-kems.yaml",
            Rail.SIO_EVOLUTION,
        ),
        (
            "stolyarova-1996-cao-alumina-silica-kems.yaml",
            Rail.VAPOUR,
        ),
    ),
)
def test_kems_partial_pressure_band_survives_unparseable_cell_notes(
    tmp_path: Path, source_name: str, expected_rail: Rail
) -> None:
    """The source-wide KEMS pressure band survives cell-note parse refusals."""
    from simulator.battery.enums import Quantity
    from simulator.battery.score import (
        _printed_uncertainty_band,
        derive_kems_partial_pressure_band,
        rail_for_quantity,
        point_magnitude,
        populate_numeric,
    )
    from tests.battery.test_migrate import _migrate_real_extract

    plante = _migrate_real_extract(
        tmp_path / "plante", "kems-042-plante-1979.yaml"
    )
    target = _migrate_real_extract(tmp_path / "target", source_name)
    observations = {**plante.observations, **target.observations}
    experiments = {**plante.experiments, **target.experiments}
    benches = {**plante.benches, **target.benches}
    target_reference = next(
        observation
        for observation in target.observations.values()
        if quantity_token(observation.identity) is Quantity.P_PARTIAL
        and rail_for_quantity(
            Quantity.P_PARTIAL,
            species_formula=observation.identity.species.formula,
        )
        is expected_rail
    )
    band = derive_kems_partial_pressure_band(
        observations, experiments, benches=benches
    )
    assert band is not None
    assert band.value.quantize(Decimal("0.000001")) == Decimal("0.146128")
    reference_value = point_magnitude(target_reference.value)
    assert reference_value is not None
    printed = _printed_uncertainty_band(
        Quantity.P_PARTIAL,
        target_reference.uncertainty,
        reference_value,
        source_observation=target_reference,
        method=experiments[target_reference.experiment_id].method.value,
    )
    assert printed.refusal is not None
    numeric, reason, detail = populate_numeric(
        quantity=Quantity.P_PARTIAL,
        candidate=reference_value,
        reference=reference_value,
        source_relation=SourceRelation.UNKNOWN,
        printed_refusal=printed.refusal,
        derived_band=band,
    )
    assert reason is None, detail
    assert numeric is not None
    assert numeric.decision_band == band


def test_plante_kems_pressure_envelope_reports_unstated_confidence(
    tmp_path: Path,
) -> None:
    from simulator.battery.enums import NoticeKind, Quantity
    from simulator.battery.score import (
        _printed_uncertainty_band,
        derive_kems_partial_pressure_band,
        point_magnitude,
    )
    from tests.battery.test_migrate import _migrate_real_extract

    plante = _migrate_real_extract(
        tmp_path / "plante", "kems-042-plante-1979.yaml"
    )
    observations = plante.observations
    experiments = plante.experiments
    observation = observations[
        "kems-042-plante-1979::plante1979_table2_s1104_r001_quoted"
    ]
    pressure = point_magnitude(observation.value)
    assert pressure is not None

    band = derive_kems_partial_pressure_band(
        observations, experiments, benches=plante.benches
    )
    assert band is not None
    assert band.value == Decimal("0.1461280356782380259259551535")
    assert "source-printed" in band.rule
    assert "log10(1.40)" in band.rule
    assert "page-280 1500 K sentence" in band.rule
    assert "upper multiplicative edge" in band.rule
    assert "[1/1.40, 1.40] (-28.6%..+40%)" in band.rule
    assert "+/-40% relative band" in band.rule
    assert "single 1500 K figure is applied across the tabulated T range" in band.rule

    printed = _printed_uncertainty_band(
        Quantity.P_PARTIAL,
        observation.uncertainty,
        pressure,
        source_observation=observation,
        method=experiments[observation.experiment_id].method.value,
    )
    assert printed.band is None
    assert printed.notice is not None
    assert printed.notice.kind is NoticeKind.INPUT_OMITTED
    assert printed.notice.reason == "confidence_level_not_stated"
    assert "original=" in printed.notice.band
    assert '"published_page": 276' in printed.notice.band


def test_cho_suito_log10_activity_standard_deviations_are_one_sigma(
    tmp_path: Path,
) -> None:
    from simulator.battery.score import (
        NORMAL_95_TICKET_MULTIPLIER,
        _printed_uncertainty_band,
        point_magnitude,
    )
    from tests.battery.test_migrate import _migrate_real_extract

    migrated = _migrate_real_extract(
        tmp_path, "cho-suito-1994-cas-slag-activities.yaml"
    )
    expected = {
        "cho_suito_1994_t5_acs2_sio2_cn": Decimal("0.10"),
        "cho_suito_1994_t5_acs4_sio2_cn": Decimal("0.23"),
        "cho_suito_1994_t5_cas5_sio2_cn": Decimal("0.15"),
        "cho_suito_1994_t5_cas8_sio2_cn": Decimal("0.22"),
    }
    rows = {
        row.observation_id.rsplit("::", 1)[-1]: row
        for row in migrated.observations.values()
        if row.observation_id.rsplit("::", 1)[-1] in expected
    }
    assert set(rows) == set(expected)
    for observation_id, sigma_dex in expected.items():
        row = rows[observation_id]
        reference = point_magnitude(row.value)
        assert reference is not None
        printed = _printed_uncertainty_band(
            Quantity.ACTIVITY,
            row.uncertainty,
            reference,
            source_observation=row,
        )
        assert printed.notice is None
        assert printed.refusal is None
        assert printed.standard_uncertainty_dex == sigma_dex
        assert printed.band is not None
        assert printed.band.band_basis == "row_printed"
        assert printed.band.value == sigma_dex * NORMAL_95_TICKET_MULTIPLIER


def test_redox_uncertainty_mapping_selects_exact_observation_field() -> None:
    from simulator.battery.score import _printed_uncertainty_band

    identity = Identity(
        quantity=Quantity.FE3_FE2_RATIO,
        species=Species("Fe", Phase.CR),
    )
    observation = F.observation(
        "redox-field-uncertainty",
        "redox-field-experiment",
        identity,
        Decimal("18") / Decimal("7"),
        evidence=EvidenceClass.MEASURED_REDUCED,
        derivation=Derivation(
            relation=score_mod.FERRIC_FRACTION_RELATION,
            inputs=("redox-source-row",),
            parameters=(("original_Fe3_over_FeT", F.located(Decimal("0.72"))),),
            output_unit="dimensionless",
        ),
    )
    uncertainty = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        verbatim={"Fe3_over_FeT": "±0.02", "sigma": "±0.90"},
    )

    printed = _printed_uncertainty_band(
        Quantity.FE3_FE2_RATIO,
        uncertainty,
        Decimal("18") / Decimal("7"),
        source_observation=observation,
    )

    assert printed.refusal is None
    assert printed.band is not None
    assert printed.band.band_basis == "row_printed"
    expected_sigma_log10_ratio = Decimal("0.02") / (
        Decimal(10).ln() * Decimal("0.72") * Decimal("0.28")
    )
    assert abs(
        printed.band.value
        - expected_sigma_log10_ratio * score_mod.NORMAL_95_TICKET_MULTIPLIER
    ) < Decimal("1e-20")

    unparseable = _printed_uncertainty_band(
        Quantity.FE3_FE2_RATIO,
        replace(
            uncertainty,
            verbatim={"Fe3_over_FeT": "not stated", "sigma": "±0.05"},
        ),
        Decimal("0.72"),
        source_observation=observation,
    )
    assert unparseable.band is None
    assert unparseable.refusal is not None
    assert unparseable.refusal["reason"] == "unparseable_printed_uncertainty"

    near_one = F.observation(
        "redox-near-one-uncertainty",
        "redox-near-one-experiment",
        identity,
        Decimal("99"),
        evidence=EvidenceClass.MEASURED_REDUCED,
        derivation=Derivation(
            relation=score_mod.FERRIC_FRACTION_RELATION,
            inputs=("redox-source-row",),
            parameters=(("original_Fe3_over_FeT", F.located(Decimal("0.99"))),),
            output_unit="dimensionless",
        ),
    )
    near_one_band = _printed_uncertainty_band(
        Quantity.FE3_FE2_RATIO,
        uncertainty,
        Decimal("99"),
        source_observation=near_one,
    )
    assert near_one_band.band is None
    assert near_one_band.refusal is not None
    assert near_one_band.refusal["reason"] == (
        "ferric_fraction_uncertainty_linearization_invalid"
    )

    from simulator.battery.score_metrics import populate_numeric

    numeric, reason, _ = populate_numeric(
        quantity=Quantity.FE3_FE2_RATIO,
        candidate=Decimal("100"),
        reference=Decimal("99"),
        source_relation=SourceRelation.UNKNOWN,
        printed_refusal=near_one_band.refusal,
        operation_override=MetricOperation.DEX,
        band_operation=MetricOperation.DEX,
    )
    assert reason is None
    assert numeric is not None
    assert numeric.value.is_finite()
    assert numeric.decision_band is None


def test_delta_fh_printed_uncertainty_uses_absolute_width() -> None:
    quantity = Quantity.DELTA_FH
    identity = Identity(
        quantity=quantity,
        species=Species("H2O", Phase.G),
    )
    uncertainty = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        verbatim={
            "value": "0.25",
            "units": QUANTITY_UNITS[quantity],
            "confidence_level": "one_sigma",
        },
    )
    observation = replace(
        F.observation(
            "delta-fh-printed-width",
            "delta-fh-printed-width-experiment",
            identity,
            Decimal("-241.826"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="delta-fh-printed-width-source",
        ),
        uncertainty=uncertainty,
    )

    printed = score_mod._printed_uncertainty_band(
        quantity,
        uncertainty,
        Decimal("-241.826"),
        source_observation=observation,
    )

    assert printed.refusal is None
    assert printed.band is not None
    assert printed.band.unit == QUANTITY_UNITS[quantity]
    assert printed.band.value == (
        Decimal("0.25") * score_mod.NORMAL_95_TICKET_MULTIPLIER
    )


@pytest.mark.parametrize(
    ("subtype", "source_unit", "scale_unit", "quantity", "reference", "width"),
    (
        ("wt_percent", "wt%", "mass_percent", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, "5.77", "0.09"),
        ("wt_percent", "wt.%", "mass_percent", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, "5.77", "0.09"),
        ("wt_percent", "wt_percent", "mass_percent", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, "5.77", "0.09"),
        ("wt_percent", "mass percent", "mass_percent", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, "5.77", "0.09"),
        ("mole_percent", "mol %", "mole_percent", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, "35", "0.4"),
        ("mole_percent", "mol pct", "mole_percent", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, "35", "0.4"),
        ("mole_percent", "mol%", "mole_percent", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, "35", "0.4"),
        ("mole_percent", "mol.%", "mole_percent", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, "35", "0.4"),
        ("mole_percent", "mole percent", "mole_percent", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, "35", "0.4"),
    ),
)
def test_composition_printed_width_resolves_on_declared_subtype_scale(
    subtype: str,
    source_unit: str,
    scale_unit: str,
    quantity: Quantity,
    reference: str,
    width: str,
) -> None:
    from simulator.battery.score import _printed_uncertainty_band

    # The measured component basis is identity.subtype; the attached bulk
    # composition has its own amount basis and must not supply this scale.
    identity = Identity(
        quantity=quantity,
        species=Species("SiO2", Phase.L),
        composition=State.of(
            Composition(
                "printed_bulk",
                (("SiO2", Decimal("0.9")), ("CaO", Decimal("0.1"))),
                AmountBasis.MOLE_FRACTION,
            )
        ),
        subtype=State.of(subtype),
    )
    uncertainty = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        verbatim={
            "value": width,
            "units": source_unit,
            "confidence_level": "one_sigma",
        },
    )
    observation = replace(
        F.observation(
            "composition-width",
            "composition-width-experiment",
            identity,
            Decimal(reference),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="composition-width-source",
        ),
        uncertainty=uncertainty,
    )

    resolved = _printed_uncertainty_band(
        quantity,
        uncertainty,
        Decimal(reference),
        source_observation=observation,
    )

    operation = score_mod._residual_metric_operation(quantity, observation)
    expected_width = score_mod._metric_uncertainty_width(
        operation,
        quantity,
        Decimal(reference),
        Decimal(width),
        scale_unit,
    )
    assert expected_width is not None
    assert resolved.refusal is None
    assert resolved.notice is None
    assert resolved.band is not None
    assert resolved.band.value == expected_width * score_mod.NORMAL_95_TICKET_MULTIPLIER
    assert resolved.band.unit == (
        "dimensionless"
        if operation in {MetricOperation.RELATIVE, MetricOperation.DEX}
        else scale_unit
    )
    assert score_mod.decision_band_for(
        quantity,
        SourceRelation.INDEPENDENT,
        printed_band=resolved.band,
        operation=operation,
    ) is resolved.band


def test_composition_printed_width_rejects_a_declared_basis_mismatch() -> None:
    from simulator.battery.score import _printed_uncertainty_band

    quantity = Quantity.EQUILIBRIUM_PHASE_COMPOSITION
    identity = Identity(
        quantity=quantity,
        species=Species("SiO2", Phase.L),
        composition=State.of(
            Composition(
                "printed_bulk",
                (("SiO2", Decimal("0.9")), ("CaO", Decimal("0.1"))),
                AmountBasis.MOLE_FRACTION,
            )
        ),
        subtype=State.of("mole_fraction"),
    )
    uncertainty = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        verbatim={
            "value": "0.4",
            "units": "wt%",
            "confidence_level": "one_sigma",
        },
    )
    observation = replace(
        F.observation(
            "composition-width-mismatch",
            "composition-width-experiment",
            identity,
            Decimal("0.35"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="composition-width-source",
        ),
        uncertainty=uncertainty,
    )

    resolved = _printed_uncertainty_band(
        quantity,
        uncertainty,
        Decimal("0.35"),
        source_observation=observation,
    )

    assert resolved.band is None
    assert resolved.refusal == {
        "reason": "printed_uncertainty_unit_unmapped",
        "quantity": quantity.value,
        "source_unit": "wt%",
        "original": score_mod._uncertainty_original(uncertainty),
    }
    derived = DecisionBand(Decimal("0.01"), "dimensionless", "derived_scatter: test")
    assert score_mod.decision_band_for(
        quantity,
        SourceRelation.INDEPENDENT,
        printed_refusal=resolved.refusal,
        derived_band=derived,
        operation=MetricOperation.DEX,
    ) is None


def test_inherited_residue_width_uses_its_oxide_weight_percent_subtype() -> None:
    from simulator.battery.score import _printed_uncertainty_band

    quantity = Quantity.RESIDUE_COMPONENT_COMPOSITION
    identity = Identity(
        quantity=quantity,
        species=Species("MgO", Phase.L),
        composition=State.of(
            Composition(
                "printed_bulk",
                (("SiO2", Decimal("0.9")), ("MgO", Decimal("0.1"))),
                AmountBasis.MOLE_FRACTION,
            )
        ),
        subtype=State.of("oxide_wt_percent"),
    )
    uncertainty = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        verbatim={
            "sigma": "0.17",
            "parent": "series-parent",
            "confidence_level": "one_sigma",
        },
    )
    observation = replace(
        F.observation(
            "inherited-residue-width",
            "residue-width-experiment",
            identity,
            Decimal("10.29"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="residue-width-source",
        ),
        uncertainty=uncertainty,
    )

    resolved = _printed_uncertainty_band(
        quantity,
        uncertainty,
        Decimal("10.29"),
        source_observation=observation,
    )

    assert resolved.refusal is None
    assert resolved.band is not None
    assert resolved.band.value == Decimal("0.17") * score_mod.NORMAL_95_TICKET_MULTIPLIER
    assert resolved.band.unit == "mass_percent"
    assert score_mod.decision_band_for(
        quantity,
        SourceRelation.INDEPENDENT,
        printed_band=resolved.band,
        operation=MetricOperation.ABSOLUTE,
    ) is resolved.band


@pytest.mark.parametrize(
    "quantity", (Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT)
)
def test_source_method_uncertainty_supplies_a_source_method_band(
    quantity: Quantity,
) -> None:
    from simulator.battery.score import NORMAL_95_TICKET_MULTIPLIER

    experiment = F.kems_experiment()
    identity = replace(
        F.activity_identity(endmember_phase=Phase.L), quantity=quantity
    )
    reference = F.observation(
        "source-method-activity",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="source-method-fixture",
    )
    method_uncertainty = SourceMethodUncertainty(
        value=Decimal("0.10"),
        meaning="one_sigma",
        quantity=quantity,
        basis="log10_dex",
        quantity_basis=(
            "log10 activity in dex"
            if quantity is Quantity.ACTIVITY
            else "log10 activity coefficient in dex"
        ),
        locator=F.loc(
            page=12,
            note="The standard deviation of log10(a) is 0.10.",
        ),
    )
    base_work = F.work()
    work = replace(
        base_work,
        source_ids=(*base_work.source_ids, "source-method-fixture"),
        source_method_uncertainties={"source-method-fixture": method_uncertainty},
    )
    context = _context(work, experiment, reference, review="reviewed")
    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        prediction=_predict(Decimal("0.2"), identity),
    )

    assert residual.numeric is not None
    assert residual.numeric.decision_band is not None
    assert residual.numeric.decision_band.band_basis == "source_method"
    assert residual.numeric.decision_band.value == (
        Decimal("0.10") * NORMAL_95_TICKET_MULTIPLIER
    )


@pytest.mark.parametrize(
    ("basis", "value", "meaning", "note", "reference_value", "expected_band", "rule"),
    (
        (
            "relative_percent",
            "10",
            "one_sigma",
            "The standard deviation of log10(a) is 0.10.",
            "0.2",
            "0.08968303352185472833542869883",
            "printed_1sigma",
        ),
        (
            "absolute",
            "0.02",
            "one_sigma",
            "The standard deviation of log10(a) is 0.10.",
            "0.2",
            "0.08968303352185472833542869883",
            "printed_1sigma",
        ),
        (
            "log10_dex",
            "0.20",
            "two_sigma",
            "The standard deviation of log10(a) is 0.10.",
            "0.2",
            "0.20",
            "printed_2sigma",
        ),
        (
            "log10_dex",
            "0.10",
            "one_sigma",
            "An explicitly stated dex uncertainty.",
            "0.2",
            str(Decimal("0.10") * Decimal("1.959963984540054")),
            "printed_1sigma",
        ),
    ),
)
def test_source_method_activity_band_uses_explicit_basis_and_meaning(
    basis: str,
    value: str,
    meaning: str,
    note: str,
    reference_value: str,
    expected_band: str,
    rule: str,
) -> None:
    # Independently, a 10% relative width spans log10(0.9) to log10(1.1);
    # the larger magnitude is log10(10/9), then the 95% one-sigma multiplier
    # gives 0.08968303352185472833542869883. This is the metric's conservative
    # dex width and does not use the production uncertainty converter.
    experiment = F.kems_experiment()
    identity = F.activity_identity(endmember_phase=Phase.L)
    reference = F.observation(
        "source-method-explicit-band",
        experiment.experiment_id,
        identity,
        Decimal(reference_value),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="source-method-explicit-fixture",
    )
    method_uncertainty = SourceMethodUncertainty(
        value=Decimal(value),
        meaning=meaning,
        quantity=Quantity.ACTIVITY,
        basis=basis,
        quantity_basis="activity in the stated basis",
        locator=F.loc(page=12, note=note),
    )
    base_work = F.work()
    work = replace(
        base_work,
        source_ids=(*base_work.source_ids, "source-method-explicit-fixture"),
        source_method_uncertainties={
            "source-method-explicit-fixture": method_uncertainty
        },
    )
    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(work, experiment, reference, review="reviewed"),
        prediction=_predict(Decimal(reference_value), identity),
    )

    assert residual.numeric is not None
    band = residual.numeric.decision_band
    assert band is not None
    assert band.band_basis == "source_method"
    assert band.value == Decimal(expected_band)
    assert band.rule.startswith(f"{rule}:")


@pytest.mark.parametrize(
    ("basis", "value", "expected_reason"),
    (
        ("not_a_basis", Decimal("0.10"), "source_method_uncertainty_basis_unmapped"),
        ("log10_dex", Decimal("0"), "source_method_uncertainty_value_nonpositive"),
    ),
)
def test_source_method_invalid_basis_or_zero_value_refuses_band(
    basis: str, value: Decimal, expected_reason: str
) -> None:
    experiment = F.kems_experiment()
    identity = F.activity_identity(endmember_phase=Phase.L)
    reference = F.observation(
        "source-method-invalid-band",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="source-method-invalid-fixture",
    )
    method_uncertainty = SourceMethodUncertainty(
        value=value,
        meaning="one_sigma",
        quantity=Quantity.ACTIVITY,
        basis=basis,
        quantity_basis="activity in the stated basis",
        locator=F.loc(page=12, note="invalid fixture"),
    )
    base_work = F.work()
    work = replace(
        base_work,
        source_ids=(*base_work.source_ids, "source-method-invalid-fixture"),
        source_method_uncertainties={
            "source-method-invalid-fixture": method_uncertainty
        },
    )
    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(work, experiment, reference, review="reviewed"),
        prediction=_predict(Decimal("0.2"), identity),
    )

    assert residual.numeric is not None
    assert residual.numeric.decision_band is None
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.DECISION_RULE_MISSING
    assert residual.refusal.detail["reason"] == expected_reason


@pytest.mark.parametrize(
    ("field_quantity", "quantity"),
    (
        (Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT),
        (Quantity.ACTIVITY, Quantity.P_PARTIAL),
        (Quantity.ACTIVITY, Quantity.FE3_FE2_RATIO),
        (Quantity.ACTIVITY_COEFFICIENT, Quantity.ACTIVITY),
    ),
)
def test_source_method_uncertainty_does_not_band_other_quantities(
    field_quantity: Quantity, quantity: Quantity,
) -> None:
    experiment = F.kems_experiment()
    if quantity is Quantity.ACTIVITY_COEFFICIENT:
        identity = replace(F.activity_identity(), quantity=quantity)
        value = Decimal("0.2")
    elif quantity is Quantity.ACTIVITY:
        identity = F.activity_identity()
        value = Decimal("0.2")
    elif quantity is Quantity.P_PARTIAL:
        na = State.not_applicable("not an activity identity axis for partial pressure")
        identity = replace(
            F.activity_identity(),
            quantity=quantity,
            per=na,
            reference_state=na,
        )
        value = Decimal("1")
    else:
        na = State.not_applicable("not a redox identity axis")
        identity = replace(
            F.activity_identity(formula="Fe"),
            quantity=quantity,
            species=Species("Fe", Phase.L),
            per=na,
            reference_state=na,
        )
        value = Decimal("0.72")
    reference = F.observation(
        f"activity-method-{quantity.value}",
        experiment.experiment_id,
        identity,
        value,
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="activity-method-fixture",
    )
    method_uncertainty = SourceMethodUncertainty(
        value=Decimal("0.10"),
        meaning="one_sigma",
        quantity=field_quantity,
        basis="log10_dex",
        quantity_basis=(
            "log10 activity in dex"
            if field_quantity is Quantity.ACTIVITY
            else "log10 activity coefficient in dex"
        ),
        locator=F.loc(
            page=12, note="The standard deviation of log10(a) is 0.10."
        ),
    )
    base_work = F.work()
    work = replace(
        base_work,
        source_ids=(*base_work.source_ids, "activity-method-fixture"),
        source_method_uncertainties={"activity-method-fixture": method_uncertainty},
    )
    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(work, experiment, reference, review="reviewed"),
        prediction=_predict(value, identity),
    )

    assert residual.numeric is not None
    assert residual.numeric.decision_band is None
    assert residual.status is ResidualStatus.NO_BAND
    assert not (
        residual.refusal is not None
        and residual.refusal.detail.get("reason")
        == "printed_uncertainty_unit_unmapped"
    )


def test_fusion_identity_flag_uses_preconversion_source_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    experiment = F.kems_experiment()
    source_identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=Decimal("1600"),
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        ),
        "quartz",
    )
    reference = F.observation(
        "preconversion-source-polymorph",
        experiment.experiment_id,
        source_identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-preconversion-source-polymorph",
    )
    from simulator.battery.score import fusion_comparison_reference
    import simulator.battery.score as score_module

    original_unspecified = score_module._source_polymorph_is_unspecified
    inspected_polymorphs = []

    def record_polymorph(polymorph):
        inspected_polymorphs.append(polymorph)
        return original_unspecified(polymorph)

    monkeypatch.setattr(
        score_module, "_source_polymorph_is_unspecified", record_polymorph
    )

    converted = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    candidate_identity = _with_activity_reference_polymorph(
        converted.identity, None
    )
    residual, _candidate = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        prediction=_predict(converted.value.point, candidate_identity),
    )

    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert inspected_polymorphs[-1] == (
        source_identity.reference_state.value.endmember.polymorph
    )


def test_pooled_log_pressure_sd_known_replicates() -> None:
    from simulator.battery.score import pooled_log_pressure_sd

    assert pooled_log_pressure_sd(((-1, 0, 1), (9, 10, 11))) == Decimal("1")


def test_kems_band_derives_known_replicate_scatter() -> None:
    from simulator.battery.score import derive_kems_partial_pressure_band

    experiment = F.kems_experiment()
    identity = replace(
        _partial_identity(),
        total_pressure_Pa=State.of(Decimal("1e-6")),
    )
    rows = tuple(
        F.observation(
            f"kems-replicate-{index}",
            experiment.experiment_id,
            identity,
            Decimal(value),
            evidence=EvidenceClass.MEASURED_DIRECT,
        )
        for index, value in enumerate(("10", "100"))
    )
    band = derive_kems_partial_pressure_band(
        {row.observation_id: row for row in rows},
        {experiment.experiment_id: experiment},
    )

    assert band is not None
    assert band.unit == "dimensionless"
    assert band.value == Decimal("0.5").sqrt()
    assert "replicate scatter" in band.rule


def test_kems_band_prefers_printed_envelope_over_replicate_scatter() -> None:
    from simulator.battery.score import derive_kems_partial_pressure_band

    experiment = F.kems_experiment()
    identity = _partial_identity()
    printed = replace(
        F.observation(
            "kems-printed-with-replicates",
            experiment.experiment_id,
            identity,
            Decimal("10"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="kems-042-plante-1979",
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim={
                "temperature_quote": (
                    "At 1500 K, the estimated 20 K error yields an error "
                    "in K pressure of about 40 percent."
                )
            },
        ),
    )
    replicates = tuple(
        F.observation(
            f"kems-replicate-{index}",
            experiment.experiment_id,
            identity,
            Decimal(value),
            evidence=EvidenceClass.MEASURED_DIRECT,
        )
        for index, value in enumerate(("10", "100"))
    )
    band = derive_kems_partial_pressure_band(
        {row.observation_id: row for row in (printed, *replicates)},
        {experiment.experiment_id: experiment},
    )

    assert band is not None
    assert band.value == Decimal("1.4").ln() / Decimal("10").ln()
    assert "source-printed pressure envelope" in band.rule


def test_kems_printed_pressure_envelope_excludes_validation_flagged_rows() -> None:
    from simulator.battery.score import (
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
        _initial_charge_composition_notice,
        _observation_flagged_strata,
        derive_kems_partial_pressure_band,
    )
    from simulator.battery.records import INITIAL_CHARGE_ONLY_PROXY_NOTICE
    from simulator.battery.validity import run_validity_gates

    # Without printed orifice Kn or same-point conditions, pressure cannot
    # verify the regime.
    experiment = F.kems_experiment("initial-charge-proxy-band", kn=None)
    composition = Composition(
        basis="printed_mole_fraction",
        components=(("CaO", Decimal("0.25")), ("SiO2", Decimal("0.75"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    proxy = replace(composition, proxy_flag=INITIAL_CHARGE_ONLY_PROXY_FLAG)
    row = replace(
        F.observation(
            "validation-flagged-pressure-envelope-row",
            experiment.experiment_id,
            replace(_partial_identity(), composition=State.of(proxy)),
            Decimal("10"),
            evidence=EvidenceClass.MEASURED_DIRECT,
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="The source reports pressure errors no higher than 7%.",
        ),
        # The row has no point-condition record from which to admit a same-
        # point pressure for the missing-Kn regime fallback.
        point_conditions=None,
    )
    row = replace(
        row,
        evidence=replace(row.evidence, original_method_class="measured_direct"),
    )
    proxy_notice = _initial_charge_composition_notice(row)
    assert proxy_notice is not None
    row = replace(row, notices=(proxy_notice,))
    assert INITIAL_CHARGE_ONLY_PROXY_NOTICE in proxy_notice.reason
    gates = run_validity_gates(
        experiment, row, point_observations=(row,)
    )
    strata = _observation_flagged_strata(
        row,
        {experiment.experiment_id: experiment},
        {experiment.experiment_id: (row,)},
    )
    band = derive_kems_partial_pressure_band(
        {row.observation_id: row}, {experiment.experiment_id: experiment}
    )

    assert not gates.passed
    assert gates.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    assert gates.primary_check == "in_cell_partial_pressure_sum"
    assert FLAGGED_STRATUM_UNVERIFIED_APPARATUS in strata
    assert band is None


@pytest.mark.parametrize("raw_pressure", ("<1e-5", "NaN"))
def test_unknown_composition_skips_invalid_same_point_pressure_candidate(
    raw_pressure: str,
) -> None:
    experiment = F.kems_experiment("invalid-same-point-pressure", kn=None)
    identity = replace(_partial_identity(), composition=None)
    observation = F.observation(
        "invalid-same-point-pressure",
        experiment.experiment_id,
        identity,
        Decimal("1e-5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    observation = replace(
        observation,
        point_conditions={"same_point": F.located("same point", page=5)},
    )
    # Simulate a malformed legacy/raw point that bypassed Value's constructor.
    # The validator must report it as unusable evidence instead of aborting the
    # whole score shard while Decimal parses the printed token.
    object.__setattr__(observation.value, "point", raw_pressure)

    gates = effusion_regime_unverified(
        experiment,
        Quantity.P_PARTIAL,
        observation=observation,
        point_observations=(observation,),
    )

    assert gates.passed is False
    assert gates.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    pressure_check = next(
        check for check in gates.checks if check.name == "in_cell_partial_pressure_sum"
    )
    assert pressure_check.detail["reason"] == (
        "no admitted printed partial pressures at this exact point"
    )
    assert pressure_check.detail["typed_reason"] == (
        RefusalReason.EFFUSION_REGIME_UNVERIFIED.value
    )
    assert pressure_check.detail["skipped_pressure_candidates"] == [
        {
            "observation_id": "invalid-same-point-pressure",
            "typed_reason": RefusalReason.EFFUSION_REGIME_UNVERIFIED.value,
            "detail": "candidate pressure point is not a finite positive decimal",
        }
    ]


def _raw_composition(components: object) -> Composition:
    composition = Composition(
        basis="printed_mole_fraction",
        components=(("Na2O", Decimal("1")),),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    object.__setattr__(composition, "components", components)
    return composition


@pytest.mark.parametrize("raw_amount", ("<0.03", "tr"))
@pytest.mark.parametrize(
    ("candidate_temperature", "composition_detail_expected"),
    (("1500", True), ("1600", False)),
)
def test_malformed_candidate_composition_is_skipped_after_point_filters(
    raw_amount: str,
    candidate_temperature: str,
    composition_detail_expected: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    experiment = F.kems_experiment("invalid-same-experiment-composition", kn=None)
    composition = Composition(
        basis="printed_mole_fraction",
        components=(("Na2O", Decimal("1")),),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    identity = replace(
        _partial_identity(),
        temperature_K=State.of(Decimal("1500")),
        composition=State.of(composition),
    )
    observation = F.observation(
        "valid-same-point-pressure",
        experiment.experiment_id,
        identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )

    # Raw legacy extract data can bypass Composition's typed constructor.
    malformed_composition = _raw_composition((("Na2O", raw_amount),))
    malformed_state = State.of(malformed_composition)
    candidate_identity = replace(
        identity,
        temperature_K=State.of(Decimal(candidate_temperature)),
        composition=malformed_state,
    )
    candidate = F.observation(
        f"malformed-composition-{candidate_temperature}-{raw_amount}",
        experiment.experiment_id,
        candidate_identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )

    original_composition_components = validity_mod._composition_components
    malformed_composition_calls = []

    def count_malformed_composition_calls(value, **kwargs):
        if value is malformed_state:
            malformed_composition_calls.append(value)
        return original_composition_components(value, **kwargs)

    monkeypatch.setattr(
        validity_mod, "_composition_components", count_malformed_composition_calls
    )

    gates = effusion_regime_unverified(
        experiment,
        Quantity.P_PARTIAL,
        observation=observation,
        point_observations=(observation, candidate),
    )

    assert gates.passed is True
    pressure_check = next(
        check for check in gates.checks if check.name == "in_cell_partial_pressure_sum"
    )
    if composition_detail_expected:
        assert len(malformed_composition_calls) == 1
        assert pressure_check.detail["skipped_composition_candidates"] == [
            {
                "observation_id": candidate.observation_id,
                "typed_reason": RefusalReason.EFFUSION_REGIME_UNVERIFIED.value,
                "detail": "composition component amount is not a decimal",
            }
        ]
    else:
        assert malformed_composition_calls == []
        assert "skipped_composition_candidates" not in pressure_check.detail


# The resolver reads identity first, then point-condition aliases in mapping
# order. Exercise both alias orders and probe sample-start as an excluded source.
_POINT_COMPOSITION_ALIAS_ORDERS = (
    validity_mod._POINT_COMPOSITION_CONDITION_ALIASES,
    tuple(reversed(validity_mod._POINT_COMPOSITION_CONDITION_ALIASES)),
)
_COMPOSITION_SOURCE_ORDERS = tuple(
    (
        "identity.composition",
        *(f"point_conditions.{alias}" for alias in alias_order),
        "experiment.sample.initial_composition",
    )
    for alias_order in _POINT_COMPOSITION_ALIAS_ORDERS
)
_MALFORMED_LATER_COMPOSITION_SOURCE_PAIRS = tuple(
    (source_order, source_order[earlier], source_order[later])
    for source_order in _COMPOSITION_SOURCE_ORDERS
    for earlier in range(len(source_order))
    for later in range(earlier + 1, len(source_order))
)


@pytest.mark.parametrize(
    ("source_order", "malformed_source", "valid_later_source"),
    _MALFORMED_LATER_COMPOSITION_SOURCE_PAIRS,
    ids=[
        f"{'-'.join(source_order[1:-1])}:{earlier}-before-{later}"
        for source_order, earlier, later in _MALFORMED_LATER_COMPOSITION_SOURCE_PAIRS
    ],
)
def test_first_declared_composition_source_controls_pressure_candidate_matching(
    source_order: tuple[str, ...],
    malformed_source: str,
    valid_later_source: str,
) -> None:
    composition = _raw_composition((("Na2O", Decimal("1")),))
    # Raw legacy extract data can bypass Composition's typed constructor.
    malformed_composition = _raw_composition((("Na2O", "tr"),))
    point_condition_alias_order = tuple(
        source.partition(".")[2]
        for source in source_order
        if source.startswith("point_conditions.")
    )

    def score_candidate(*, include_malformed_source: bool):
        experiment = F.kems_experiment(
            f"composition-source-order-{include_malformed_source}", kn=None
        )
        experiment = replace(
            experiment,
            sample=replace(
                experiment.sample,
                initial_composition=F.located(composition),
            ),
        )
        identity = replace(
            _partial_identity(),
            temperature_K=State.of(Decimal("1500")),
            composition=State.of(composition),
        )
        valid_observation = F.observation(
            "valid-one-pascal-reading",
            experiment.experiment_id,
            identity,
            Decimal("1"),
            evidence=EvidenceClass.MEASURED_DIRECT,
        )
        candidate_identity = replace(identity, composition=None)
        if include_malformed_source and malformed_source == "identity.composition":
            candidate_identity = replace(
                candidate_identity,
                composition=State.of(malformed_composition),
            )

        target_conditions = dict(valid_observation.point_conditions or {})
        candidate_conditions = dict(target_conditions)
        for alias in point_condition_alias_order:
            source = f"point_conditions.{alias}"
            if source == valid_later_source:
                condition = F.located(composition)
                target_conditions[alias] = condition
                candidate_conditions[alias] = condition
            elif include_malformed_source and source == malformed_source:
                condition = F.located(malformed_composition)
                target_conditions[alias] = condition
                candidate_conditions[alias] = condition
        valid_observation = replace(
            valid_observation, point_conditions=target_conditions
        )
        malformed_candidate = F.observation(
            f"eleven-pascal-reading-{include_malformed_source}",
            experiment.experiment_id,
            candidate_identity,
            Decimal("11"),
            evidence=EvidenceClass.MEASURED_DIRECT,
        )
        malformed_candidate = replace(
            malformed_candidate, point_conditions=candidate_conditions
        )
        gates = effusion_regime_unverified(
            experiment,
            Quantity.P_PARTIAL,
            observation=valid_observation,
            point_observations=(valid_observation, malformed_candidate),
        )
        pressure_check = next(
            check
            for check in gates.checks
            if check.name == "in_cell_partial_pressure_sum"
        )
        return valid_observation, malformed_candidate, gates, pressure_check

    valid_observation, malformed_candidate, gates, pressure_check = score_candidate(
        include_malformed_source=True
    )
    assert gates.passed is True
    assert pressure_check.detail["printed_partial_pressure_sum_Pa"] == "1"
    assert pressure_check.detail["included_observation_ids"] == [
        valid_observation.observation_id
    ]
    assert pressure_check.detail["skipped_composition_candidates"] == [
        {
            "observation_id": malformed_candidate.observation_id,
            "typed_reason": RefusalReason.EFFUSION_REGIME_UNVERIFIED.value,
            "detail": "composition component amount is not a decimal",
        }
    ]

    valid_observation, candidate, gates, pressure_check = score_candidate(
        include_malformed_source=False
    )
    if valid_later_source == "experiment.sample.initial_composition":
        # The initial charge is not a run-composition source for this gate.
        assert gates.passed is True
        assert pressure_check.detail["printed_partial_pressure_sum_Pa"] == "1"
        assert pressure_check.detail["included_observation_ids"] == [
            valid_observation.observation_id
        ]
        assert "skipped_composition_candidates" not in pressure_check.detail
    else:
        # An absent earlier source permits the later declared alias to match.
        assert gates.passed is False
        assert gates.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
        assert pressure_check.detail["printed_partial_pressure_sum_Pa"] == "11"
        assert pressure_check.detail["included_observation_ids"] == [
            candidate.observation_id
        ]


@pytest.mark.parametrize(
    ("components", "expected_detail"),
    (
        (
            (("Na2O", "tr"),),
            "composition component amount is not a decimal",
        ),
        (
            (("Na2O", Decimal("-0.1")),),
            "composition component amount is negative",
        ),
        (
            (("Na2O", Decimal("NaN")),),
            "composition component amount is not finite",
        ),
        ((("Na2O",),), "composition component entry is malformed"),
        ((), "composition component list is empty or malformed"),
    ),
    ids=("not-decimal", "negative", "non-finite", "malformed-entry", "empty"),
)
def test_malformed_candidate_composition_shapes_have_typed_gate_details(
    components: object,
    expected_detail: str,
) -> None:
    composition = _raw_composition((("Na2O", Decimal("1")),))
    malformed_composition = _raw_composition(components)
    experiment = F.kems_experiment("malformed-composition-shapes", kn=None)
    identity = replace(
        _partial_identity(),
        temperature_K=State.of(Decimal("1500")),
        composition=State.of(composition),
    )
    valid_observation = F.observation(
        "valid-one-pascal-composition-shape",
        experiment.experiment_id,
        identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    candidate = F.observation(
        "malformed-eleven-pascal-composition-shape",
        experiment.experiment_id,
        replace(identity, composition=State.of(malformed_composition)),
        Decimal("11"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    candidate = replace(
        candidate,
        point_conditions=valid_observation.point_conditions,
    )

    gates = effusion_regime_unverified(
        experiment,
        Quantity.P_PARTIAL,
        observation=valid_observation,
        point_observations=(valid_observation, candidate),
    )

    pressure_check = next(
        check for check in gates.checks if check.name == "in_cell_partial_pressure_sum"
    )
    assert gates.passed is True
    assert pressure_check.detail["printed_partial_pressure_sum_Pa"] == "1"
    assert pressure_check.detail["included_observation_ids"] == [
        valid_observation.observation_id
    ]
    assert pressure_check.detail["skipped_composition_candidates"] == [
        {
            "observation_id": candidate.observation_id,
            "typed_reason": RefusalReason.EFFUSION_REGIME_UNVERIFIED.value,
            "detail": expected_detail,
        }
    ]


def test_kems_inter_source_catalog_excludes_uncalibrated_pressures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import simulator.battery.score as score_module
    from simulator.battery.score import _source_band_catalog

    experiment = F.kems_experiment("calibrated-kems")
    uncalibrated_experiment = F.kems_experiment(
        "uncalibrated-kems", kn=None, calibrated=False
    )
    identity = replace(
        _partial_identity(),
        total_pressure_Pa=State.of(Decimal("1e-6")),
        reaction=None,
        reference_state=None,
        reservoir=None,
    )
    rows = tuple(
        F.observation(
            f"calibrated-source-{index}",
            experiment.experiment_id,
            identity,
            Decimal(value),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id=f"calibrated-source-{index}",
        )
        for index, value in enumerate(("10", "100"))
    )
    work = F.work()

    def context_for(rows, experiments):
        return ScoreContext(
            works={work.work_id: work},
            experiments=experiments,
            observations={row.observation_id: row for row in rows},
            extract_review={row.source_id: "reviewed" for row in rows},
            hostname="test",
            root=tmp_path,
        )

    calibrated_context = context_for(
        rows, {experiment.experiment_id: experiment}
    )
    calibrated_bands, _records, _no_band_reasons = _source_band_catalog(
        calibrated_context, {}
    )

    assert len(calibrated_bands) == 1
    calibrated_band = next(iter(calibrated_bands.values()))
    assert calibrated_band.unit == "dimensionless"
    assert calibrated_band.value == Decimal("1.452923475835081740375596191")

    uncalibrated_row = replace(
        _uncalibrated_kems_partial_row(
            uncalibrated_experiment, "uncalibrated-kems-pressure", Decimal("1")
        ),
        identity=identity,
        source_id="uncalibrated-source",
    )
    mixed_rows = (*rows, uncalibrated_row)
    mixed_context = context_for(
        mixed_rows,
        {
            experiment.experiment_id: experiment,
            uncalibrated_experiment.experiment_id: uncalibrated_experiment,
        },
    )
    mixed_bands, _records, _no_band_reasons = _source_band_catalog(
        mixed_context, {}
    )

    clean_residuals, _ = score_store(
        calibrated_context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        rail=Rail.VAPOUR,
        predict=_partial_prediction,
    )
    mixed_residuals, _ = score_store(
        mixed_context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        rail=Rail.VAPOUR,
        predict=_partial_prediction,
    )
    clean_by_reference = {row.reference: row for row in clean_residuals}
    mixed_by_reference = {row.reference: row for row in mixed_residuals}
    assert clean_by_reference[rows[1].observation_id].status is ResidualStatus.MISMATCH
    assert mixed_by_reference[rows[1].observation_id].status is ResidualStatus.MISMATCH
    assert (
        mixed_by_reference[rows[1].observation_id].numeric.decision_band
        == calibrated_band
    )
    bad_residual = mixed_by_reference[uncalibrated_row.observation_id]
    assert bad_residual.execution.state is ExecutionState.PRODUCED
    assert bad_residual.status is ResidualStatus.NO_BAND
    assert bad_residual.numeric is not None
    assert bad_residual.numeric.decision_band is None
    assert any(
        notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        and notice.reason.startswith("calibration_not_grounded:")
        for notice in bad_residual.notices
    )

    def assert_no_borrowed_band(residual) -> None:
        assert residual.status is ResidualStatus.NO_BAND
        assert residual.numeric is not None
        assert residual.numeric.decision_band is None

    original_compile = score_module._compile_residual_with_lineage

    def let_derived_band_through(reference, *args, **kwargs):
        residual, candidate = original_compile(reference, *args, **kwargs)
        if (
            reference.observation_id == uncalibrated_row.observation_id
            and residual.numeric is not None
        ):
            numeric = replace(residual.numeric, decision_band=calibrated_band)
            residual = replace(
                residual,
                numeric=numeric,
                status=score_module.match_status(numeric),
            )
        return residual, candidate

    with monkeypatch.context() as mutation:
        mutation.setattr(
            score_module,
            "_compile_residual_with_lineage",
            let_derived_band_through,
        )
        mutated_residuals, _ = score_store(
            mixed_context,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            rail=Rail.VAPOUR,
            predict=_partial_prediction,
        )
    mutated_bad_residual = next(
        row
        for row in mutated_residuals
        if row.reference == uncalibrated_row.observation_id
    )
    assert mutated_bad_residual.numeric is not None
    assert mutated_bad_residual.numeric.decision_band == calibrated_band
    with pytest.raises(AssertionError):
        assert_no_borrowed_band(mutated_bad_residual)

    printed_row = replace(
        uncalibrated_row,
        observation_id="uncalibrated-kems-pressure-printed",
        source_id="uncalibrated-source-printed",
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="± 0.01 Pa",
        ),
    )
    printed_context = context_for(
        (*rows, printed_row),
        {
            experiment.experiment_id: experiment,
            uncalibrated_experiment.experiment_id: uncalibrated_experiment,
        },
    )
    printed_residuals, _ = score_store(
        printed_context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        rail=Rail.VAPOUR,
        predict=_partial_prediction,
    )
    printed_residual = next(
        row for row in printed_residuals if row.reference == printed_row.observation_id
    )
    assert printed_residual.numeric is not None
    assert printed_residual.numeric.decision_band is not None
    assert printed_residual.numeric.decision_band.band_basis == "row_printed"
    assert printed_residual.score_eligible is False

    assert mixed_bands == calibrated_bands
    assert next(iter(mixed_bands.values())).value == Decimal(
        "1.452923475835081740375596191"
    )

    uncalibrated_only = tuple(
        replace(
            _uncalibrated_kems_partial_row(
                uncalibrated_experiment,
                f"uncalibrated-source-{index}",
                Decimal(value),
            ),
            identity=identity,
            source_id=f"uncalibrated-source-{index}",
        )
        for index, value in enumerate(("10", "100", "1000"))
    )
    uncalibrated_context = context_for(
        uncalibrated_only,
        {uncalibrated_experiment.experiment_id: uncalibrated_experiment},
    )
    uncalibrated_bands, _records, _no_band_reasons = _source_band_catalog(
        uncalibrated_context, {}
    )
    assert uncalibrated_bands == {}


def test_ungrounded_knudsen_nonpressure_rows_still_donate_source_band(
    tmp_path: Path,
) -> None:
    from simulator.battery.score import _source_band_catalog

    tabulation = F.tabulation_experiment("tabulated-delta-g")
    ungrounded_kems = F.kems_experiment(
        "ungrounded-kems-delta-g", kn=None, calibrated=False
    )
    identity = F.oxide_identity("CaO", Phase.L, T_K=Decimal("1200"))
    rows = (
        F.observation(
            "tabulated-delta-g-a",
            tabulation.experiment_id,
            identity,
            Decimal("10"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="delta-g-source-a",
        ),
        F.observation(
            "tabulated-delta-g-b",
            tabulation.experiment_id,
            identity,
            Decimal("20"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="delta-g-source-b",
        ),
        F.observation(
            "ungrounded-kems-delta-g",
            ungrounded_kems.experiment_id,
            identity,
            Decimal("15"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="ungrounded-kems-source",
        ),
    )
    work = F.work()
    context = ScoreContext(
        works={work.work_id: work},
        experiments={
            tabulation.experiment_id: tabulation,
            ungrounded_kems.experiment_id: ungrounded_kems,
        },
        observations={row.observation_id: row for row in rows},
        extract_review={row.source_id: "reviewed" for row in rows},
        hostname="test",
        root=tmp_path,
    )

    bands, records, _no_band_reasons = _source_band_catalog(context, {})

    assert len(bands) == 1
    assert records[0]["source_ids"] == [
        "delta-g-source-a",
        "delta-g-source-b",
        "ungrounded-kems-source",
    ]


@pytest.mark.parametrize(
    "calibration_path",
    ("low_kn", "high_background", "not_published", "missing_locator"),
)
def test_kems_band_populations_exclude_all_ungrounded_calibrations(
    calibration_path: str,
    tmp_path: Path,
) -> None:
    from simulator.battery.score import (
        _source_band_catalog,
        derive_kems_partial_pressure_band,
    )

    calibrated = F.kems_experiment("calibrated-kems")
    uncalibrated = F.kems_experiment(
        "ungrounded-kems",
        kn=Decimal("1") if calibration_path == "low_kn" else Decimal("20"),
        total_P=(
            Decimal("0.1")
            if calibration_path == "high_background"
            else Decimal("1e-6")
        ),
        calibrated=False,
    )
    if calibration_path == "not_published":
        uncalibrated = replace(
            uncalibrated,
            apparatus=replace(
                uncalibrated.apparatus,
                calibration={
                    "standard": Located(
                        State.unknown("not published"), locator=F.loc(page=4)
                    )
                },
            ),
        )
    elif calibration_path == "missing_locator":
        uncalibrated = replace(
            uncalibrated,
            apparatus=replace(
                uncalibrated.apparatus,
                calibration={"standard": Located(State.of("Ag"))},
            ),
        )

    identity = replace(
        _partial_identity(),
        total_pressure_Pa=State.of(Decimal("1e-6")),
        reaction=None,
        reference_state=None,
        reservoir=None,
    )
    printed_error = Uncertainty(
        kind=UncertaintyKind.PRINTED, verbatim="10% pressure error"
    )
    calibrated_rows = tuple(
        replace(
            F.observation(
                f"calibrated-kems-{index}",
                calibrated.experiment_id,
                identity,
                Decimal(value),
                evidence=EvidenceClass.MEASURED_DIRECT,
                source_id=f"calibrated-kems-{index}",
            ),
            uncertainty=printed_error,
        )
        for index, value in enumerate(("10", "100"))
    )
    uncalibrated_row = replace(
        F.observation(
            "ungrounded-kems-row",
            uncalibrated.experiment_id,
            identity,
            Decimal("1000"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="ungrounded-kems-source",
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED, verbatim="100% pressure error"
        ),
    )
    experiments = {
        calibrated.experiment_id: calibrated,
        uncalibrated.experiment_id: uncalibrated,
    }

    calibrated_pressure_band = derive_kems_partial_pressure_band(
        {row.observation_id: row for row in calibrated_rows}, experiments
    )
    mixed_pressure_band = derive_kems_partial_pressure_band(
        {
            row.observation_id: row
            for row in (*calibrated_rows, uncalibrated_row)
        },
        experiments,
    )
    assert calibrated_pressure_band is not None

    work = F.work()

    def context_for(rows):
        return ScoreContext(
            works={work.work_id: work},
            experiments=experiments,
            observations={row.observation_id: row for row in rows},
            extract_review={row.source_id: "reviewed" for row in rows},
            hostname="test",
            root=tmp_path,
        )

    calibrated_catalog, _records, _reasons = _source_band_catalog(
        context_for(calibrated_rows), {}
    )
    mixed_catalog, _records, _reasons = _source_band_catalog(
        context_for((*calibrated_rows, uncalibrated_row)), {}
    )
    assert len(calibrated_catalog) == 1
    assert (
        mixed_pressure_band == calibrated_pressure_band,
        mixed_catalog == calibrated_catalog,
    ) == (True, True), calibration_path


@pytest.mark.parametrize(
    "reason",
    (
        "calibration_not_grounded: no calibration is recorded",
        "method_unknown: published pressure series has no stated method",
        "apparatus_unverified: geometry is not verified",
    ),
)
def test_preserved_uapp_partial_pressure_does_not_donate_to_store_band(
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.score as score_module
    from simulator.battery.score import derive_kems_partial_pressure_band

    experiment = F.kems_experiment("ruled-uapp-kems")
    identity = replace(
        _partial_identity(),
        total_pressure_Pa=State.of(Decimal("1e-6")),
    )
    printed_error = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        verbatim="10% pressure error",
    )
    clean_rows = tuple(
        replace(
            F.observation(
                f"clean-kems-{index}",
                experiment.experiment_id,
                identity,
                Decimal(value),
                evidence=EvidenceClass.MEASURED_DIRECT,
                source_id=f"clean-kems-{index}",
            ),
            uncertainty=printed_error,
        )
        for index, value in enumerate(("10", "100"))
    )
    preserved = replace(
        F.observation(
            "ruled-uapp-kems-row",
            experiment.experiment_id,
            identity,
            Decimal("1000"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="ruled-uapp-kems-source",
            notices=(
                Notice(
                    kind=NoticeKind.UNVERIFIED_APPARATUS,
                    affected_quantities=(Quantity.P_PARTIAL,),
                    reason=reason,
                    origin="ruled-uapp-kems-row",
                ),
            ),
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="100% pressure error",
        ),
    )
    experiments = {experiment.experiment_id: experiment}
    clean_band = derive_kems_partial_pressure_band(
        {row.observation_id: row for row in clean_rows}, experiments
    )
    with_preserved = {
        row.observation_id: row for row in (*clean_rows, preserved)
    }
    assert clean_band is not None
    assert derive_kems_partial_pressure_band(with_preserved, experiments) == clean_band

    # Mutation probe: removing the shared apparatus-stratum result admits this
    # wider printed envelope and changes the store-wide band.
    with monkeypatch.context() as mutation:
        mutation.setattr(
            score_module,
            "_observation_flagged_strata",
            lambda *_args, **_kwargs: (),
        )
        mutated = derive_kems_partial_pressure_band(with_preserved, experiments)
        with pytest.raises(AssertionError):
            assert mutated == clean_band


def test_uncalibrated_kems_partial_pressure_is_excluded_from_band_population() -> None:
    from simulator.battery.score import derive_kems_partial_pressure_band

    uncalibrated = F.kems_experiment(kn=None, calibrated=False)
    uncertainty = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        verbatim="10% pressure error",
    )
    uncalibrated_rows = tuple(
        replace(
            _uncalibrated_kems_partial_row(
                uncalibrated,
                f"uncalibrated-kems-replicate-{index}",
                Decimal(value),
            ),
            uncertainty=uncertainty,
        )
        for index, value in enumerate(("10", "100"))
    )
    calibrated = F.kems_experiment("calibrated-kems")
    identity = replace(
        _partial_identity(),
        total_pressure_Pa=State.of(Decimal("1e-6")),
    )
    calibrated_rows = tuple(
        F.observation(
            f"calibrated-kems-replicate-{index}",
            calibrated.experiment_id,
            identity,
            Decimal(value),
            evidence=EvidenceClass.MEASURED_DIRECT,
        )
        for index, value in enumerate(("10", "100"))
    )
    experiments = {
        uncalibrated.experiment_id: uncalibrated,
        calibrated.experiment_id: calibrated,
    }
    only_uncalibrated = {
        row.observation_id: row for row in uncalibrated_rows
    }
    calibrated_band = derive_kems_partial_pressure_band(
        {row.observation_id: row for row in calibrated_rows}, experiments
    )
    mixed_band = derive_kems_partial_pressure_band(
        {
            row.observation_id: row
            for row in (*calibrated_rows, *uncalibrated_rows)
        },
        experiments,
    )

    assert derive_kems_partial_pressure_band(
        only_uncalibrated, experiments
    ) is None
    assert calibrated_band is not None
    assert mixed_band == calibrated_band
    flagged_reference = uncalibrated_rows[0]
    residual, _ = compile_residual(
        flagged_reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(
            F.work(), uncalibrated, flagged_reference, review="reviewed"
        ),
        prediction=_partial_prediction(
            Engine.INTERNAL_ANALYTICAL, flagged_reference
        ),
    )
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.numeric.decision_band is None


def test_inferred_cell_replicates_do_not_move_fallback_band() -> None:
    from simulator.battery.enums import CellMaterial
    from simulator.battery.score import derive_kems_partial_pressure_band

    inference = Derivation(
        relation="inferred from printed Mo oxide ions",
        inputs=("Mo+;MoO+;MoO2+;MoO3+",),
        parameters=(),
        output_unit="cell material",
    )
    flagged, flagged_context, flagged_bench, _ = _cell_material_score_case(
        CellMaterial.MO, inference
    )
    flagged_exp = flagged_context.experiments[flagged.experiment_id]
    flagged_replica = replace(
        flagged,
        observation_id="inferred-replica",
        value=Value.point_of(Decimal("1e-3")),
    )
    clean_exp = replace(flagged_exp, experiment_id="clean-kems", bench_id="clean-cell")
    clean_rows = tuple(
        replace(
            flagged,
            observation_id=observation_id,
            experiment_id=clean_exp.experiment_id,
            value=Value.point_of(Decimal(value)),
        )
        for observation_id, value in (("clean-row", "1e-6"), ("clean-replica", "2e-6"))
    )
    clean_bench = replace(
        flagged_bench,
        id="clean-cell",
        cell_materials=(F.located(CellMaterial.PT),),
    )
    experiments = {
        flagged_exp.experiment_id: flagged_exp,
        clean_exp.experiment_id: clean_exp,
    }
    baseline = {row.observation_id: row for row in clean_rows}
    mixed = {
        row.observation_id: row
        for row in (*clean_rows, flagged, flagged_replica)
    }

    clean_band = derive_kems_partial_pressure_band(
        baseline, experiments, benches={clean_bench.id: clean_bench}
    )
    mixed_band = derive_kems_partial_pressure_band(
        mixed,
        experiments,
        benches={clean_bench.id: clean_bench, flagged_bench.id: flagged_bench},
    )
    assert clean_band is not None
    assert mixed_band == clean_band


def test_kj_band_dimension_mismatch_is_refused_for_heat_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery import score as score_module
    from simulator.battery.records import DecisionBand

    band = DecisionBand(
        Decimal("1"), "kJ_per_declared_mol_basis", "source-owned test band"
    )
    assert score_module.band_dimension_matches(Quantity.CP, band) is False
    assert score_module.decision_band_for(
        Quantity.CP, SourceRelation.INDEPENDENT, derived_band=band
    ) is None
    # populate_numeric looks up decision_band_for in the module that defines
    # it. After the score_metrics move that is no longer score.py.
    monkeypatch.setattr(
        sys.modules[score_module.populate_numeric.__module__],
        "decision_band_for",
        lambda *args, **kwargs: band,
    )
    numeric, reason, detail = score_module.populate_numeric(
        quantity=Quantity.CP,
        candidate=Decimal("50"),
        reference=Decimal("40"),
        source_relation=SourceRelation.INDEPENDENT,
    )
    assert numeric is None
    assert reason is RefusalReason.DECISION_RULE_MISSING
    assert detail["reason"] == "band_dimension_mismatch:cp"


def test_stolyarova_rows_do_not_move_any_kems_band_path(tmp_path: Path) -> None:
    from simulator.battery.enums import BenchIdentityBasis, CellMaterial
    from simulator.battery.records import Bench, BenchIdentity
    from simulator.battery.score import derive_kems_partial_pressure_band

    context = _migrated_stolyarova_cell_context(tmp_path)
    flagged = next(
        item
        for item in context.observations.values()
        if isinstance(item.identity, Identity)
        and quantity_token(item.identity) is Quantity.P_PARTIAL
        and item.evidence.class_.is_value
        and item.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
    )
    flagged_experiment = context.experiments[flagged.experiment_id]
    flagged_bench = context.benches[flagged_experiment.bench_id]
    clean_experiment = F.kems_experiment(
        "stolyarova-clean-kems", flagged_experiment.work_id or "work-1"
    )
    clean_bench = Bench(
        id="stolyarova-clean-pt",
        work_id=clean_experiment.work_id or "work-1",
        identity=BenchIdentity(BenchIdentityBasis.DESCRIBED_IN_THIS_WORK),
        cell_materials=(F.located(CellMaterial.PT),),
    )
    clean_experiment = replace(clean_experiment, bench_id=clean_bench.id)
    clean_identity = replace(
        flagged.identity,
        species=replace(flagged.identity.species, phase=State.of(Phase.G)),
        composition=_partial_identity().composition,
    )
    clean_rows = tuple(
        replace(
            flagged,
            observation_id=f"stolyarova-clean-{index}",
            experiment_id=clean_experiment.experiment_id,
            source_id="stolyarova-clean-test",
            identity=clean_identity,
            value=Value.point_of(value),
            notices=(),
        )
        for index, value in enumerate((Decimal("1e-4"), Decimal("2e-4")))
    )
    experiments = {
        flagged_experiment.experiment_id: flagged_experiment,
        clean_experiment.experiment_id: clean_experiment,
    }
    benches = {flagged_bench.id: flagged_bench, clean_bench.id: clean_bench}
    baseline = {row.observation_id: row for row in clean_rows}
    baseline_band = derive_kems_partial_pressure_band(
        baseline, experiments, benches={clean_bench.id: clean_bench}
    )
    assert baseline_band is not None
    assert "replicate scatter" in baseline_band.rule

    flagged_rows = tuple(
        replace(
            flagged,
            observation_id=f"stolyarova-flagged-{index}",
            identity=clean_identity,
            value=Value.point_of(value),
        )
        for index, value in enumerate((Decimal("1e-5"), Decimal("1e-2")))
    )
    mixed = {
        row.observation_id: row for row in (*clean_rows, *flagged_rows)
    }
    mixed_band = derive_kems_partial_pressure_band(
        mixed, experiments, benches=benches
    )
    assert mixed_band == baseline_band




def test_zhang_alpha_gamma_bound_uses_implied_alpha_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exp = F.kems_experiment()
    identity = replace(
        F.activity_identity(formula="NaO0.5"),
        quantity=Quantity.EVAPORATION_COEFFICIENT_ALPHA,
        species=Species("Na", Phase.L),
        subtype=State.of("langmuir_alpha"),
        per=State.of(PerBasis.DIMENSIONLESS),
        reference_state=State.not_applicable("alpha row does not carry activity standard state"),
        reservoir=State.of(Species("Na", Phase.G)),
        sweep_gas=State.of(
            SweepIdentity(
                species="N2",
                flow_sccm=State.of(Decimal("1")),
                partial_pressure_Pa=State.of(Decimal("1")),
            )
        ),
        exposure=State.of(
            Exposure(area_m2=State.of(Decimal("1")), duration_s=State.of(Decimal("1")))
        ),
    )
    reference = F.observation(
        "zhang-bound",
        exp.experiment_id,
        identity,
        Decimal("1e-6"),
        evidence=EvidenceClass.MEASURED_REDUCED,
        source_id="work-1",
    )
    reference = replace(
        reference,
        provenance={
            "scoring": {
                "kind": "implied_alpha_from_alpha_times_Gamma",
                "oxide_formula": "Na2O",
            }
        },
    )
    ctx = _context(F.work(), exp, reference)

    def predict(engine, observation, **_kwargs):
        return EnginePrediction(
            engine=engine,
            channel=engine.value,
            execution=Execution(state=ExecutionState.PRODUCED, call_evidence="test:gamma"),
            value=Decimal("1e-5"),
            unit="dimensionless",
            authority=Authority.CERTIFIED,
            coefficient_sources=("nasa-cea-thermo",),
            lineage_complete=True,
            identity=observation.identity,
            coefficient_basis=SINGLE_CATION_COEFFICIENT_BASIS,
        )

    compiled_rows = _assert_score_store_matches_compile_jsonl(
        ctx,
        reference,
        engines=SCORE_ENGINE_SET,
        predict=predict,
    )
    residual, candidate = compiled_rows[Engine.INTERNAL_ANALYTICAL]
    assert candidate is not None
    assert residual.numeric is not None
    assert residual.numeric.verdict == "consistent"
    assert residual.numeric.value == Decimal("-1")
    assert residual.status is ResidualStatus.MATCH

    def impossible_predict(engine, observation, **_kwargs):
        return replace(predict(engine, observation), value=Decimal("1e-7"))

    impossible_residual, _ = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=ctx,
        predict=impossible_predict,
    )
    assert impossible_residual.numeric is not None
    assert impossible_residual.numeric.verdict == "physically_impossible"
    assert impossible_residual.numeric.value == Decimal("1")
    assert impossible_residual.status is ResidualStatus.MISMATCH

    def outside_band_predict(engine, observation, **_kwargs):
        return replace(predict(engine, observation), value=Decimal("1e-4"))

    outside_band_residual, _ = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=ctx,
        predict=outside_band_predict,
    )
    assert outside_band_residual.numeric is not None
    assert outside_band_residual.numeric.verdict == "outside_literature_band"
    assert outside_band_residual.numeric.value == Decimal("-2")
    assert outside_band_residual.status is ResidualStatus.NO_BAND

    prediction_request_quantities = []
    lineage_checks = []

    def unsupported_rewritten_request(engine, observation, **_kwargs):
        prediction_request_quantities.append(quantity_token(observation.identity))
        return EnginePrediction(
            engine=engine,
            channel=engine.value,
            execution=Execution(state=ExecutionState.UNSUPPORTED),
            coefficient_sources=("rewritten-request-source",),
            lineage_complete=False,
            identity=observation.identity,
            refusal_reason=RefusalReason.UNSUPPORTED,
            refusal_detail={
                "reason": "quantity_not_predicted",
                "quantity": Quantity.ACTIVITY_COEFFICIENT.value,
            },
        )

    def candidate_lineage(sources, **_kwargs):
        lineage_checks.append(tuple(sources))
        return False, None

    monkeypatch.setattr(
        score_mod, "_score_predict_with_engine", unsupported_rewritten_request
    )
    monkeypatch.setattr(
        score_mod, "_candidate_lineage_for_sources", candidate_lineage
    )
    rewritten_residuals, _ = score_store(
        ctx,
        engines=(Engine.VAPOROCK,),
        include_diagnostics=False,
    )

    assert prediction_request_quantities == [Quantity.ACTIVITY_COEFFICIENT]
    assert ("rewritten-request-source",) in lineage_checks
    assert len(rewritten_residuals) == 1
    assert rewritten_residuals[0].source_relation is SourceRelation.UNKNOWN


@pytest.mark.parametrize("reported_basis", ["parent_oxide", None])
def test_zhang_alpha_gamma_bound_refuses_parent_oxide_coefficient(
    reported_basis: str | None,
) -> None:
    exp = F.kems_experiment()
    identity = replace(
        F.activity_identity(formula="NaO0.5"),
        quantity=Quantity.EVAPORATION_COEFFICIENT_ALPHA,
        species=Species("Na", Phase.L),
        subtype=State.of("langmuir_alpha"),
        per=State.of(PerBasis.DIMENSIONLESS),
        reference_state=State.not_applicable(
            "alpha row does not carry activity standard state"
        ),
        reservoir=State.of(Species("Na", Phase.G)),
        sweep_gas=State.of(
            SweepIdentity(
                species="N2",
                flow_sccm=State.of(Decimal("1")),
                partial_pressure_Pa=State.of(Decimal("1")),
            )
        ),
        exposure=State.of(
            Exposure(area_m2=State.of(Decimal("1")), duration_s=State.of(Decimal("1")))
        ),
    )
    reference = replace(
        F.observation(
            "zhang-parent-gamma",
            exp.experiment_id,
            identity,
            Decimal("1e-6"),
            evidence=EvidenceClass.MEASURED_REDUCED,
            source_id="work-1",
        ),
        provenance={
            "scoring": {
                "kind": "implied_alpha_from_alpha_times_Gamma",
                "oxide_formula": "Na2O",
            }
        },
    )
    ctx = _context(F.work(), exp, reference)

    def parent_predict(engine, observation, **_kwargs):
        return EnginePrediction(
            engine=engine,
            channel=engine.value,
            execution=Execution(
                state=ExecutionState.PRODUCED,
                call_evidence="test:parent-gamma",
            ),
            value=Decimal("1e-5"),
            unit="dimensionless",
            authority=Authority.CERTIFIED,
            coefficient_sources=("nasa-cea-thermo",),
            lineage_complete=True,
            identity=observation.identity,
            coefficient_basis=reported_basis,
        )

    residual, candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=ctx,
        predict=parent_predict,
    )
    assert candidate is None
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.COEFFICIENT_BASIS_MISMATCH


def test_derived_oxygen_condition_notice_reaches_residual() -> None:
    notice = Notice(
        kind=NoticeKind.PRESSURE_PROVENANCE_UNKNOWN,
        affected_quantities=(Quantity.P_PARTIAL,),
        reason="fO2_Pa is a DERIVED condition under congruent vaporization, not a measurement",
        origin="plante-row",
    )
    experiment = F.kems_experiment()
    reference = F.observation(
        "plante-derived-oxygen",
        experiment.experiment_id,
        _partial_identity(),
        Decimal("1"),
        source_id="plante-1979",
        notices=(notice,),
    )
    prediction = _partial_prediction(Engine.INTERNAL_ANALYTICAL, reference)
    residual, _ = _compile(reference, experiment, prediction)
    assert any(
        item.kind is NoticeKind.PRESSURE_PROVENANCE_UNKNOWN
        and "DERIVED condition" in item.reason
        for item in residual.notices
    )


def test_reference_phase_convention_notice_is_reported_without_blocking_score() -> None:
    from simulator.battery.score import residual_to_plain

    notice = Notice(
        kind=NoticeKind.REFERENCE_PHASE_BY_CONVENTION,
        affected_quantities=(Quantity.DELTA_FG,),
        reason=(
            "JANAF web table prints no phase; ideal-gas reference state per the "
            "monograph convention, page not held"
        ),
        origin="O-029 (O) reference-element table",
        authority=Authority.CONVENTION,
        certification="fetch the JANAF 4th ed. printed page for the table",
    )
    experiment = F.tabulation_experiment()
    reference = F.observation(
        "janaf-reference-phase-convention",
        experiment.experiment_id,
        F.o2_identity(),
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="nist-janaf-4th",
        notices=(notice,),
    )
    prediction = _predict(Decimal("0"), reference.identity)
    residual, _ = _compile(reference, experiment, prediction)
    baseline = replace(
        reference,
        observation_id="janaf-reference-phase-baseline",
        notices=(),
    )
    baseline_residual, _ = _compile(
        baseline, experiment, _predict(Decimal("0"), baseline.identity)
    )
    assert residual.status is baseline_residual.status
    assert residual.score_eligible is baseline_residual.score_eligible
    assert residual.numeric is not None
    assert notice in residual.notices
    report_row = residual_to_plain(residual)
    assert any(
        row["kind"] == "reference_phase_by_convention"
        and row["authority"] == "convention"
        and row["certification"] == "fetch the JANAF 4th ed. printed page for the table"
        for row in report_row["notices"]
    )


def test_default_admission_notice_is_visible_without_changing_score() -> None:
    notice = Notice(
        kind=NoticeKind.ADMISSION_DEFAULTED,
        affected_quantities=(Quantity.DELTA_FG,),
        reason=(
            "admission_defaulted: no observation admission_status mapped from source; "
            "owner ruling d-056; not a reviewer decision"
        ),
        origin="janaf-defaulted-admission",
    )
    experiment = F.tabulation_experiment()
    reference = F.observation(
        "janaf-defaulted-admission",
        experiment.experiment_id,
        F.o2_identity(),
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="nist-janaf-4th",
        notices=(notice,),
    )
    residual, _ = _compile(
        reference, experiment, _predict(Decimal("0"), reference.identity)
    )
    baseline = replace(
        reference,
        observation_id="janaf-defaulted-admission-baseline",
        notices=(),
    )
    baseline_residual, _ = _compile(
        baseline, experiment, _predict(Decimal("0"), baseline.identity)
    )

    assert residual.status is baseline_residual.status
    assert residual.score_eligible is baseline_residual.score_eligible
    assert notice in residual.notices
    assert any(
        row["kind"] == "admission_defaulted"
        for row in residual_to_plain(residual)["notices"]
    )


def test_solved_effusion_lifts_only_derived_oxygen_provenance_blocker() -> None:
    experiment = replace(
        F.kems_experiment(),
        conditions={"temperature_K": F.located(Decimal("1156"))},
    )
    ident = replace(
        _partial_identity(),
        fO2_Pa=State.of(Decimal("1e-6")),
        total_pressure_Pa=State.of(Decimal("1e-6")),
    )
    derived = Notice(
        kind=NoticeKind.PRESSURE_PROVENANCE_UNKNOWN,
        affected_quantities=(Quantity.P_PARTIAL,),
        reason=(
            "fO2_Pa is a DERIVED condition, not a measurement: "
            "P_O2 derived from measured pK"
        ),
        origin="plante-row",
    )
    reference = F.observation(
        "plante-derived-pressure",
        experiment.experiment_id,
        ident,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
        notices=(derived,),
    )
    solved = Notice(
        kind=NoticeKind.SOURCE_DISAGREEMENT,
        affected_quantities=(Quantity.P_PARTIAL,),
        reason='fo2_oxygen_balance_effusion_solved: {"pO2_bar":0.12}',
        origin="engine:openimcc",
    )
    from simulator.battery.oxygen_balance import (
        IMCC_ENGINES,
        has_own_engine_solved_oxygen_balance,
    )

    assert IMCC_ENGINES == frozenset({Engine.OPENIMCC})
    assert has_own_engine_solved_oxygen_balance(Engine.OPENIMCC, (solved,))
    assert not has_own_engine_solved_oxygen_balance(Engine.ALPHAMELTS, (solved,))
    for engine in (Engine.ALPHAMELTS, Engine.VAPOROCK):
        engine_solved = replace(solved, origin=f"engine:{engine.value}")
        assert has_own_engine_solved_oxygen_balance(engine, (engine_solved,))
    foreign_origin = replace(solved, origin="engine:imcc_sf04")
    assert not has_own_engine_solved_oxygen_balance(
        Engine.OPENIMCC, (foreign_origin,)
    )
    unsolved_prediction = replace(
        _partial_prediction(Engine.OPENIMCC, reference),
        notices=(),
    )
    unsolved, unsolved_candidate = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=_context(F.work(), experiment, reference),
        prediction=unsolved_prediction,
        comparison_ids={reference.observation_id},
    )
    assert unsolved_candidate is not None
    assert unsolved.score_eligible is False
    assert "no_blocking_qualification" in unsolved.exclusions

    foreign_origin_prediction = replace(
        _partial_prediction(Engine.OPENIMCC, reference),
        notices=(foreign_origin,),
    )
    foreign_origin_residual, foreign_origin_candidate = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=_context(F.work(), experiment, reference),
        prediction=foreign_origin_prediction,
        comparison_ids={reference.observation_id},
    )
    assert foreign_origin_candidate is not None
    assert foreign_origin_residual.score_eligible is False
    assert "no_blocking_qualification" in foreign_origin_residual.exclusions

    prediction = replace(
        _partial_prediction(Engine.OPENIMCC, reference),
        notices=(solved,),
    )
    residual, candidate = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=_context(F.work(), experiment, reference),
        prediction=prediction,
        comparison_ids={reference.observation_id},
    )

    assert candidate is not None
    assert residual.score_eligible is True
    assert residual.exclusions == ()
    assert derived in residual.notices
    assert validate_corpus(
        [F.work()], [experiment], [reference, candidate], [residual]
    ).ok

    unrelated = replace(derived, reason="total pressure provenance unknown")
    reference_with_other_blocker = replace(
        reference,
        observation_id="plante-derived-pressure-with-other-blocker",
        notices=(derived, unrelated),
    )
    blocked, _ = compile_residual(
        reference_with_other_blocker,
        Engine.OPENIMCC,
        context=_context(F.work(), experiment, reference_with_other_blocker),
        prediction=prediction,
        comparison_ids={reference_with_other_blocker.observation_id},
    )
    assert blocked.score_eligible is False
    assert "no_blocking_qualification" in blocked.exclusions


def _two_phase_notice():
    return Notice(
        kind=NoticeKind.OUT_OF_CERTIFIED_BAND,
        affected_quantities=(Quantity.P_PARTIAL,),
        reason=(
            "Printed pressure retained; no equilibrium comparator claimed for bulk "
            "composition in the two-phase region."
        ),
        origin="plante1979",
        band="two_phase_bulk_composition_not_liquid_composition",
    )


@pytest.mark.parametrize("engine", sorted(SINGLE_LIQUID_ENGINES))
def test_two_phase_bulk_rows_are_refused_before_single_liquid_prediction(engine):
    exp = F.kems_experiment()
    ident = _partial_identity(
        phase_reason=(
            "phase string 'K2O-SiO2_bulk_composition_in_two_phase_region' "
            "is not in the closed automatic map"
        )
    )
    ref = F.observation(
        "plante-two-phase",
        exp.experiment_id,
        ident,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        admission=AdmissionStatus.PENDING,
        source_id="work-1",
        notices=(_two_phase_notice(),),
    )
    calls = []
    ctx = _context(F.work(), exp, ref)

    def predict(*args, **kwargs):
        calls.append((args, kwargs))
        return _partial_prediction(*args, **kwargs)

    residual, candidate = compile_residual(
        ref,
        engine,
        context=ctx,
        comparison_ids={ref.observation_id},
        predict=predict,
    )

    assert candidate is None
    assert calls == []
    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.BULK_NOT_LIQUID_COMPOSITION
    assert residual.refusal.detail["reason"] == "bulk_not_liquid_composition"
    assert residual.execution.state is ExecutionState.NOT_PROBED
    assert ref.admission.status is AdmissionStatus.PENDING
    assert residual.notices == ref.notices


def test_two_phase_bulk_marker_refusal_preserves_homogeneous_row_count():
    exp = F.kems_experiment()
    work = F.work()
    observations = {}
    for index in range(162):
        ref = F.observation(
            f"plante-homogeneous-{index}",
            exp.experiment_id,
            _partial_identity(),
            Decimal("1"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="work-1",
        )
        observations[ref.observation_id] = ref
    for index in range(59):
        ref = F.observation(
            f"plante-bulk-{index}",
            exp.experiment_id,
            _partial_identity(),
            Decimal("1"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            admission=AdmissionStatus.PENDING,
            source_id="work-1",
            notices=(_two_phase_notice(),),
        )
        observations[ref.observation_id] = ref
    ctx = ScoreContext(
        works={work.work_id: work},
        experiments={exp.experiment_id: exp},
        observations=observations,
        extract_review={"work-1": None},
        hostname="test",
    )

    for engine in sorted(SINGLE_LIQUID_ENGINES):
        residuals, _ = score_store(
            ctx,
            engines=(engine,),
            rail=Rail.VAPOUR,
            predict=_partial_prediction,
        )
        reasons = Counter(
            residual.refusal.reason.value
            for residual in residuals
            if residual.refusal is not None
        )
        assert len(residuals) == 221
        assert reasons["bulk_not_liquid_composition"] == 59
        assert sum(
            residual.refusal is None
            or residual.refusal.reason is not RefusalReason.BULK_NOT_LIQUID_COMPOSITION
            for residual in residuals
        ) == 162


def test_bulk_refusal_survives_validity_gate_validation():
    exp = F.kems_experiment(
        orifice_area=None,
        clausing=None,
        kn=None,
        calibrated=False,
    )
    work = F.work()
    ref = F.observation(
        "plante-two-phase-validation",
        exp.experiment_id,
        _partial_identity(),
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        admission=AdmissionStatus.PENDING,
        source_id="work-1",
        notices=(_two_phase_notice(),),
    )
    residual, _ = compile_residual(
        ref,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(work, exp, ref),
        comparison_ids={ref.observation_id},
        predict=_partial_prediction,
    )

    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.BULK_NOT_LIQUID_COMPOSITION
    assert validate_residual(
        residual,
        {ref.observation_id: ref},
        {exp.experiment_id: exp},
        {work.work_id: work},
    ) == []


def test_green_thermo_residual_is_score_eligible() -> None:
    exp = F.tabulation_experiment()
    ident = F.o2_identity()
    ref = F.observation(
        "o2-ref",
        exp.experiment_id,
        ident,
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    residual, candidate = _compile(ref, exp, _predict(Decimal("0"), ident))
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.score_eligible is True
    assert residual.numeric is not None
    assert residual.numeric.value == Decimal("0")
    assert candidate is not None
    report = validate_corpus(
        [F.work()],
        [exp],
        [ref, candidate],
        [residual],
    )
    assert report.ok, [i.detail for i in report.issues]


def test_refused_never_numeric() -> None:
    exp = F.tabulation_experiment()
    ident = F.o2_identity()
    ref = F.observation(
        "o2-unknown-value",
        exp.experiment_id,
        ident,
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    from simulator.battery.enums import ValueKind
    from simulator.battery.records import Value

    ref = replace(ref, value=Value(kind=ValueKind.UNAVAILABLE, unavailable_reason="not printed"))
    residual, _ = _compile(ref, exp, _predict(Decimal("0"), ident))
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.score_eligible is False
    assert residual.refusal is not None


def test_zero_never_priced_as_value() -> None:
    """Absence/unavailable is a refusal, not a numeric zero."""

    exp = F.tabulation_experiment()
    ident = F.o2_identity()
    ref = F.observation(
        "o2-absent",
        exp.experiment_id,
        ident,
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    from simulator.battery.enums import ValueKind
    from simulator.battery.records import Value

    ref = replace(ref, value=Value(kind=ValueKind.UNAVAILABLE, unavailable_reason="unknown quantity"))
    residual, _ = _compile(ref, exp, _predict(Decimal("0"), ident))
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.detail.get("reason") in {
        "unknown quantity",
        "value_unavailable",
        "value_unknown",
    }


def test_one_sided_bound_is_not_scored_as_point() -> None:
    exp = F.tabulation_experiment()
    ident = F.o2_identity()
    ref = F.observation(
        "o2-bounded-value",
        exp.experiment_id,
        ident,
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    ref = replace(
        ref,
        value=Value(
            kind=ValueKind.BOUND,
            bound_operator=">",
            bound_value=Decimal("0.77"),
        ),
    )

    residual, _ = _compile(ref, exp, _predict(Decimal("0.8"), ident))

    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.score_eligible is False
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.METRIC_DOMAIN
    assert residual.refusal.detail == {
        "reason": "value_unknown",
        "value_kind": "bound",
    }


def test_species_formula_unparsed_never_string_matched() -> None:
    exp = F.tabulation_experiment()
    ident = F.o2_identity()
    ident = replace(ident, species=replace(ident.species, formula="unknown"))
    ref = F.observation(
        "bad-formula",
        exp.experiment_id,
        ident,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    residual, _ = _compile(ref, exp, _predict(Decimal("1"), ident))
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal.detail.get("reason") == "species_formula_unparsed"
    assert parse_species_formula("unknown") is None
    assert parse_species_formula("kems-007") is None
    assert parse_species_formula("O2") == (("O", 2.0),)


def test_species_formula_parser_preserves_200_existing_parses() -> None:
    """Pin established formula results before extending the parser grammar."""

    fixture = (
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "species_formula_parse_golden_200.json"
    )
    rows = json.loads(fixture.read_text(encoding="utf-8"))
    assert len(rows) == 200
    for row in rows:
        expected = tuple(
            (str(symbol), float(count)) for symbol, count in row["elements"]
        )
        assert parse_species_formula(row["formula"]) == expected


def _robie_fe875s_observations():
    context = load_score_context(
        Path(__file__).resolve().parents[2],
        sources=("robie-hemingway-1995-usgs-b2131",),
    )
    return tuple(
        observation
        for observation in context.observations.values()
        if observation.identity.species is not None
        and observation.identity.species.formula == "Fe.875S"
    )


def _assert_robie_fe875s_formulas_parse(observations) -> None:
    # Twenty source series records expand to 80 scoreable point references.
    assert len(observations) == 20
    for observation in observations:
        species = observation.identity.species
        assert species is not None
        assert score_mod.parse_species_formula(
            species.formula, species=species
        ) == (("Fe", 0.875), ("S", 1.0))


def test_species_formula_parser_accepts_leading_decimal_counts_in_source_rows() -> None:
    _assert_robie_fe875s_formulas_parse(_robie_fe875s_observations())


def test_species_formula_leading_decimal_mutation_probe_detects_regression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observations = _robie_fe875s_observations()
    original = score_mod.parse_species_formula

    def reject_fe875s(formula: str, *, species=None):
        if formula == "Fe.875S":
            return None
        return original(formula, species=species)

    monkeypatch.setattr(score_mod, "parse_species_formula", reject_fe875s)
    with pytest.raises(AssertionError):
        _assert_robie_fe875s_formulas_parse(observations)


def _assert_fractional_single_element_formulas_remain_unknown() -> None:
    for formula in ("W.465", "Fe.9470"):
        assert score_mod.parse_species_formula(formula) is None


def test_species_formula_parser_refuses_fractional_single_element_rows() -> None:
    _assert_fractional_single_element_formulas_remain_unknown()
    assert score_mod.parse_species_formula("Fe.947O") == (
        ("Fe", 0.947),
        ("O", 1.0),
    )


def test_fractional_single_element_mutation_probe_detects_false_composition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = score_mod.formula_composition

    def parse_fractional_single_element(formula: str):
        if formula == "W.465":
            return (("W", 0.465),)
        if formula == "Fe.9470":
            return (("Fe", 0.947),)
        return original(formula)

    monkeypatch.setattr(score_mod, "formula_composition", parse_fractional_single_element)
    with pytest.raises(AssertionError):
        _assert_fractional_single_element_formulas_remain_unknown()


def test_species_formula_parser_accepts_published_typography() -> None:
    assert parse_species_formula("$Ta_{2}C$") == (("C", 1.0), ("Ta", 2.0))
    assert parse_species_formula("V₂S₃") == (("S", 3.0), ("V", 2.0))
    assert parse_species_formula(
        r"$\text{HCl}(g)$", species=Species("HCl", Phase.G)
    ) == (("Cl", 1.0), ("H", 1.0))


def _assert_ascii_dot_formula_pins() -> None:
    assert score_mod.parse_species_formula("Al₂O₃.3H₂O") == (
        ("Al", 2.0),
        ("H", 6.0),
        ("O", 6.0),
    )
    assert score_mod.parse_species_formula("$Al_2O_3.3H_2O$") == (
        ("Al", 2.0),
        ("H", 6.0),
        ("O", 6.0),
    )
    assert score_mod.parse_species_formula("CoSO₄.7H₂O") == (
        ("Co", 1.0),
        ("H", 14.0),
        ("O", 11.0),
        ("S", 1.0),
    )
    assert score_mod.parse_species_formula("3Al2O3.2SiO2") == (
        ("Al", 6.0),
        ("O", 13.0),
        ("Si", 2.0),
    )


def test_species_formula_parser_accepts_ascii_dot_adducts() -> None:
    _assert_ascii_dot_formula_pins()
    assert parse_species_formula("Fe0.947O") == score_mod.formula_composition(
        "Fe0.947O"
    )
    assert parse_species_formula(
        "Fe0.947O(c)", species=Species("Fe0.947O", Phase.CR)
    ) == score_mod.formula_composition("Fe0.947O")


def test_species_formula_ascii_dot_mutation_probe_detects_regression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = score_mod.parse_species_formula

    def refuse_ascii_dot_adducts(formula: str, *, species=None):
        if "." in formula:
            return None
        return original(formula, species=species)

    monkeypatch.setattr(score_mod, "parse_species_formula", refuse_ascii_dot_adducts)
    with pytest.raises(AssertionError):
        _assert_ascii_dot_formula_pins()


def test_species_formula_parser_accepts_nested_groups() -> None:
    assert parse_species_formula("[Al(OH)4]") == (
        ("Al", 1.0),
        ("H", 4.0),
        ("O", 4.0),
    )
    assert parse_species_formula("(NH4)2SO4") == (
        ("H", 8.0),
        ("N", 2.0),
        ("O", 4.0),
        ("S", 1.0),
    )
    assert parse_species_formula("Fe(OH)") == (
        ("Fe", 1.0),
        ("H", 1.0),
        ("O", 1.0),
    )


def test_species_formula_parser_accepts_hydrate_segments() -> None:
    assert parse_species_formula("CoSO4·6H2O") == (
        ("Co", 1.0),
        ("H", 12.0),
        ("O", 10.0),
        ("S", 1.0),
    )
    assert parse_species_formula("CaSO4·1/2H2O") == (
        ("Ca", 1.0),
        ("H", 1.0),
        ("O", 4.5),
        ("S", 1.0),
    )
    assert parse_species_formula("H2SO4·6.5H2O") == (
        ("H", 15.0),
        ("O", 10.5),
        ("S", 1.0),
    )


def test_species_formula_parser_requires_phase_axis_for_suffix() -> None:
    assert parse_species_formula("$As(g)$") is None
    assert parse_species_formula("$As(g)$", species=Species("As", Phase.G)) == (
        ("As", 1.0),
    )
    assert parse_species_formula("$As(g)$", species=Species("As", Phase.CR)) is None


@pytest.mark.parametrize(
    ("label", "phase"),
    [
        ("s", Phase.CR),
        ("solid", Phase.CR),
        ("gas", Phase.G),
        ("liq", Phase.L),
        ("liquid", Phase.L),
        ("vapor", Phase.G),
    ],
)
def test_species_formula_parser_gates_common_phase_suffixes(
    label: str, phase: Phase
) -> None:
    formula = f"Fe2O3({label})"
    wrong_phase = Phase.L if phase is not Phase.L else Phase.G

    assert parse_species_formula(formula) is None
    assert parse_species_formula(
        formula, species=Species("Fe2O3", wrong_phase)
    ) is None
    assert parse_species_formula(formula, species=Species("Fe2O3", phase)) == (
        score_mod.formula_composition("Fe2O3")
    )


def test_match_reported_species_does_not_bind_solid_to_liquid_identity() -> None:
    assert score_mod.match_reported_species(
        "FeO",
        {"FeO(s)": 0.15, "FeO(l)": 0.85},
        species=Species("FeO", Phase.L),
    ) == ("FeO(l)", 0.85)


@pytest.mark.parametrize(
    ("label", "phase"),
    [
        ("s", Phase.CR),
        ("S", Phase.CR),
        ("solid", Phase.CR),
        ("cr", Phase.CR),
        ("l", Phase.L),
        ("liq", Phase.L),
        ("liquid", Phase.L),
        ("g", Phase.G),
        ("gas", Phase.G),
        ("vapor", Phase.G),
        ("aq", Phase.AQ),
    ],
)
def test_species_formula_parser_gates_terminal_bracket_phase_labels(
    label: str, phase: Phase
) -> None:
    formula = f"Fe2O3[{label}]"
    wrong_phase = Phase.CR if phase is not Phase.CR else Phase.L

    assert parse_species_formula(formula) is None
    assert parse_species_formula(
        formula, species=Species("Fe2O3", wrong_phase)
    ) is None
    assert parse_species_formula(formula, species=Species("Fe2O3", phase)) == (
        score_mod.formula_composition("Fe2O3")
    )


def test_match_reported_species_does_not_bind_bracket_solid_to_liquid_identity() -> None:
    liquid = Species("FeO", Phase.L)
    assert score_mod.match_reported_species(
        "FeO",
        {"FeO[s]": 0.15, "FeO(l)": 0.85},
        species=liquid,
    ) == ("FeO(l)", 0.85)
    assert score_mod.match_reported_species(
        "FeO",
        {"FeO[s]": 0.15},
        species=liquid,
    ) is None


def test_species_formula_parser_keeps_non_phase_brackets() -> None:
    assert parse_species_formula("[Al(OH)4]") == (
        ("Al", 1.0),
        ("H", 4.0),
        ("O", 4.0),
    )
    assert parse_species_formula("Fe2O3[c]") is None
    assert parse_species_formula(
        "Fe2O3[c]", species=Species("Fe2O3", Phase.CR)
    ) is None


def test_species_formula_parser_requires_polymorph_axis_for_suffix() -> None:
    assert parse_species_formula("Fe(α)") is None
    assert parse_species_formula(
        "Fe(α)", species=Species("Fe", Phase.CR, State.of(Polymorph.ALPHA))
    ) == (("Fe", 1.0),)
    assert parse_species_formula(
        "Fe(alpha)", species=Species("Fe", Phase.CR, State.of(Polymorph.ALPHA))
    ) == (("Fe", 1.0),)
    assert parse_species_formula(
        "Fe(α)", species=Species("Fe", Phase.CR, State.of(Polymorph.BETA))
    ) is None
    assert parse_species_formula(
        "SiO2(quartz)",
        species=Species("SiO2", Phase.CR, State.of(Polymorph.QUARTZ)),
    ) == (("O", 2.0), ("Si", 1.0))


def test_species_formula_parser_requires_charge_axis_for_charge_notation() -> None:
    assert parse_species_formula("$Ba^{++}(aq)$") is None
    assert parse_species_formula(
        "$Ba^{++}(aq)$", species=Species("Ba", Phase.AQ, charge=2)
    ) == (("Ba", 1.0),)
    assert parse_species_formula(
        "$Ba^{++}(aq)$", species=Species("Ba", Phase.AQ, charge=0)
    ) is None


def test_species_formula_parser_keeps_deuterium_distinct() -> None:
    assert parse_species_formula("AsD_3") == (("As", 1.0), ("D", 3.0))
    assert parse_species_formula(
        "$AsD_3(g)$", species=Species("AsD3", Phase.G)
    ) == (("As", 1.0), ("D", 3.0))


def test_species_formula_parser_refuses_names_and_variable_compositions() -> None:
    assert parse_species_formula("quartz") is None
    assert parse_species_formula("gibbsite") is None
    assert parse_species_formula("Fe1-xO") is None
    assert parse_species_formula("NH.C1") is None


def test_compile_mutates_each_conjunct_off() -> None:
    exp = F.tabulation_experiment()
    ident = F.o2_identity()
    ref = F.observation(
        "o2-ref",
        exp.experiment_id,
        ident,
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    residual, _ = _compile(ref, exp, _predict(Decimal("0"), ident))
    assert residual.score_eligible is True

    pending = replace(ref, admission=replace(ref.admission, status=AdmissionStatus.PENDING))
    residual, _ = _compile(pending, exp, _predict(Decimal("0"), ident))
    assert residual.score_eligible is False
    assert "admission_admitted" in residual.exclusions

    compiled = F.observation(
        "o2-comp",
        exp.experiment_id,
        ident,
        Decimal("0"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
    )
    residual, _ = _compile(compiled, exp, _predict(Decimal("0"), ident))
    assert residual.score_eligible is False

    residual, _ = _compile(
        ref,
        exp,
        _predict(
            Decimal("0"),
            ident,
            coefficient_sources=("unregistered-coefficient-source",),
            lineage_complete=False,
        ),
    )
    assert residual.score_eligible is False

    residual, _ = _compile(
        ref, exp, _predict(Decimal("0"), ident, authority=Authority.REFUSED)
    )
    assert residual.score_eligible is False

    other_T = replace(ident, temperature_K=replace(ident.temperature_K, value=Decimal("400")))
    residual, _ = _compile(ref, exp, _predict(Decimal("0"), other_T))
    assert residual.score_eligible is False
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None

    residual, _ = _compile(ref, exp, _predict(Decimal("0"), ident), review="rejected")
    assert residual.score_eligible is False
    assert "extract_review_permits_use" in residual.exclusions

    # A published sub-threshold Kn is the same out-of-domain regime as an
    # over-limit in-cell sum: the gate fails and the scorer flags it.
    kems = F.kems_experiment(
        orifice_area=None,
        clausing=None,
        kn=Decimal("0.001"),
        calibrated=False,
    )
    ident_p = F.psat_identity("Na")
    ref_p = F.observation(
        "na-psat",
        kems.experiment_id,
        ident_p,
        Decimal("0.1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    residual, _ = _compile(
        ref_p,
        kems,
        _predict(Decimal("0.1"), ident_p),
    )
    assert residual.score_eligible is False
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.refusal is None
    assert "validity_gates_pass" not in residual.exclusions
    kn_notice = next(
        notice
        for notice in residual.notices
        if notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        and notice.reason.startswith("apparatus_unverified:orifice_knudsen;")
    )
    assert "regime unverified" in kn_notice.reason
    assert "knudsen_number_orifice=0.001" in kn_notice.reason
    assert "authority=extrapolated" in kn_notice.reason
    assert _CEILING_DOES_NOT_FIX_SIGN in kn_notice.reason
    for forbidden in _FORBIDDEN_BIAS_SENTENCES:
        assert forbidden not in kn_notice.reason

    # Invalid geometry is still a refusal. That is the conjunct this fixture
    # turns off: the scorer cannot call the row.
    invalid = F.kems_experiment(
        "kems-invalid-geometry",
        orifice_area=Decimal("-1"),
        kn=Decimal("20"),
        calibrated=True,
    )
    ident_bad = F.psat_identity("K")
    ref_bad = F.observation(
        "k-invalid-geometry",
        invalid.experiment_id,
        ident_bad,
        Decimal("0.1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    residual, _ = _compile(
        ref_bad,
        invalid,
        _predict(Decimal("0.1"), ident_bad),
    )
    assert residual.score_eligible is False
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert "validity_gates_pass" in residual.exclusions
    assert not any(
        notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        for notice in residual.notices
    )

    parent = F.observation(
        "raw-parent",
        exp.experiment_id,
        ident,
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    child = F.observation(
        "derived-child",
        exp.experiment_id,
        ident,
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_REDUCED,
        derived_from=("raw-parent",),
        source_id="work-1",
    )
    residual, _ = _compile(
        child,
        exp,
        _predict(Decimal("0"), ident),
        extra_obs=(parent,),
    )
    assert residual.score_eligible is False
    assert "selected_independent_lineage_level" in residual.exclusions

    ident_p = F.psat_identity("Na")
    ref_p = F.observation(
        "na-floor",
        exp.experiment_id,
        ident_p,
        Decimal("0.1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    floor = Notice(
        kind=NoticeKind.FLOOR_INVERSION,
        affected_quantities=(Quantity.P_SAT,),
        reason="floor",
        origin="catalog:Na",
        original=Decimal("1e-30"),
    )
    residual, _ = _compile(
        ref_p,
        exp,
        _predict(Decimal("0.1"), ident_p, notices=(floor,)),
    )
    assert residual.score_eligible is False
    assert residual.numeric is None or "no_blocking_qualification" in residual.exclusions or residual.status is ResidualStatus.REFUSED


def test_qualification_notice_carried() -> None:
    exp = F.tabulation_experiment()
    ident = F.activity_identity()
    ref = F.observation(
        "act-ref",
        exp.experiment_id,
        ident,
        Decimal("0.5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    notice = Notice(
        kind=NoticeKind.OUT_OF_CERTIFIED_BAND,
        affected_quantities=(Quantity.ACTIVITY,),
        reason="MELTS qualification outside commissioning band",
        origin="engine:alphamelts",
        band="SiO2 40-80 wt%",
    )
    residual, candidate = _compile(
        ref,
        exp,
        _predict(
            Decimal("0.5"),
            ident,
            notices=(notice,),
            authority=Authority.EXTRAPOLATED,
        ),
    )
    kinds = {n.kind for n in residual.notices}
    assert NoticeKind.OUT_OF_CERTIFIED_BAND in kinds
    assert candidate is not None
    assert candidate.authority is Authority.EXTRAPOLATED


def test_thermoengine_numeric_activity_outside_band_is_gamma_extrapolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.diagnostic_helpers.binary_pot_battery import (
        EngineHandle,
        EquilibrateCell,
    )

    experiment = F.tabulation_experiment(T_K=Decimal("1703"))
    composition = Composition(
        basis="printed_mole_fraction",
        components=(("SiO2", Decimal("0.5")), ("Al2O3", Decimal("0.5"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    reference = F.observation(
        "thermoengine-outside-gamma-band",
        experiment.experiment_id,
        F.activity_identity(
            formula="SiO2",
            T_K=Decimal("1703"),
            component_basis="SiO2",
            composition=composition,
        ),
        Decimal("0.5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    handle = EngineHandle(
        name=Engine.THERMOENGINE.value,
        backend=object(),
        available=True,
        unavailable_reason=None,
        takes_fo2=False,
        supports_intrinsic_fo2=True,
    )
    monkeypatch.setattr(battery, "open_battery_engine", lambda _name: handle)

    def successful_cell(engine_handle, pot, **kwargs):
        return EquilibrateCell(
            pot_id=pot.pot_id,
            engine=engine_handle.name,
            temperature_K=kwargs["temperature_K"],
            po2=kwargs["po2"],
            status="ok",
            refusal_reason=None,
            engine_status="ok",
            engine_reason=None,
            melt_activities={"SiO2_Liq": 0.9},
            gas_partial_pressures_Pa={},
            liquid_fraction=1.0,
            wall_s=0.0,
            cpu_s=0.0,
            hostname="test",
        )

    monkeypatch.setattr(battery, "equilibrate_cell", successful_cell)
    prediction = predict_with_engine(
        Engine.THERMOENGINE,
        reference,
        experiment=experiment,
        handles={Engine.THERMOENGINE.value: handle},
        isolated=False,
    )

    assert prediction.value == Decimal("0.9"), prediction.refusal_detail
    assert prediction.authority is Authority.EXTRAPOLATED
    assert any(
        notice.kind is NoticeKind.OUT_OF_GAMMA_DOMAIN
        and notice.authority is Authority.EXTRAPOLATED
        for notice in prediction.notices
    )
    assert not any(
        notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        and notice.origin == "engine:thermoengine"
        for notice in prediction.notices
    )


def test_metric_domain_refuses_zero_and_negative_dex() -> None:
    # Premise: dex = log10(C/R) requires C>0 and R>0. Zero is not a priceable dex.
    assert compute_metric(MetricOperation.DEX, Decimal("0"), Decimal("1")) is None
    assert compute_metric(MetricOperation.RELATIVE, Decimal("1"), Decimal("0")) is None
    value = compute_metric(MetricOperation.DEX, Decimal("10"), Decimal("1"))
    assert value == Decimal("1")
    abs_v = compute_metric(MetricOperation.ABSOLUTE, Decimal("2"), Decimal("5"))
    assert abs_v == Decimal("-3")


def test_determinism_two_dumps_byte_identical() -> None:
    exp = F.tabulation_experiment()
    ident = F.o2_identity()
    ref = F.observation(
        "o2-ref",
        exp.experiment_id,
        ident,
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    residual, candidate = _compile(
        F.observation(
            "o2-ref",
            exp.experiment_id,
            ident,
            Decimal("0"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="work-1",
        ),
        exp,
        _predict(Decimal("0"), ident),
    )
    a = dumps_residual_line(residual, candidate)
    b = dumps_residual_line(residual, candidate)
    assert a == b


def test_pins_never_widen() -> None:
    baseline = [
        PinBandRecord(
            key="a",
            expected_outcome="match",
            evidence="test",
            centre=Decimal("0"),
            metric_operation="absolute",
            metric_unit="kJ_per_declared_mol_basis",
            pin_band_value=Decimal("0.05"),
            pin_band_unit="kJ_per_declared_mol_basis",
        )
    ]
    wider = [
        replace(baseline[0], pin_band_value=Decimal("0.10")),
    ]
    with pytest.raises(PinWidenError, match="widened"):
        assert_never_widen(wider, baseline)
    narrower = [replace(baseline[0], pin_band_value=Decimal("0.02"))]
    assert_never_widen(narrower, baseline)


def test_changed_identity_preserves_tombstone() -> None:
    old = PinBandRecord(
        key="old-key",
        expected_outcome="mismatch",
        evidence="test",
        centre=Decimal("0.4"),
        metric_operation="absolute",
        metric_unit="kJ_per_declared_mol_basis",
        pin_band_value=Decimal("0.05"),
        pin_band_unit="kJ_per_declared_mol_basis",
    )
    tomb = tombstone_for_changed_identity(old, new_key="new-key")
    assert tomb.tombstone is True
    assert tomb.key == "old-key"
    assert tomb.centre == Decimal("0.4")
    assert "old-key" in tomb.aliases


def _unknown_method_experiment():
    return replace(
        F.tabulation_experiment(),
        method=State.unknown("source does not state method"),
    )


def test_thermo_unknown_method_is_not_underdetermined_apparatus() -> None:
    """JANAF melting-point / ΔfG class: schema does not require orifice geometry."""

    exp = _unknown_method_experiment()
    for quantity in (
        Quantity.DELTA_FG,
        Quantity.TRANSITION_TEMPERATURE,
        Quantity.CP,
        Quantity.S,
        Quantity.H_MINUS_H298,
    ):
        gate = underdetermined_apparatus(exp, quantity)
        assert gate.passed is True, (quantity, gate.reason, gate.primary_check)
        assert gate.reason is None

    ident = F.o2_identity()
    ref = F.observation(
        "janaf-4th::Cr_melting_point",
        exp.experiment_id,
        ident,
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    outcome = run_validity_gates(exp, ref)
    assert outcome.passed is True
    residual, _ = _compile(ref, exp, _predict(Decimal("0"), ident))
    assert residual.refusal is None or residual.refusal.reason is not (
        RefusalReason.UNDERDETERMINED_APPARATUS
    )
    assert residual.score_eligible is True


def _assert_flagged_residual_is_excluded_from_measured_headline(
    residual: Residual,
    context: ScoreContext,
    engine: Engine,
) -> None:
    assert residual.rail is not None
    strata = score_mod.flagged_strata(residual.notices)
    assert strata
    assert {
        (row["stratum"], row["rail"]): row["n"]
        for row in score_mod.flagged_stratum_rows(
            (residual,), engines=(engine,)
        )
    } == {(stratum, residual.rail.value): 1 for stratum in strata}
    headline = next(
        row
        for row in score_mod.headline_rows(
            (residual,), context=context, engines=(engine,)
        )
        if row["rail"] == residual.rail.value
    )
    assert headline["n"] == 0


def test_unknown_method_on_vapour_is_predicted_and_flagged_per_d460(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    '''d-460: "Refusal is only for rows no engine can call. Any other unknown
    (method, pressure, phase, apparatus knob, regime, basis, reference state,
    source relation, alpha) takes a stated default with a typed flag in the
    flagged tier; never silent, no default written into an extract."'''

    exp = _unknown_method_experiment()
    gate = underdetermined_apparatus(exp, Quantity.P_SAT)
    assert gate.passed is False
    assert gate.reason is RefusalReason.METHOD_UNKNOWN
    assert gate.primary_check == "method"
    assert gate.reason is not RefusalReason.UNDERDETERMINED_APPARATUS

    ident = F.psat_identity("Na")
    ref = F.observation(
        "yakovlev-psat",
        exp.experiment_id,
        ident,
        Decimal("0.1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    residual, _ = _compile(
        ref,
        exp,
        _predict(Decimal("0.1"), ident),
        review="reviewed",
    )
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.score_eligible is False
    notice = next(
        item
        for item in residual.notices
        if item.kind is NoticeKind.UNVERIFIED_APPARATUS
    )
    assert notice.reason.startswith(
        "method_unknown: original_reason=source does not state method"
    )
    assert "check_detail=" in notice.reason
    assert "default=engine-native input path on the unchanged row" in notice.reason
    assert notice.authority is Authority.EXTRAPOLATED
    context = _context(F.work(), exp, ref, review="reviewed")
    _assert_flagged_residual_is_excluded_from_measured_headline(
        residual, context, Engine.INTERNAL_ANALYTICAL
    )

    with monkeypatch.context() as mutation:
        mutation.setattr(
            score_mod,
            "_measured_residuals",
            lambda residuals, *_args, **_kwargs: list(residuals),
        )
        with pytest.raises(AssertionError):
            _assert_flagged_residual_is_excluded_from_measured_headline(
                residual, context, Engine.INTERNAL_ANALYTICAL
            )


def _browning_potter_pa(temperature_K: float) -> float:
    # Fink & Leibowitz ANL/RE-95/2 §1.2 Eq. (1), written here.
    ln_p_mpa = 11.9463 - 12633.73 / temperature_K - 0.4672 * math.log(temperature_K)
    return 1.0e6 * math.exp(ln_p_mpa)


@pytest.mark.parametrize("temperature", [Decimal("1056"), Decimal("1200")])
def test_static_equilibrium_pressure_uses_pure_sodium_total_surface(
    temperature: Decimal,
) -> None:
    experiment = F.tabulation_experiment(
        method=MethodToken.STATIC_EQUILIBRIUM, T_K=temperature
    )
    identity = replace(
        F.psat_identity("Na", T_K=temperature),
        species=Species("Na", Phase.L),
    )
    reference = F.observation(
        "static-pure-sodium",
        experiment.experiment_id,
        identity,
        Decimal("0"),
        source_id="static-source",
    )

    prediction = predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, reference, experiment=experiment
    )
    expected_pressure = _browning_potter_pa(float(temperature))

    assert prediction.value is not None
    assert float(prediction.value) == pytest.approx(expected_pressure, rel=1e-9)
    assert prediction.unit == "Pa"
    assert prediction.coefficient_basis == "pure_component_saturation"
    assert prediction.identity is identity
    assert prediction.identity.species.phase.value is Phase.L
    assert prediction.authority is Authority.CERTIFIED
    assert prediction.notices == ()


# Matching-basis pressures captured from predict_with_engine. The mismatched
# reservoir and the Si phase-boundary gap are refused below.
_ANTOINE_MATCHING_CASES = (
    ("Si", Decimal("2000"), Phase.L, Decimal("4.410122194873473"), ()),
    ("Si", Decimal("1000"), Phase.CR, Decimal("1.5560633803943994E-11"), ()),
    ("Si", Decimal("1800"), Phase.L, Decimal("0.320744894252916"), ()),
    ("Mn", Decimal("1400"), Phase.CR, Decimal("22.630450812668585"), ()),
    ("Mn", Decimal("1519"), Phase.CR, Decimal("135.85703758590856"), ()),
)


def _static_psat(formula: str, temperature: Decimal, reservoir_phase: Phase):
    experiment = F.tabulation_experiment(
        method=MethodToken.STATIC_EQUILIBRIUM, T_K=temperature
    )
    identity = F.psat_identity(
        formula, T_K=temperature, reservoir_phase=reservoir_phase
    )
    observation = F.observation(
        f"static-{formula}-{temperature}-{reservoir_phase.value}",
        experiment.experiment_id,
        identity,
        Decimal("0"),
        source_id="antoine-pin",
    )
    return predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, observation, experiment=experiment
    )


def _assert_antoine_phase_refusal(
    formula: str,
    temperature: Decimal,
    phase: Phase,
    *,
    reason: str,
    observation_basis: str | None = None,
    segment_basis: str | None = None,
    left_basis: str | None = None,
    right_basis: str | None = None,
):
    prediction = _static_psat(formula, temperature, phase)
    assert prediction.value is None
    assert prediction.refusal_reason is RefusalReason.IDENTITY_MISMATCH
    assert prediction.refusal_detail["reason"] == reason
    if observation_basis is not None:
        assert prediction.refusal_detail["observation_reservoir_basis"] == observation_basis
        assert prediction.refusal_detail["segment_basis"] == segment_basis
    if left_basis is not None:
        assert prediction.refusal_detail["left_segment_basis"] == left_basis
        assert prediction.refusal_detail["right_segment_basis"] == right_basis
    return prediction


def test_static_equilibrium_antoine_refuses_reservoir_phase_and_phase_boundary_gaps() -> None:
    for formula, temperature, phase, expected, notice_reasons in _ANTOINE_MATCHING_CASES:
        prediction = _static_psat(formula, temperature, phase)
        assert prediction.refusal_reason is None, (formula, temperature, phase)
        assert prediction.value == expected
        assert tuple(notice.reason for notice in prediction.notices) == notice_reasons

    for temperature in (Decimal("1056"), Decimal("1200")):
        prediction = _static_psat("Na", temperature, Phase.L)
        assert prediction.refusal_reason is None
        assert float(prediction.value) == pytest.approx(
            _browning_potter_pa(float(temperature)),
            rel=1e-9,
        )
        assert prediction.notices == ()
        assert prediction.coefficient_basis == "pure_component_saturation"

    _assert_antoine_phase_refusal(
        "Si",
        Decimal("2000"),
        Phase.CR,
        reason="antoine-reservoir-phase-mismatch",
        observation_basis="Si(cr)",
        segment_basis="liquid_janaf(l)",
    )
    _assert_antoine_phase_refusal(
        "Mn",
        Decimal("1600"),
        Phase.CR,
        reason="antoine-reservoir-phase-mismatch",
        observation_basis="Mn(cr)",
        segment_basis="liquid_nist_janaf_chase_1998(l)",
    )
    _assert_antoine_phase_refusal(
        "Mn",
        Decimal("1519"),
        Phase.L,
        reason="antoine-reservoir-phase-mismatch",
        observation_basis="Mn(l)",
        segment_basis="solid_nist_janaf_chase_1998(cr)",
    )
    for phase in (Phase.CR, Phase.L):
        _assert_antoine_phase_refusal(
            "Si",
            Decimal("1690"),
            phase,
            reason="antoine-gap-crosses-phase-boundary",
            left_basis="crystal_janaf(cr)",
            right_basis="liquid_janaf(l)",
        )

    from engines.antoine import _antoine_log10_pressure
    from engines.builtin.vapor_pressure import (
        _pow10_pressure_or_raise,
        vapor_pressure_antoine_coefficients,
        wall_condensation_antoine_coefficients,
    )
    from simulator.battery.score import REPO_ROOT, load_yaml
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

    silicon = vapor_pressure_legacy_view(
        load_yaml(REPO_ROOT / "data/vapor_pressures.yaml")
    )["metals"]["Si"]
    liquid_segment = next(
        segment
        for segment in silicon["pure_component_antoine"]["segments"]
        if segment["name"] == "liquid_janaf"
    )
    # Si(cr) is certified through the 1685 K melting join. Si(l) is certified
    # from 1700 K. 1690 K is above that join, so the extension is the liquid
    # segment. The comparison pressure is the production Antoine owner
    # applied to that segment's coefficients.
    expected_1690 = _pow10_pressure_or_raise(
        _antoine_log10_pressure(
            float(liquid_segment["A"]),
            float(liquid_segment["B"]),
            float(liquid_segment["C"]),
            1690.0,
        ),
        species="Si",
        field="liquid_janaf",
    )
    expected_1700 = _pow10_pressure_or_raise(
        _antoine_log10_pressure(
            float(liquid_segment["A"]),
            float(liquid_segment["B"]),
            float(liquid_segment["C"]),
            1700.0,
        ),
        species="Si",
        field="liquid_janaf",
    )
    for selector in (
        wall_condensation_antoine_coefficients,
        vapor_pressure_antoine_coefficients,
    ):
        selected, block = selector(silicon, 1690.0)
        assert block == "pure_component_antoine"
        assert selected["selection_refusal"] == "antoine-gap-crosses-phase-boundary"
        assert selected["authority_level"] == "extrapolated"
        assert selected["name"] == "liquid_janaf"
        assert selected["segment_used"] == "liquid_janaf"
        assert selected["segment_choice"] == "liquid_above_declared_transition"
        assert float(selected["transition_temperature_K"]) == 1685.0
        assert [float(value) for value in selected["certified_band_K"]] == [
            1700.0,
            3500.0,
        ]
        assert [float(value) for value in selected["gap_band_K"]] == [1685.0, 1700.0]
        assert [float(value) for value in selected["left_segment_band_K"]] == [
            100.0,
            1685.0,
        ]
        assert [float(value) for value in selected["right_segment_band_K"]] == [
            1700.0,
            3500.0,
        ]
        assert float(selected["A"]) == float(liquid_segment["A"])
        crystal, _ = selector(silicon, 1500.0)
        liquid, _ = selector(silicon, 1800.0)
        assert crystal["name"] == "crystal_janaf"
        assert liquid["name"] == "liquid_janaf"
        assert "selection_refusal" not in crystal
        assert "selection_refusal" not in liquid

    # The gap is out of domain, not a missing fit. Wall deposition predicts
    # the liquid extension, flags it, and keeps a nonzero driving pressure.
    # The row metadata band [1400, 2273.15] is not either segment's band.
    from simulator.condensation import (
        _try_antoine_psat_pa,
        _wall_deposition_driving_pressure_pa,
    )

    vapor = load_yaml(REPO_ROOT / "data/vapor_pressures.yaml")
    extrapolations: dict = {}
    pressure, refused = _try_antoine_psat_pa(
        "Si",
        1690.0,
        vapor_pressure_data=vapor,
        antoine_extrapolations=extrapolations,
    )
    assert refused is False
    assert pressure is not None and pressure > 0.0
    assert abs(pressure - expected_1690) / expected_1690 < 1e-12
    records = [
        record
        for record in extrapolations.values()
        if record.get("authority_level") == "extrapolated"
        and float(record.get("temperature_K", -1)) == 1690.0
    ]
    assert len(records) == 1
    record = records[0]
    assert record["reason"] == "antoine-gap-crosses-phase-boundary"
    assert record["segment_used"] == "liquid_janaf"
    assert [float(value) for value in record["valid_range_K"]] == [1700.0, 3500.0]
    assert [float(value) for value in record["certified_band_K"]] == [1700.0, 3500.0]
    assert [float(value) for value in record["gap_band_K"]] == [1685.0, 1700.0]
    assert [float(value) for value in record["left_segment_band_K"]] == [100.0, 1685.0]
    assert [float(value) for value in record["right_segment_band_K"]] == [
        1700.0,
        3500.0,
    ]
    edge_pressure, edge_refused = _try_antoine_psat_pa(
        "Si",
        1700.0,
        vapor_pressure_data=vapor,
        antoine_extrapolations={},
    )
    assert edge_refused is False
    assert edge_pressure is not None
    assert abs(edge_pressure - expected_1700) / expected_1700 < 1e-12
    diagnostic: dict = {}
    driving = _wall_deposition_driving_pressure_pa(
        "Si",
        expected_1690 * 10.0,
        1690.0,
        vapor_pressure_data=vapor,
        reactive_product_backstop=False,
        diagnostic_out=diagnostic,
    )
    assert driving > 0.0
    assert diagnostic["wall_saturation_pressure_refused"] is False
    assert diagnostic["wall_saturation_pressure_pa"] > 0.0
    notice = diagnostic["wall_saturation_pressure_notice"]
    assert notice["authority_level"] == "extrapolated"
    assert notice["reason"] == "antoine-gap-crosses-phase-boundary"


def test_phase_gap_underflowing_preferred_flank_uses_the_other_flank() -> None:
    """A preferred flank that underflows to 0 is not an available extension.

    Si's join still names the liquid segment, but that segment's Antoine
    triple is replaced in memory with A=1, B=1e6, C=0. At 1690 K the
    exponentiated liquid pressure is 0. The crystal flank stays the
    shipped fit and is positive. The selector must use it and say so.
    """

    import copy

    from engines.antoine import _antoine_log10_pressure
    from engines.builtin.vapor_pressure import (
        _pow10_pressure_or_raise,
        wall_condensation_antoine_coefficients,
    )
    from simulator.battery.score import REPO_ROOT, load_yaml
    from simulator.condensation import (
        _try_antoine_psat_pa,
        _wall_deposition_driving_pressure_pa,
    )
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

    silicon = vapor_pressure_legacy_view(
        load_yaml(REPO_ROOT / "data/vapor_pressures.yaml")
    )["metals"]["Si"]
    row = copy.deepcopy(silicon)
    liquid = next(
        segment
        for segment in row["pure_component_antoine"]["segments"]
        if segment["name"] == "liquid_janaf"
    )
    liquid["A"] = 1.0
    liquid["B"] = 1_000_000.0
    liquid["C"] = 0.0
    crystal = next(
        segment
        for segment in row["pure_component_antoine"]["segments"]
        if segment["name"] == "crystal_janaf"
    )
    selected, block = wall_condensation_antoine_coefficients(row, 1690.0)
    assert block == "pure_component_antoine"
    assert selected["selection_refusal"] == "antoine-gap-crosses-phase-boundary"
    assert selected["name"] == "crystal_janaf"
    assert selected["segment_used"] == "crystal_janaf"
    assert selected["segment_choice"] == "only_finite_flank"
    assert selected["authority_level"] == "extrapolated"
    assert [float(value) for value in selected["certified_band_K"]] == [100.0, 1685.0]
    expected = _pow10_pressure_or_raise(
        _antoine_log10_pressure(
            float(crystal["A"]),
            float(crystal["B"]),
            float(crystal["C"]),
            1690.0,
        ),
        species="Si",
        field="crystal_janaf",
    )
    assert expected > 0.0
    vapor = {"metals": {"Si": row}}
    extrapolations: dict = {}
    pressure, refused = _try_antoine_psat_pa(
        "Si",
        1690.0,
        vapor_pressure_data=vapor,
        antoine_extrapolations=extrapolations,
    )
    assert refused is False
    assert pressure is not None and pressure > 0.0
    assert abs(pressure - expected) / expected < 1e-12
    diagnostic: dict = {}
    driving = _wall_deposition_driving_pressure_pa(
        "Si",
        1.0,
        1690.0,
        vapor_pressure_data=vapor,
        reactive_product_backstop=False,
        diagnostic_out=diagnostic,
    )
    assert driving > 0.0
    assert diagnostic["wall_saturation_pressure_refused"] is False
    notice = diagnostic["wall_saturation_pressure_notice"]
    assert notice["segment_used"] == "crystal_janaf"
    assert notice["segment_choice"] == "only_finite_flank"


_GAS_MAP_PARTIAL_PA = Decimal("1234.5")


def test_condensed_partial_pressure_is_not_read_from_the_gas_map(monkeypatch) -> None:
    """A condensed P_PARTIAL identity is not a gas-map partial pressure.

    Gas and an undeclared species phase still read gas_partial_pressures_Pa.
    The condensed identity refuses before equilibrate_cell.
    """

    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.diagnostic_helpers.binary_pot_battery import (
        EngineHandle,
        EquilibrateCell,
    )

    composition = Composition(
        basis="ordered_complete_mole_inventory",
        components=(("SiO2", Decimal("0.55")), ("Na2O", Decimal("0.45"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    base = F.activity_identity(
        formula="Na2O",
        component_basis="Na2O",
        composition=composition,
    )
    calls = {"n": 0}

    def fake_equilibrate(_handle, pot, *, temperature_K, po2, **_kwargs):
        calls["n"] += 1
        return EquilibrateCell(
            pot_id=pot.pot_id,
            engine=Engine.VAPOROCK.value,
            temperature_K=temperature_K,
            po2=po2,
            status="ok",
            refusal_reason=None,
            engine_status="ok",
            engine_reason=None,
            melt_activities={},
            gas_partial_pressures_Pa={"H2O": 1234.5},
            liquid_fraction=1.0,
            wall_s=0.0,
            cpu_s=0.0,
            hostname="test",
        )

    monkeypatch.setattr(battery, "equilibrate_cell", fake_equilibrate)
    handle = EngineHandle(
        name=Engine.VAPOROCK.value,
        backend=object(),
        available=True,
        unavailable_reason=None,
        takes_fo2=True,
        supports_intrinsic_fo2=False,
    )

    def predict(species: Species):
        identity = replace(base, quantity=Quantity.P_PARTIAL, species=species)
        observation = F.observation(
            f"partial-{species.formula}-{calls['n']}",
            "exp-1",
            identity,
            Decimal("0"),
            source_id="partial-pin",
        )
        return predict_with_engine(
            Engine.VAPOROCK,
            observation,
            handles={Engine.VAPOROCK.value: handle},
            isolated=False,
        )

    def assert_condensed_refusal(species: Species, basis: str) -> None:
        before = calls["n"]
        refused = predict(species)
        assert refused.value is None
        assert refused.refusal_reason is RefusalReason.IDENTITY_MISMATCH
        assert refused.refusal_detail["reason"] == (
            "partial-pressure-condensed-species-not-on-gas-map"
        )
        assert refused.refusal_detail["observation_basis"] == basis
        assert refused.refusal_detail["map_basis"] == "gas_partial_pressures_Pa(g)"
        assert calls["n"] == before

    assert_condensed_refusal(
        Species("H2O", Phase.CR, polymorph=State.of(Polymorph.CRYSTALLINE)),
        "H2O(cr)",
    )
    assert_condensed_refusal(Species("H2O", Phase.GLASS), "H2O(glass)")
    gas = predict(Species("H2O", Phase.G))
    assert gas.refusal_reason is None
    assert gas.value == _GAS_MAP_PARTIAL_PA
    assert calls["n"] == 1
    unknown = predict(Species("H2O", State.unknown("phase not printed")))
    assert unknown.refusal_reason is None
    assert unknown.value == _GAS_MAP_PARTIAL_PA
    assert calls["n"] == 2


def test_static_equilibrium_pressure_refuses_missing_reservoir_or_engine_total(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    experiment = F.tabulation_experiment(
        method=MethodToken.STATIC_EQUILIBRIUM, T_K=Decimal("1056")
    )
    missing_reservoir = F.observation(
        "static-missing-reservoir",
        experiment.experiment_id,
        replace(
            F.psat_identity("Na", T_K=Decimal("1056")),
            species=Species("Na", State.unknown("source does not state phase")),
            reservoir=State.unknown("source does not state condensed reservoir"),
        ),
        Decimal("33991.26"),
        source_id="static-source",
    )
    refusal = predict_with_engine(
        Engine.THERMOENGINE, missing_reservoir, experiment=experiment
    )
    assert refusal.refusal_reason is RefusalReason.IDENTITY_INCOMPLETE
    assert (
        refusal.refusal_detail["reason"]
        == "static_equilibrium_pure_reservoir_not_stated"
    )

    from simulator.diagnostic_helpers.binary_pot_battery import (
        EngineHandle,
        EquilibrateCell,
    )

    reference = F.observation(
        "static-engine-without-total",
        experiment.experiment_id,
        replace(
            F.psat_identity("Na", T_K=Decimal("1056")),
            species=Species("Na", Phase.L),
        ),
        Decimal("33991.26"),
        source_id="static-source",
    )
    reported_pressures: dict[str, float] = {}
    handle = EngineHandle(
        name=Engine.THERMOENGINE.value,
        backend=object(),
        available=True,
        unavailable_reason=None,
        takes_fo2=False,
        supports_intrinsic_fo2=True,
    )
    monkeypatch.setattr(battery, "open_battery_engine", lambda _name: handle)

    def fake_gas_pressures(_handle, pot, *, temperature_K, po2, **_kwargs):
        return EquilibrateCell(
            pot_id=pot.pot_id,
            engine=Engine.THERMOENGINE.value,
            temperature_K=temperature_K,
            po2=po2,
            status="ok",
            refusal_reason=None,
            engine_status="ok",
            engine_reason=None,
            melt_activities={},
            gas_partial_pressures_Pa=dict(reported_pressures),
            liquid_fraction=1.0,
            wall_s=0.0,
            cpu_s=0.0,
            hostname="test",
        )

    monkeypatch.setattr(battery, "equilibrate_cell", fake_gas_pressures)
    no_total = predict_with_engine(
        Engine.THERMOENGINE, reference, experiment=experiment
    )
    assert no_total.refusal_reason is RefusalReason.UNSUPPORTED
    assert (
        no_total.refusal_detail["reason"]
        == "static_equilibrium_total_pressure_not_reported"
    )

    reported_pressures.update({"Na": 20000.0, "Na2": 13991.26166001457})
    total = predict_with_engine(
        Engine.THERMOENGINE, reference, experiment=experiment
    )
    assert total.value is not None
    assert abs(float(total.value) - 33991.26) <= 33991.26e-6


@pytest.mark.parametrize("invalid_na2", (float("nan"), float("inf"), -1.0, None))
def test_static_equilibrium_pressure_refuses_invalid_reported_component(
    invalid_na2: float | None,
) -> None:
    from types import SimpleNamespace

    from simulator.diagnostic_helpers.binary_pot_battery import EngineHandle

    experiment = F.tabulation_experiment(
        method=MethodToken.STATIC_EQUILIBRIUM, T_K=Decimal("1056")
    )
    reference = F.observation(
        "static-invalid-component",
        experiment.experiment_id,
        replace(
            F.psat_identity("Na", T_K=Decimal("1056")),
            species=Species("Na", Phase.L),
        ),
        Decimal("33991.26"),
        source_id="static-source",
    )

    class Backend:
        reported_pressures = {"Na": 20000.0, "Na2": invalid_na2}

        def equilibrate(self, **_kwargs):
            return SimpleNamespace(
                status="ok",
                vapor_pressures_Pa=self.reported_pressures,
                activity_coefficients={},
                liquid_fraction=1.0,
                diagnostics={},
            )

    handle = EngineHandle(
        name=Engine.THERMOENGINE.value,
        backend=Backend(),
        available=True,
        unavailable_reason=None,
        takes_fo2=False,
        supports_intrinsic_fo2=True,
    )
    prediction = predict_with_engine(
        Engine.THERMOENGINE,
        reference,
        experiment=experiment,
        handles={Engine.THERMOENGINE.value: handle},
        isolated=False,
    )
    if invalid_na2 is None:
        # None is intentionally kept inside the backend's declared map.
        assert handle.backend.reported_pressures["Na2"] is None

    assert prediction.value is None
    assert prediction.refusal_reason is RefusalReason.METRIC_DOMAIN
    assert prediction.refusal_detail["reason"] == (
        "static_equilibrium_total_pressure_invalid"
    )
    assert prediction.refusal_detail["reported"] == ["Na", "Na2"]


def test_static_equilibrium_pressure_sums_valid_reported_components() -> None:
    from types import SimpleNamespace

    from simulator.diagnostic_helpers.binary_pot_battery import EngineHandle

    experiment = F.tabulation_experiment(
        method=MethodToken.STATIC_EQUILIBRIUM, T_K=Decimal("1056")
    )
    reference = F.observation(
        "static-valid-total",
        experiment.experiment_id,
        replace(
            F.psat_identity("Na", T_K=Decimal("1056")),
            species=Species("Na", Phase.L),
        ),
        Decimal("33991.26"),
        source_id="static-source",
    )

    class Backend:
        def equilibrate(self, **_kwargs):
            return SimpleNamespace(
                status="ok",
                vapor_pressures_Pa={"Na": 20000.0, "Na2": 13991.26166001457},
                activity_coefficients={},
                liquid_fraction=1.0,
                diagnostics={},
            )

    handle = EngineHandle(
        name=Engine.THERMOENGINE.value,
        backend=Backend(),
        available=True,
        unavailable_reason=None,
        takes_fo2=False,
        supports_intrinsic_fo2=True,
    )
    prediction = predict_with_engine(
        Engine.THERMOENGINE,
        reference,
        experiment=experiment,
        handles={Engine.THERMOENGINE.value: handle},
        isolated=False,
    )

    assert prediction.value is not None
    assert float(prediction.value) == pytest.approx(33991.26166001457)
    assert prediction.unit == "Pa"


@pytest.mark.parametrize(
    ("quantity", "formula", "sample_phase", "phase_role"),
    (
        (Quantity.ACTIVITY, "Mn", Phase.L, PhaseRole.METAL),
        (Quantity.ACTIVITY, "Cr2O3", Phase.CR, None),
    ),
    ids=("metal-activity", "crystalline-oxide-activity"),
)
def test_static_equilibrium_non_slag_melt_rows_refuse_before_predictor(
    quantity: Quantity,
    formula: str,
    sample_phase: Phase,
    phase_role: PhaseRole | None,
) -> None:
    experiment = F.tabulation_experiment(method=MethodToken.STATIC_EQUILIBRIUM)
    identity = replace(
        F.activity_identity(formula=formula, component_basis=formula),
        quantity=quantity,
        species=Species(
            formula,
            sample_phase,
            polymorph=(
                State.unknown("source does not state polymorph")
                if sample_phase is Phase.CR
                else None
            ),
        ),
        phase_role=None if phase_role is None else State.of(phase_role),
    )
    reference = F.observation(
        f"static-method-{quantity.value}-{formula}",
        experiment.experiment_id,
        identity,
        Decimal("0.5"),
        source_id="static-source",
    )
    calls: list[Engine] = []

    def predict(engine, observation, **_kwargs):
        calls.append(engine)
        return _predict(Decimal("0.5"), observation.identity)

    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=ScoreContext(
            works={},
            experiments={experiment.experiment_id: experiment},
            observations={reference.observation_id: reference},
        ),
        predict=predict,
    )

    assert calls == []
    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.detail["reason"] == (
        "static_equilibrium_method_is_vapour_rail_only"
    )


@pytest.mark.parametrize(
    ("quantity", "formula", "phase_role", "counter_role", "expected_rail"),
    (
        (
            Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
            "SiO2",
            PhaseRole.SLAG,
            None,
            Rail.MELT_ACTIVITY,
        ),
        (
            Quantity.DISTRIBUTION_RATIO,
            "Mn",
            PhaseRole.SLAG,
            PhaseRole.METAL,
            Rail.REDOX,
        ),
    ),
    ids=("phase-composition", "slag-metal-partition-ratio"),
)
def test_static_phase_assemblage_rows_reach_predictor(
    quantity: Quantity,
    formula: str,
    phase_role: PhaseRole,
    counter_role: PhaseRole | None,
    expected_rail: Rail,
) -> None:
    experiment = F.tabulation_experiment(method=MethodToken.STATIC_EQUILIBRIUM)
    identity = replace(
        F.activity_identity(formula=formula),
        quantity=quantity,
        subtype=(
            State.of("wt_percent")
            if quantity is Quantity.EQUILIBRIUM_PHASE_COMPOSITION
            else State.not_applicable("distribution ratio")
        ),
        phase_role=State.of(phase_role),
        counter_phase_role=(
            State.not_applicable("not a ratio")
            if counter_role is None
            else State.of(counter_role)
        ),
    )
    reference = F.observation(
        f"static-phase-row-{quantity.value}-{formula}",
        experiment.experiment_id,
        identity,
        Decimal("0.5"),
        source_id="static-source",
    )
    calls: list[Engine] = []

    def predict(engine, observation, **_kwargs):
        calls.append(engine)
        return _predict(Decimal("0.5"), observation.identity)

    residual, _candidate = compile_residual(
        reference,
        Engine.MAGEMIN,
        context=ScoreContext(
            works={},
            experiments={experiment.experiment_id: experiment},
            observations={reference.observation_id: reference},
        ),
        predict=predict,
    )

    assert residual.rail is expected_rail
    assert calls == [Engine.MAGEMIN]


def test_static_total_pressure_default_is_excluded_from_measured_headline_and_mutation_bites(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    experiment = F.tabulation_experiment(method=MethodToken.STATIC_EQUILIBRIUM)
    experiment = replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=Located(
                State.unknown("source does not print total pressure")
            ),
            sweep_gas=Located(State.unknown("source does not state a sweep gas")),
        ),
    )
    # The phase-composition profile rejects valued activity axes, and an
    # unknown required fO2 is not a comparable identity. Printed pO2 keeps
    # the unprinted total pressure as the default under test.
    identity = replace(
        F.activity_identity(formula="SiO2"),
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        subtype=State.of("wt_percent"),
        phase_role=State.of(PhaseRole.SLAG),
        counter_phase_role=State.not_applicable("not a ratio"),
        per=State.not_applicable("phase composition has no per basis"),
        reference_state=State.not_applicable(
            "phase composition has no activity reference"
        ),
        fO2_Pa=State.of(Decimal("1e-8")),
        total_pressure_Pa=State.unknown("source does not print total pressure"),
    )
    reference = F.observation(
        "static-total-pressure-default",
        experiment.experiment_id,
        identity,
        Decimal("0.5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    context = _context(F.work(), experiment, reference, review="reviewed")

    def compile():
        return compile_residual(
            reference,
            Engine.INTERNAL_ANALYTICAL,
            context=context,
            predict=lambda _engine, observation, **_kwargs: _predict(
                Decimal("0.5"), observation.identity
            ),
        )[0]

    residual = compile()
    assert score_mod.flagged_strata(residual.notices) == (
        score_mod.FLAGGED_STRATUM_OUT_OF_CERTIFIED_BAND,
    )
    _assert_flagged_residual_is_excluded_from_measured_headline(
        residual, context, Engine.INTERNAL_ANALYTICAL
    )

    with monkeypatch.context() as mutation:
        mutation.setattr(
            score_mod,
            "_static_total_pressure_stratum_notice",
            lambda quantity, *, reason, band: score_mod._assumption_notice(
                quantity, reason
            ),
        )
        unstratified = compile()
        assert score_mod.flagged_strata(unstratified.notices) == ()
        headline = next(
            row
            for row in score_mod.headline_rows(
                (unstratified,),
                context=context,
                engines=(Engine.INTERNAL_ANALYTICAL,),
            )
            if row["rail"] == Rail.MELT_ACTIVITY.value
        )
        assert headline["n"] == 1
        with pytest.raises(AssertionError):
            _assert_flagged_residual_is_excluded_from_measured_headline(
                unstratified, context, Engine.INTERNAL_ANALYTICAL
            )


def test_printed_vacuum_static_notice_matches_phase_call_pressure() -> None:
    """A printed vacuum uses the phase owner's 1 bar default, not an omission."""

    from simulator.physical_constants import BAR_PA_DECIMAL

    experiment = F.tabulation_experiment(method=MethodToken.STATIC_EQUILIBRIUM)
    experiment = replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=Located(
                State.unknown(
                    "source mentions vacuum but prints no numeric total pressure"
                )
            ),
            sweep_gas=Located(State.unknown("source does not state a sweep gas")),
        ),
    )
    identity = replace(
        F.activity_identity(formula="SiO2"),
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        subtype=State.of("wt_percent"),
        phase_role=State.of(PhaseRole.SLAG),
        counter_phase_role=State.not_applicable("not a ratio"),
        per=State.not_applicable("phase composition has no per basis"),
        reference_state=State.not_applicable(
            "phase composition has no activity reference"
        ),
        # A valued fO2 is a printed oxygen pressure and never reaches the
        # vacuum arm. Leave oxygen unknown so the printed vacuum text is
        # the atmosphere classification under test.
        fO2_Pa=State.unknown("source does not print oxygen pressure"),
        total_pressure_Pa=State.unknown("source does not print total pressure"),
    )
    reference = F.observation(
        "static-printed-vacuum-pressure",
        experiment.experiment_id,
        identity,
        Decimal("0.5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    context = _context(F.work(), experiment, reference, review="reviewed")
    seen: list[object] = []

    def predict(_engine, observation, **_kwargs):
        seen.append(observation.identity.total_pressure_Pa)
        return _predict(Decimal("0.5"), observation.identity)

    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        predict=predict,
    )

    assert seen
    call_pressure = seen[0]
    assert call_pressure is not None and call_pressure.is_value
    assert call_pressure.value == BAR_PA_DECIMAL
    reasons = [notice.reason for notice in residual.notices]
    assert any(
        "stated_default_total_pressure:" in reason
        and "condensed-phase default" in reason
        and "1 bar = 100000 Pa" in reason
        for reason in reasons
    )
    assert not any(
        "ambient total-pressure default is omitted" in reason for reason in reasons
    )
    assert not any(
        notice.band == "static_total_pressure_unquantified_vacuum"
        for notice in residual.notices
    )
    assert score_mod.flagged_strata(residual.notices) == (
        score_mod.FLAGGED_STRATUM_STATED_DEFAULT_TOTAL_PRESSURE,
    )


@pytest.mark.parametrize(
    ("quantity", "formula", "reason"),
    (
        (
            Quantity.ACTIVITY_COEFFICIENT,
            "Cr",
            "Eq. 24 is a regression over multiple chromium mole fractions below 10^-2.",
        ),
        (
            Quantity.ACTIVITY,
            "Cr2O3",
            "Eq. 26 is reduced across multiple Cu-Cr alloy compositions.",
        ),
        (
            Quantity.ACTIVITY,
            "Cr2O3",
            "Eq. 27 is reduced across multiple Cu-Cr alloy compositions.",
        ),
    ),
    ids=(
        "coefficient-regression",
        "solid-activity-fit-eq26",
        "solid-activity-fit-eq27",
    ),
)
def test_static_activity_fit_across_compositions_is_not_an_observable(
    quantity: Quantity, formula: str, reason: str
) -> None:
    experiment = F.tabulation_experiment(method=MethodToken.STATIC_EQUILIBRIUM)
    identity = replace(
        F.activity_identity(formula=formula),
        quantity=quantity,
        species=Species(formula, Phase.CR if formula == "Cr2O3" else Phase.L),
        phase_role=(
            State.of(PhaseRole.METAL)
            if quantity is Quantity.ACTIVITY_COEFFICIENT
            else None
        ),
        composition=State.unknown(reason),
    )
    reference = F.observation(
        f"static-fit-{quantity.value}-{formula}",
        experiment.experiment_id,
        identity,
        Decimal("0.5"),
        source_id="static-source",
    )
    calls: list[Engine] = []

    def predict(engine, observation, **_kwargs):
        calls.append(engine)
        return _predict(Decimal("0.5"), observation.identity)

    residual, _candidate = compile_residual(
        reference,
        Engine.MAGEMIN,
        context=ScoreContext(
            works={},
            experiments={experiment.experiment_id: experiment},
            observations={reference.observation_id: reference},
        ),
        predict=predict,
    )

    assert calls == []
    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.UNSUPPORTED
    assert residual.refusal.detail["reason"] == "not_an_observable"


def test_static_metal_activity_without_inputs_names_missing_inputs() -> None:
    experiment = F.tabulation_experiment(method=MethodToken.STATIC_EQUILIBRIUM)
    identity = replace(
        F.activity_identity(formula="Mn"),
        species=Species("Mn", Phase.L),
        phase_role=State.of(PhaseRole.METAL),
        temperature_K=State.unknown("temperature not printed"),
        composition=State.unknown("alloy composition not printed"),
        reference_state=State.unknown("activity reference state not stated"),
    )
    reference = F.observation(
        "static-metal-activity-missing-inputs",
        experiment.experiment_id,
        identity,
        Decimal("0.5"),
        source_id="static-source",
    )
    calls: list[Engine] = []

    def predict(engine, observation, **_kwargs):
        calls.append(engine)
        return _predict(Decimal("0.5"), observation.identity)

    residual, _candidate = compile_residual(
        reference,
        Engine.MAGEMIN,
        context=ScoreContext(
            works={},
            experiments={experiment.experiment_id: experiment},
            observations={reference.observation_id: reference},
        ),
        predict=predict,
    )

    assert calls == []
    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_INCOMPLETE
    assert residual.refusal.detail == {
        "reason": "missing_input",
        "quantity": "activity",
        "phase_role": "metal",
        "inputs": ["temperature_K", "composition", "reference_state"],
    }


def test_static_phase_composition_uses_typed_missing_composition_before_engine_call() -> None:
    experiment = F.tabulation_experiment(method=MethodToken.STATIC_EQUILIBRIUM)
    experiment = replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=Located(
                State.unknown("source does not print total pressure")
            ),
            sweep_gas=Located(State.unknown("source does not state a sweep gas")),
        ),
    )
    identity = replace(
        F.activity_identity(formula="SiO2"),
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        composition=State.unknown("no usable composition is available"),
        subtype=State.of("wt_percent"),
        phase_role=State.of(PhaseRole.SLAG),
        counter_phase_role=State.not_applicable("not a ratio"),
        fO2_Pa=State.unknown("only an oxygen-potential range is printed"),
        total_pressure_Pa=State.unknown("source does not print total pressure"),
    )
    reference = F.observation(
        "static-phase-composition-missing-fo2",
        experiment.experiment_id,
        identity,
        Decimal("0.5"),
        source_id="static-source",
    )

    residual, candidate = compile_residual(
        reference,
        Engine.MAGEMIN,
        context=ScoreContext(
            works={},
            experiments={experiment.experiment_id: experiment},
            observations={reference.observation_id: reference},
        ),
    )

    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_INCOMPLETE
    assert residual.refusal.detail == {
        "reason": "missing_input",
        "input": "composition",
        "detail": "no usable composition is available",
    }
    assert candidate is None
    assert residual.execution.state is ExecutionState.NOT_PROBED
    pressure_notice = next(
        notice
        for notice in residual.notices
        if notice.kind is NoticeKind.PRESSURE_PROVENANCE_UNKNOWN
    )
    assert "default=1 atm (101325 Pa" in pressure_notice.reason
    assert "flag=static_total_pressure_default" in pressure_notice.reason
    assert reference.identity.total_pressure_Pa.is_unknown


def test_static_phase_target_in_prediction_input_is_typed_and_guard_mutation_bites(
    monkeypatch,
) -> None:
    experiment = F.tabulation_experiment(method=MethodToken.STATIC_EQUILIBRIUM)
    composition = Composition(
        basis="printed_phase_composition",
        amount_basis=AmountBasis.MASS_PERCENT,
        components=(
            ("Na2O", Decimal("53.6")),
            ("SiO2", Decimal("37.78")),
            ("MgO", Decimal("6.28")),
        ),
    )
    identity = replace(
        F.activity_identity(formula="SiO2"),
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        composition=State.of(composition),
        subtype=State.of("wt_percent"),
        phase_role=State.of(PhaseRole.SLAG),
        counter_phase_role=State.not_applicable("not a ratio"),
    )
    reference = replace(
        F.observation(
            "static-phase-own-target-in-input",
            experiment.experiment_id,
            identity,
            Decimal("37.78"),
            source_id="static-source",
        ),
        locator=F.loc(
            page=6,
            table="1",
            note="row_label=15; column_header=slag SiO2, wt%; printed_cell=37.78",
        ),
        point_conditions={
            "composition": Located(
                State.of(composition),
                locator=F.loc(
                    page=6,
                    table="1",
                    note="row_label=15; column_header=final slag oxide composition, wt%",
                ),
            )
        },
    )
    context = ScoreContext(
        works={},
        experiments={experiment.experiment_id: experiment},
        observations={reference.observation_id: reference},
    )
    calls: list[Engine] = []

    def predict(engine, observation, **_kwargs):
        calls.append(engine)
        return _predict(Decimal("37.78"), observation.identity)

    def assert_target_leakage_refusal(residual) -> None:
        assert residual.status is ResidualStatus.REFUSED
        assert residual.refusal is not None
        assert residual.refusal.reason is RefusalReason.INPUT_COMPOSITION_IS_SCORED_PHASE_ANALYSIS
        assert residual.refusal.detail == {
            "category": "invalid_input",
            "reason": "target_in_prediction_input",
            "formula": "SiO2",
            "input_amount": "37.78",
            "observed_amount": "37.78",
        }

    residual, _candidate = compile_residual(
        reference,
        Engine.MAGEMIN,
        context=context,
        predict=predict,
    )
    assert_target_leakage_refusal(residual)
    assert calls == []

    # Removing the owner guard restores the circular score; this assertion
    # proves the contract check fails if the production decision disappears.
    with monkeypatch.context() as mutation:
        mutation.setattr(
            score_mod,
            "_static_target_in_prediction_input_detail",
            lambda *_args, **_kwargs: None,
        )
        mutated, _candidate = compile_residual(
            reference,
            Engine.MAGEMIN,
            context=context,
            predict=predict,
        )
        with pytest.raises(AssertionError):
            assert_target_leakage_refusal(mutated)


@pytest.mark.parametrize("formula,rail", [("Na", Rail.VAPOUR), ("SiO", Rail.SIO_EVOLUTION)])
def test_knudsen_pressure_requires_directional_evidence_for_a_lower_bound(
    monkeypatch, formula, rail,
) -> None:
    experiment = F.kems_experiment("unverified-regime-lower-bound", kn=None)
    identity = replace(_partial_identity(), species=Species(formula, Phase.G))
    reference = F.observation(
        "unverified-regime-pressure-reading",
        experiment.experiment_id,
        identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    # No same-point in-cell pressure context verifies the molecular-flow regime.
    reference = replace(
        reference,
        point_conditions=None,
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="0.10 dex",
            value=Decimal("0.10"),
            basis="log10_dex",
        ),
    )

    def compile_at(candidate: Decimal):
        return _compile(reference, experiment, _predict(candidate, identity))[0]

    # Missing evidence leaves the printed two-sided band in force.
    above = compile_at(Decimal("10"))
    assert above.status is ResidualStatus.MISMATCH
    assert above.numeric.value == Decimal("1")
    assert above.score_eligible is False
    assert _NO_CLAIMED_BIAS in _in_cell_regime_notice(above).reason
    assert compile_at(Decimal("0.8")).status is ResidualStatus.MATCH

    # None of the current flow checks isolates depletion. Exercise that
    # decision at the validity seam without inventing a new gate.
    original_bias = score_mod.effusion_bias

    def isolated_depletion(name, detail):
        if name == "in_cell_partial_pressure_sum":
            return validity_mod.EffusionBias.LOWERS_ONLY
        return original_bias(name, detail)

    monkeypatch.setattr(score_mod, "effusion_bias", isolated_depletion)
    above = compile_at(Decimal("10"))
    assert "cell depletion" in _in_cell_regime_notice(above).reason
    assert "bias direction is not claimed" not in _in_cell_regime_notice(above).reason
    below = compile_at(Decimal("0.1"))
    within_uncertainty = compile_at(Decimal("0.8"))

    notice = next(
        notice
        for notice in above.notices
        if notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        and notice.reason.startswith(
            "apparatus_unverified:in_cell_partial_pressure_sum;"
        )
    )
    assert notice.reason.startswith(
        "apparatus_unverified:in_cell_partial_pressure_sum; original_reason="
    )
    assert (
        "; default=engine-native input path on the unchanged row; "
        "flag=regime_unverified: source claims molecular-flow Knudsen effusion; "
        "regime_default=authors' molecular-flow Knudsen claim; regime_limit="
    ) in notice.reason
    assert above.numeric is not None
    assert above.rail is rail
    assert above.numeric.value == Decimal("1")
    assert above.status is ResidualStatus.CONSISTENT_WITH_BOUND
    equal = compile_at(Decimal("1"))
    assert equal.numeric.value == 0
    assert equal.status is ResidualStatus.CONSISTENT_WITH_BOUND
    assert below.numeric is not None
    assert below.numeric.value == Decimal("-1.0")
    assert below.status is ResidualStatus.MISMATCH

    # A tenfold deficit is -1 dex in all three flagged report paths.
    engines = (Engine.INTERNAL_ANALYTICAL,)
    for pair in ([below], [above, below], [compile_at(Decimal("1000")), below]):
        payloads = [score_mod.residual_to_plain(row) for row in pair]
        report = score_mod._ScorePayloadAccumulator.from_rows(
            payloads, context=_context(F.work(), experiment, reference), engines=engines
        )
        for rows in (
            score_mod.flagged_stratum_rows(pair),
            score_mod.flagged_stratum_payloads(payloads, engines),
            report.flagged_records(),
        ):
            assert rows
            for row in rows:
                assert row["n"] == len(pair)
                assert row.get("n_consistent_with_bound", 0) == len(pair) - 1
                assert Decimal(row["median_dex"]) == -1
                assert Decimal(row["rms_dex"]) == 1
        headline = next(
            row for row in report.headline_records()
            if row["tier"] == "all_numeric" and row["rail"] == rail.value
        )
        assert headline.get("n_consistent_with_bound", 0) == len(pair) - 1
        assert headline["n_inside_band"] == 0
        assert headline["n_dex"] == 0

    original_notice_builder = score_mod._flagged_stratum_notices

    def without_regime_notice_token(*args, **kwargs):
        notices = original_notice_builder(*args, **kwargs)
        return tuple(
            replace(
                notice,
                reason=notice.reason.replace(
                    "flag=regime_unverified:", "flag=regime_label_changed:"
                ),
            )
            if notice.kind is NoticeKind.UNVERIFIED_APPARATUS
            else notice
            for notice in notices
        )

    monkeypatch.setattr(
        score_mod, "_flagged_stratum_notices", without_regime_notice_token
    )
    without_text_marker = compile_at(Decimal("10"))
    assert without_text_marker.numeric is not None
    assert without_text_marker.numeric.value == Decimal("1")
    assert without_text_marker.status is ResidualStatus.CONSISTENT_WITH_BOUND

    assert within_uncertainty.numeric is not None
    assert abs(within_uncertainty.numeric.value) < Decimal("0.10")
    assert within_uncertainty.status is ResidualStatus.MISMATCH

    verified_experiment = F.kems_experiment("verified-regime-two-sided", kn=20)
    verified_reference = replace(
        reference,
        observation_id="verified-regime-pressure-reading",
        experiment_id=verified_experiment.experiment_id,
    )
    two_sided, _ = _compile(
        verified_reference,
        verified_experiment,
        _predict(Decimal("10"), identity),
    )
    assert two_sided.numeric is not None
    assert two_sided.numeric.value == Decimal("1.0")
    assert two_sided.status is ResidualStatus.MISMATCH

    explicit_failure_experiment = F.kems_experiment(
        "explicit-regime-failure", kn=Decimal("0.1")
    )
    explicit_failure_reference = replace(
        reference,
        observation_id="explicit-regime-failure-reading",
        experiment_id=explicit_failure_experiment.experiment_id,
    )
    explicit_failure, _ = _compile(
        explicit_failure_reference,
        explicit_failure_experiment,
        _predict(Decimal("10"), identity),
    )
    # d-460: a published sub-threshold Knudsen number stays out of the
    # certified set, and the comparison is still scored. The gate fails.
    # Re-refusing the row is the mutation in test_w1203w1score.
    assert explicit_failure.numeric is not None
    assert explicit_failure.numeric.value == Decimal("1.0")
    assert explicit_failure.refusal is None
    assert explicit_failure.score_eligible is False
    assert explicit_failure.status is ResidualStatus.MISMATCH
    kn_notice = next(
        notice
        for notice in explicit_failure.notices
        if notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        and notice.reason.startswith("apparatus_unverified:orifice_knudsen;")
    )
    assert "regime unverified" in kn_notice.reason
    assert "knudsen_number_orifice=0.1" in kn_notice.reason
    assert "authority=extrapolated" in kn_notice.reason
    assert _CEILING_DOES_NOT_FIX_SIGN in kn_notice.reason
    for forbidden in _FORBIDDEN_BIAS_SENTENCES:
        assert forbidden not in kn_notice.reason


def _compilation_bound_pressure(monkeypatch):
    experiment = F.kems_experiment("compilation-bound", kn=None)
    identity = _partial_identity()
    reference = replace(
        F.observation(
            "compilation-bound-pressure", experiment.experiment_id, identity,
            Decimal("1"), evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="compilations-review-pressure",
        ),
        point_conditions=None,
    )
    monkeypatch.setattr(
        score_mod, "effusion_bias", lambda name, detail: validity_mod.EffusionBias.LOWERS_ONLY
    )
    return experiment, reference


def test_census_accepts_directional_shortfall_inside_printed_band(monkeypatch):
    from simulator.battery.compilation_tier import compilation_tier_census

    experiment, reference = _compilation_bound_pressure(monkeypatch)
    reference = replace(
        reference,
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED, verbatim="0.10 dex",
            value=Decimal("0.10"), basis="log10_dex",
        ),
    )
    prediction = _predict(Decimal("0.8"), reference.identity)
    row, _ = _compile(reference, experiment, prediction)
    assert row.status is ResidualStatus.MISMATCH
    assert -row.numeric.decision_band.value < row.numeric.value < 0

    def predict(engine, observation, **kwargs):
        return prediction

    monkeypatch.setattr(score_mod, "_score_predict_with_engine", predict)
    context = _context(F.work(), experiment, reference)
    engines = (Engine.INTERNAL_ANALYTICAL,)
    result = compilation_tier_census(context, engines=engines)
    summary, = result["rows"]
    assert summary["numeric"] == 1
    assert summary["no_band"] == 0
    assert summary["match_independent"] == summary["match_same_source"] == 0

    # Without the explicit verdict, this mismatch contradicts the symmetric
    # band. The ordinary audit must still catch it, even on a flagged row.
    def without_verdict(context, **kwargs):
        return (replace(row, numeric=replace(row.numeric, verdict=None)),), {}, []

    monkeypatch.setattr(score_mod, "_score_store_with_decisions", without_verdict)
    with pytest.raises(RuntimeError, match="scored compilation status/band mismatch"):
        compilation_tier_census(context, engines=engines)


def test_compilation_family_counts_bounds_without_point_error(monkeypatch):
    from simulator.battery import compilation_tier as tier

    experiment, reference = _compilation_bound_pressure(monkeypatch)
    row, _ = _compile(reference, experiment, _predict(Decimal("10"), reference.identity))
    assert row.status is ResidualStatus.CONSISTENT_WITH_BOUND
    observations = {reference.observation_id: reference}
    for lines in (
        tier.compilation_tier_lines([row], observations),
        tier.compilation_tier_lines_from_payloads([score_mod.residual_to_plain(row)], observations),
    ):
        summary, = (line for line in lines if "`p_partial`" in line)
        assert [part.strip() for part in summary.split("|")[3:8]] == ["1", "1", "0", "0", "—"]
        assert any(
            "consistent with bound" in line for line in lines
        )
        assert summary.split("|")[-2].strip() == "1"


def test_inoue_sulfur_static_phase_uses_flagged_c_co_point(monkeypatch) -> None:
    from simulator.battery.fo2_ladder import (
        _declared_static_co_pressure,
        resolve_row_fo2,
    )
    from simulator.melt_backend.base import EquilibriumResult
    from simulator.battery.source_declarations import SOURCE_DECLARATIONS, SourceRule
    from simulator.source_ids import INOUE_SUITO_SULFUR_SOURCE_ID

    temperature = Decimal("1523.15")
    experiment = F.tabulation_experiment(
        method=MethodToken.STATIC_EQUILIBRIUM,
        T_K=temperature,
    )
    identity = replace(
        F.activity_identity(formula="SiO2", T_K=temperature),
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        subtype=State.of("wt_percent"),
        phase_role=State.of(PhaseRole.SLAG),
        counter_phase_role=State.not_applicable("not a ratio"),
        fO2_Pa=State.unknown("mixed potential; C-CO dominant per p. 518"),
        total_pressure_Pa=State.unknown("P_CO=1 atm is stated on p. 518"),
    )
    reference = F.observation(
        "inoue-sulfur-static-phase-row",
        experiment.experiment_id,
        identity,
        Decimal("0.5"),
        source_id=INOUE_SUITO_SULFUR_SOURCE_ID,
    )
    resolved = resolve_row_fo2(
        experiment,
        None,
        reference,
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
    )
    assert resolved is not None
    assert resolved.route == "graphite_c_co_buffer"
    assert resolved.notice is not None
    assert "fo2_mixed_c_co_si_sio2_potential_c_co_dominant" in resolved.notice
    assert "PDF p. 5, right-column paragraph and Eq. 14" in resolved.notice
    located_co = _declared_static_co_pressure(
        experiment, reference, Quantity.EQUILIBRIUM_PHASE_COMPOSITION
    )
    assert located_co is not None and located_co.locator is not None
    assert located_co.locator.page == 5
    assert located_co.locator.published_page == 518
    assert located_co.locator.equation == "14"
    with monkeypatch.context() as source_rule_change:
        source_rule_change.setitem(
            SOURCE_DECLARATIONS[INOUE_SUITO_SULFUR_SOURCE_ID],
            "static_co_partial_pressure_Pa",
            SourceRule(Decimal("50662.5"), "test pressure override"),
        )
        changed_pressure = resolve_row_fo2(
            experiment,
            None,
            reference,
            quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        )
        assert changed_pressure is not None
        assert changed_pressure.route == resolved.route
        assert changed_pressure.log10_fO2_bar != resolved.log10_fO2_bar
        overridden_co = _declared_static_co_pressure(
            experiment, reference, Quantity.EQUILIBRIUM_PHASE_COMPOSITION
        )
        assert overridden_co is not None
        assert overridden_co.locator is None
        assert changed_pressure.notice is None or (
            "fo2_mixed_c_co_si_sio2_potential_c_co_dominant"
            not in changed_pressure.notice
        )

    calls: list[dict[str, object]] = []

    def hook(engine, **kwargs):
        calls.append({"engine": engine, **kwargs})
        return EquilibriumResult(
            liquid_fraction=1.0,
            phase_compositions={"slag": {"SiO2": 0.5}},
        )

    monkeypatch.setattr(score_mod, "_equilibrate_phase_assemblage", hook)
    residual, _candidate = compile_residual(
        reference,
        Engine.MAGEMIN,
        context=ScoreContext(
            works={},
            experiments={experiment.experiment_id: experiment},
            observations={reference.observation_id: reference},
        ),
    )

    assert len(calls) == 1
    assert calls[0]["fO2_log"] == resolved.log10_fO2_bar
    assert calls[0]["pressure_bar"] == 1.01325
    assert any(
        "fo2_mixed_c_co_si_sio2_potential_c_co_dominant" in notice.reason
        for notice in residual.notices
    )
    pressure_notice = next(
        notice
        for notice in residual.notices
        if notice.kind is NoticeKind.PRESSURE_PROVENANCE_UNKNOWN
    )
    assert "P_CO=1 atm" in pressure_notice.reason
    assert "static_total_pressure_from_buffer_statement" in pressure_notice.reason
    assert reference.identity.fO2_Pa.is_unknown
    assert reference.identity.total_pressure_Pa.is_unknown
    assert experiment.fO2_control is None

    from simulator.battery import fo2_ladder
    from types import SimpleNamespace

    with monkeypatch.context() as mutation:
        mutation.setattr(
            fo2_ladder,
            "oxygen_condition",
            lambda *_args, **_kwargs: SimpleNamespace(routes=()),
        )
        mutated = resolve_row_fo2(
            experiment,
            None,
            reference,
            quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        )
        # This mutation removes the C-CO source condition. The production
        # assertion above must fail under it rather than silently using a
        # different fO2 route.
        with pytest.raises(AssertionError):
            assert (
                mutated is not None
                and mutated.route == "graphite_c_co_buffer"
                and mutated.notice is not None
                and "fo2_mixed_c_co_si_sio2_potential_c_co_dominant"
                in mutated.notice
            )

    with monkeypatch.context() as mutation:
        mutation.setattr(
            fo2_ladder,
            "_declared_static_co_pressure",
            lambda *_args, **_kwargs: None,
        )
        mutated_residual, _candidate = compile_residual(
            reference,
            Engine.MAGEMIN,
            context=ScoreContext(
                works={},
                experiments={experiment.experiment_id: experiment},
                observations={reference.observation_id: reference},
            ),
        )
        with pytest.raises(AssertionError):
            assert any(
                "static_total_pressure_from_buffer_statement" in notice.reason
                for notice in mutated_residual.notices
            )


def test_rein_chipman_slag_silica_activity_reaches_predictor() -> None:
    experiment = F.tabulation_experiment(method=MethodToken.STATIC_EQUILIBRIUM)
    # The extract omits phase_role; its SiO2 activity is from the slag phase.
    identity = F.activity_identity(formula="SiO2", component_basis="SiO2")
    reference = F.observation(
        "rein_chipman_1965_fig2_sio2_1600_low",
        experiment.experiment_id,
        identity,
        Decimal("0.07943"),
        source_id="rein-chipman-1965-sio2-cao-mgo-al2o3",
    )
    calls: list[Engine] = []

    def predict(engine, observation, **_kwargs):
        calls.append(engine)
        return _predict(Decimal("0.07943"), observation.identity)

    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=ScoreContext(
            works={},
            experiments={experiment.experiment_id: experiment},
            observations={reference.observation_id: reference},
        ),
        predict=predict,
    )

    assert residual.rail is Rail.MELT_ACTIVITY
    assert calls == [Engine.INTERNAL_ANALYTICAL]


def test_static_equilibrium_melt_activity_reaches_predictor() -> None:
    experiment = F.tabulation_experiment(method=MethodToken.STATIC_EQUILIBRIUM)
    reference = F.observation(
        "static-method-activity",
        experiment.experiment_id,
        F.activity_identity(formula="NaO0.5"),
        Decimal("0.5"),
        source_id="static-source",
    )
    calls: list[Engine] = []

    def predict(engine, observation, **_kwargs):
        calls.append(engine)
        return _predict(Decimal("0.5"), observation.identity)

    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=ScoreContext(
            works={},
            experiments={experiment.experiment_id: experiment},
            observations={reference.observation_id: reference},
        ),
        predict=predict,
    )
    assert residual.rail is Rail.MELT_ACTIVITY
    # Reinstating the former non-vapour refusal leaves this list empty.
    assert calls == [Engine.INTERNAL_ANALYTICAL]


@pytest.mark.parametrize(
    "quantity", (Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT)
)
def test_published_typed_activity_and_coefficient_flags_pressure(
    quantity: Quantity,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    '''d-460: "Refusal is only for rows no engine can call. Any other unknown
    (method, pressure, phase, apparatus knob, regime, basis, reference state,
    source relation, alpha) takes a stated default with a typed flag in the
    flagged tier; never silent, no default written into an extract."'''

    from simulator.battery.score import (
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
        flagged_strata,
    )

    experiment = _unknown_method_experiment()
    identity = replace(
        F.activity_identity(
            formula="CaO",
            T_K=Decimal("1823"),
            endmember_phase=Phase.L,
            component_basis="CaO",
        ),
        quantity=quantity,
    )
    activity = F.observation(
        "published-cao-activity-unknown-method",
        experiment.experiment_id,
        identity,
        Decimal("0.4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="published-activity-work",
    )
    residual, _candidate = _compile(
        activity,
        experiment,
        _predict(Decimal("0.3"), identity),
        review="reviewed",
    )

    published_quantity = (
        "activity coefficient"
        if quantity is Quantity.ACTIVITY_COEFFICIENT
        else "activity"
    )

    def assert_unknown_method_flagged(candidate):
        assert candidate.status is not ResidualStatus.REFUSED
        assert candidate.numeric is not None
        assert candidate.score_eligible is False
        candidate_notice = next(
            item
            for item in candidate.notices
            if item.kind is NoticeKind.UNVERIFIED_APPARATUS
        )
        assert candidate_notice.reason.startswith(
            "method_unknown: original_reason=published "
            f"{published_quantity} has a typed condensed reference but its "
            "experiment method is not stated"
        )
        assert "check_detail=" in candidate_notice.reason
        assert "source does not state method" in candidate_notice.reason
        assert (
            "default=engine-native equilibrium activity without measurement correction"
            in candidate_notice.reason
        )
        assert candidate_notice.authority is Authority.EXTRAPOLATED

    assert_unknown_method_flagged(residual)
    assert flagged_strata(residual.notices) == (
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
    )
    context = _context(F.work(), experiment, activity, review="reviewed")
    _assert_flagged_residual_is_excluded_from_measured_headline(
        residual, context, Engine.INTERNAL_ANALYTICAL
    )

    if quantity is Quantity.ACTIVITY_COEFFICIENT:
        original_owner = score_mod._unverified_apparatus_notices

        def coefficient_method_refusal_mutant(reference, experiment, gates):
            if (
                reference.observation_id == activity.observation_id
                and experiment.method.is_unknown
                and gates.reason is RefusalReason.METHOD_UNKNOWN
            ):
                return ()
            return original_owner(reference, experiment, gates)

        with monkeypatch.context() as mutation:
            mutation.setattr(
                score_mod,
                "_unverified_apparatus_notices",
                coefficient_method_refusal_mutant,
            )
            mutated, _candidate = _compile(
                activity,
                experiment,
                _predict(Decimal("0.3"), identity),
                review="reviewed",
            )
            assert mutated.status is ResidualStatus.REFUSED
            assert mutated.refusal is not None
            assert mutated.refusal.reason is RefusalReason.METHOD_UNKNOWN
            with pytest.raises(AssertionError):
                assert_unknown_method_flagged(mutated)

    pressure_identities = (
        (F.psat_identity("Na"), Decimal("0.1")),
        (_partial_identity(), Decimal("1")),
    )
    for index, (pressure_identity, value) in enumerate(pressure_identities):
        pressure = F.observation(
            f"unknown-method-pressure-{index}",
            experiment.experiment_id,
            pressure_identity,
            value,
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="published-pressure-work",
        )
        flagged, _candidate = _compile(
            pressure,
            experiment,
            _predict(value, pressure_identity),
            review="reviewed",
        )
        assert flagged.status is ResidualStatus.NO_BAND
        assert flagged.numeric is not None
        assert flagged.numeric.value == Decimal("0")
        assert flagged.score_eligible is False
        notice = next(
            item
            for item in flagged.notices
            if item.kind is NoticeKind.UNVERIFIED_APPARATUS
        )
        assert notice.reason.startswith(
            "method_unknown: original_reason=source does not state method"
        )
        assert "check_detail=" in notice.reason
        assert "default=engine-native input path on the unchanged row" in notice.reason
        assert notice.authority is Authority.EXTRAPOLATED
        context = _context(F.work(), experiment, pressure, review="reviewed")
        _assert_flagged_residual_is_excluded_from_measured_headline(
            flagged, context, Engine.INTERNAL_ANALYTICAL
        )

    nonnumeric_activity = replace(
        activity,
        observation_id="published-cao-activity-unknown-method-no-numeric-value",
        value=Value(
            ValueKind.UNAVAILABLE,
            unavailable_reason="source has no numeric activity value",
        ),
    )
    nonnumeric_refused, _candidate = _compile(
        nonnumeric_activity,
        experiment,
        _predict(Decimal("0.3"), identity),
        review="reviewed",
    )
    assert nonnumeric_refused.status is ResidualStatus.REFUSED
    assert nonnumeric_refused.refusal is not None
    assert nonnumeric_refused.refusal.reason is RefusalReason.METRIC_DOMAIN
    assert not any(
        notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        for notice in nonnumeric_refused.notices
    )


def _w1_method_unknown_rail_case(
    rail: Rail,
) -> tuple[Experiment, Observation, EnginePrediction]:
    experiment = _unknown_method_experiment()
    if rail is Rail.VAPOUR:
        identity, value = F.psat_identity("Na"), Decimal("0.1")
    elif rail is Rail.MELT_ACTIVITY:
        identity, value = F.activity_identity(formula="CaO"), Decimal("0.4")
    elif rail is Rail.THERMOCHEMISTRY:
        identity = replace(F.o2_identity(), quantity=Quantity.LOG10_KF)
        value = Decimal("1")
    elif rail in {Rail.SIO_EVOLUTION, Rail.ALKALI_SHUTTLE}:
        formula = "SiO" if rail is Rail.SIO_EVOLUTION else "Na"
        apparatus_input = F.activity_identity()
        identity = replace(
            apparatus_input,
            quantity=Quantity.EVAPORATION_COEFFICIENT_ALPHA,
            species=Species(formula, Phase.L),
            subtype=State.of("langmuir_alpha"),
            per=State.of(PerBasis.DIMENSIONLESS),
            reference_state=State.not_applicable(
                "alpha row does not carry activity standard state"
            ),
            reservoir=State.of(Species(formula, Phase.G)),
            sweep_gas=State.of(
                SweepIdentity(
                    species="N2",
                    flow_sccm=State.of(Decimal("1")),
                    partial_pressure_Pa=State.of(Decimal("1")),
                )
            ),
            exposure=State.of(
                Exposure(
                    area_m2=State.of(Decimal("1")),
                    duration_s=State.of(Decimal("1")),
                )
            ),
        )
        value = Decimal("0.2")
    elif rail is Rail.PYROLYSIS_YIELD:
        identity = replace(
            F.activity_identity(formula="CaO", component_basis="CaO"),
            quantity=Quantity.YIELD_FRACTION,
            per=State.of(PerBasis.INITIAL_MASS),
            reference_state=State.not_applicable("yield has no reference state"),
            reservoir=State.of(Species("CaO", Phase.L)),
            sweep_gas=State.of(
                SweepIdentity(
                    species="N2",
                    flow_sccm=State.of(Decimal("1")),
                    partial_pressure_Pa=State.of(Decimal("1")),
                )
            ),
            exposure=State.of(
                Exposure(
                    area_m2=State.of(Decimal("1")),
                    duration_s=State.of(Decimal("1")),
                )
            ),
            sample_mass_kg=State.of(Decimal("0.001")),
        )
        value = Decimal("0.5")
    elif rail is Rail.WALL_DEPOSITION:
        identity, value = F.wall_deposit_identity(), Decimal("0.01")
    else:  # pragma: no cover - closed test matrix
        raise AssertionError(f"no W1 method-gate fixture for {rail}")

    reference = F.observation(
        f"w1-unknown-method-{rail.value}",
        experiment.experiment_id,
        identity,
        value,
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=f"w1-unknown-method-{rail.value}",
    )
    return experiment, reference, _predict(value / Decimal("2"), identity)


_W1_METHOD_GATED_RAILS = (
    Rail.VAPOUR,
    Rail.MELT_ACTIVITY,
    Rail.THERMOCHEMISTRY,
    Rail.SIO_EVOLUTION,
    Rail.PYROLYSIS_YIELD,
    Rail.WALL_DEPOSITION,
    Rail.ALKALI_SHUTTLE,
)


@pytest.mark.parametrize("rail", _W1_METHOD_GATED_RAILS)
def test_unknown_method_prices_residual_with_w1_notice_on_each_gated_rail(
    rail: Rail,
) -> None:
    experiment, reference, prediction = _w1_method_unknown_rail_case(rail)
    gates = run_validity_gates(experiment, reference)
    assert gates.passed is False
    assert gates.reason in {
        RefusalReason.METHOD_UNKNOWN,
        RefusalReason.UNDERDETERMINED_APPARATUS,
    }

    residual, _candidate = _compile(
        reference, experiment, prediction, review="reviewed"
    )

    assert residual.rail is rail
    assert residual.refusal is None
    assert residual.numeric is not None
    notices = tuple(
        item
        for item in residual.notices
        if item.kind is NoticeKind.UNVERIFIED_APPARATUS
    )
    notice = next(item for item in notices if item.reason.startswith("method_unknown:"))
    assert "source does not state method" in notice.reason
    assert notice.authority is Authority.EXTRAPOLATED
    assert notice.band is None
    if rail in {Rail.MELT_ACTIVITY, Rail.VAPOUR}:
        # Both unknown-method notice paths compare a half-scale prediction.
        assert residual.numeric.value == Decimal("-0.3010299956639812")

    expected, reason, _detail = score_mod.populate_numeric(
        quantity=quantity_token(reference.identity),
        candidate=prediction.value,
        reference=reference.value.point,
        source_relation=residual.source_relation,
        operation_override=score_mod._residual_metric_operation(
            quantity_token(reference.identity), reference
        ),
    )
    assert reason is None
    assert expected is not None
    assert residual.numeric.value == expected.value
    assert residual.numeric.operation is expected.operation


@pytest.mark.parametrize("rail", _W1_METHOD_GATED_RAILS)
def test_unknown_method_does_not_price_true_missing_input_on_each_gated_rail(
    rail: Rail,
) -> None:
    experiment, reference, _prediction = _w1_method_unknown_rail_case(rail)
    reference = replace(
        reference,
        observation_id=f"{reference.observation_id}-value-unavailable",
        value=Value(
            ValueKind.UNAVAILABLE,
            unavailable_reason="source has no numeric value",
        ),
    )
    calls: list[Engine] = []
    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        predict=lambda engine, _observation, **_kwargs: calls.append(engine),
    )

    assert residual.rail is rail
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.METRIC_DOMAIN
    assert calls == []
    assert not any(
        notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        for notice in residual.notices
    )


def test_uncalibrated_kems_pressure_without_recorded_calibration_is_flagged() -> None:
    experiment = F.kems_experiment(kn=Decimal("10"), calibrated=False)
    identity = F.psat_identity("Na")
    reference = F.observation(
        "w1-uncalibrated-kems-pressure",
        experiment.experiment_id,
        identity,
        Decimal("0.1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    gates = run_validity_gates(experiment, reference)
    assert gates.passed is False
    assert gates.reason is RefusalReason.UNDERDETERMINED_APPARATUS
    assert gates.primary_check == "kems_calibration"

    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        predict=_partial_prediction,
    )

    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.score_eligible is False
    assert residual.refusal is None
    assert any(
        notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        and notice.reason.startswith("calibration_not_grounded:")
        for notice in residual.notices
    )
    for forbidden in _FORBIDDEN_BIAS_SENTENCES:
        assert all(forbidden not in notice.reason for notice in residual.notices)


def test_crystalline_unknown_method_coefficient_keeps_numberless_refusal() -> None:
    experiment = _unknown_method_experiment()
    identity = F.activity_identity(
        formula="MnO",
        T_K=Decimal("1873"),
        endmember_phase=Phase.CR,
        component_basis="MnO",
        composition=Composition(
            "printed_oxides",
            (("MnO", Decimal("25")), ("SiO2", Decimal("75"))),
            AmountBasis.MASS_PERCENT,
        ),
    )
    reference_state = identity.reference_state.value
    identity = replace(
        identity,
        quantity=Quantity.ACTIVITY_COEFFICIENT,
        reference_state=State.of(
            replace(
                reference_state,
                endmember=replace(
                    reference_state.endmember,
                    polymorph=State.unknown("polymorph not stated"),
                ),
            )
        ),
    )
    reference = F.observation(
        "published-mno-coefficient-unknown-method-solid-reference",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_REDUCED,
        source_id="published-mno-coefficient-work",
    )
    prediction = EnginePrediction(
        engine=Engine.INTERNAL_ANALYTICAL,
        channel="internal-analytical",
        execution=Execution(state=ExecutionState.NOT_PROBED),
        authority=Authority.REFUSED,
        refusal_reason=RefusalReason.UNSUPPORTED,
        refusal_detail={"reason": "activity_coefficient_reference_state_mismatch"},
        identity=identity,
    )

    residual, _candidate = _compile(
        reference,
        experiment,
        prediction,
        review="reviewed",
    )

    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.UNSUPPORTED
    assert (
        residual.refusal.detail["reason"]
        == "activity_coefficient_reference_state_mismatch"
    )
    assert residual.numeric is None
    assert residual.score_eligible is False
    assert not any(
        notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        for notice in residual.notices
    )


def test_richter_langmuir_alpha_still_fails_exposed_area() -> None:
    geometry = ApparatusGeometry()
    exp = replace(
        F.tabulation_experiment(),
        method=State.of(MethodToken.LANGMUIR_FREE_EVAPORATION),
        apparatus=Apparatus(geometry=geometry),
    )
    gate = underdetermined_apparatus(exp, Quantity.EVAPORATION_COEFFICIENT_ALPHA)
    assert gate.passed is False
    assert gate.reason is RefusalReason.UNDERDETERMINED_APPARATUS
    assert gate.primary_check == "geometry_determinants"
    missing = next(
        c.detail["missing"] for c in gate.checks if c.name == "geometry_determinants"
    )
    assert "exposed_area_m2" in missing

    with_area = replace(
        exp,
        apparatus=Apparatus(
            geometry=ApparatusGeometry(exposed_area_m2=Located(State.of(Decimal("1e-4"))))
        ),
    )
    assert underdetermined_apparatus(
        with_area, Quantity.EVAPORATION_COEFFICIENT_ALPHA
    ).passed


@pytest.mark.parametrize("quantity", (Quantity.P_PARTIAL, Quantity.P_SAT))
def test_calibrated_kems_pressure_needs_no_effusion_geometry(quantity: Quantity) -> None:
    calibrated = F.kems_experiment(
        orifice_area=None, clausing=None, kn=None, calibrated=True
    )
    assert underdetermined_apparatus(calibrated, quantity).passed

    incomplete = F.kems_experiment(
        orifice_area=None, clausing=None, kn=None, calibrated=False
    )
    gate = underdetermined_apparatus(incomplete, quantity)
    check = next(c for c in gate.checks if c.name == "kems_calibration")
    assert check.detail["missing"] == ["calibration"]
    assert "calibration" in check.detail["reason"]
    if quantity is Quantity.P_PARTIAL:
        assert gate.passed
        assert check.detail["flag"] == "calibration_not_grounded"
        assert check.detail["calibration_record_status"] == "not_recorded"
    else:
        assert gate.passed is False
        assert gate.reason is RefusalReason.UNDERDETERMINED_APPARATUS
        assert gate.primary_check == "kems_calibration"

    complete = F.kems_experiment()
    assert underdetermined_apparatus(complete, Quantity.P_PARTIAL).passed
    ident = F.psat_identity("Na")
    ident = replace(ident, quantity=Quantity.P_PARTIAL)
    ref = F.observation(
        "kems-pi",
        complete.experiment_id,
        ident,
        Decimal("0.8"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    outcome = run_validity_gates(complete, ref)
    assert outcome.passed is True


def test_comparison_activity_cancels_cell_geometry_only_for_activity() -> None:
    provenance = {
        "comparison_method": {"kind": "ratio"},
        "common_knudsen_cell_constant": {"cancels": True},
        "melt_reference_pairing": {"kind": "same_effective_setup"},
    }
    experiment = F.kems_experiment(
        orifice_area=None, clausing=None, kn=None, calibrated=True
    )
    observation = replace(
        F.observation(
            "tsaplin-activity",
            experiment.experiment_id,
            F.activity_identity(),
            Decimal("0.2"),
            evidence=EvidenceClass.MEASURED_DIRECT,
        ),
        provenance=provenance,
    )
    gate = underdetermined_apparatus(
        experiment, Quantity.ACTIVITY, observation=observation
    )
    assert gate.passed is True
    assert any(
        check.name == "comparison_method_cell_constant_cancels" and check.passed
        for check in gate.checks
    )
    full_gate = run_validity_gates(experiment, observation)
    assert full_gate.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED

    without_provenance = replace(observation, provenance=None)
    missing = underdetermined_apparatus(
        experiment, Quantity.ACTIVITY, observation=without_provenance
    )
    assert missing.reason is RefusalReason.UNDERDETERMINED_APPARATUS
    assert missing.primary_check == "geometry_determinants"

    uncalibrated = F.kems_experiment(
        orifice_area=None, clausing=None, kn=None, calibrated=False
    )
    partial_identity = replace(F.psat_identity("Na"), quantity=Quantity.P_PARTIAL)
    partial = replace(
        F.observation(
            "tsaplin-partial-pressure",
            uncalibrated.experiment_id,
            partial_identity,
            Decimal("0.2"),
            evidence=EvidenceClass.MEASURED_DIRECT,
        ),
        provenance=provenance,
    )
    partial_gate = underdetermined_apparatus(
        uncalibrated, Quantity.P_PARTIAL, observation=partial
    )
    assert partial_gate.passed
    partial_check = next(
        check for check in partial_gate.checks if check.name == "kems_calibration"
    )
    assert partial_check.detail["flag"] == "calibration_not_grounded"


def _comparison_activity_provenance(pairing: str) -> dict[str, object]:
    return {
        "comparison_method": {"kind": "comparison_ratio"},
        "common_knudsen_cell_constant": {"cancels": True},
        "melt_reference_pairing": {"kind": pairing},
    }


def test_assumed_comparison_activity_scores_with_cancellation_notice() -> None:
    composition = Composition(
        "published_mole_fraction",
        (
            ("CaO", Decimal("0.335")),
            ("Al2O3", Decimal("0.335")),
            ("SiO2", Decimal("0.33")),
        ),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    identity = replace(
        F.activity_identity(formula="NaO0.5"),
        composition=State.unknown("composition is recorded on the source point"),
        fO2_Pa=State.unknown("fO2 is not printed"),
        total_pressure_Pa=State.unknown("total pressure is not printed"),
    )
    experiment = F.kems_experiment(
        orifice_area=None, clausing=None, kn=Decimal("20"), calibrated=True
    )
    reference = F.observation(
        "stolyarova-assumed-comparison-activity",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="stolyarova-1996-cao-alumina-silica-kems",
    )
    reference = replace(
        reference,
        provenance=_comparison_activity_provenance("same_effective_setup_assumed"),
        point_conditions={"composition": Located(State.of(composition))},
        notices=(
            Notice(
                kind=NoticeKind.COMPARISON_METHOD_CELL_CONSTANT_CANCELS,
                affected_quantities=(Quantity.ACTIVITY,),
                reason=(
                    "normalized comparison-method activity assumes cancellation "
                    "of the common Knudsen-cell constant (same instrument; "
                    "same-cell pairing not printed)"
                ),
                origin=reference.observation_id,
            ),
        ),
    )
    gates = run_validity_gates(experiment, reference)
    assert gates.passed
    geometry_check = next(
        check for check in gates.checks if check.name == "comparison_method_cell_constant_cancels"
    )
    assert geometry_check.detail["pairing"] == "same_effective_setup_assumed"
    assert geometry_check.detail["geometry"] == "not_required_for_normalized_activity"

    residual, _ = _compile(
        reference,
        experiment,
        _predict(Decimal("0.2"), identity),
        review="reviewed",
    )
    assert residual.status is not ResidualStatus.REFUSED
    assert residual.numeric is not None
    assert any(
        notice.kind is NoticeKind.COMPARISON_METHOD_CELL_CONSTANT_CANCELS
        and "assumes cancellation" in notice.reason
        and "same-cell pairing not printed" in notice.reason
        for notice in residual.notices
    )


def test_different_cell_comparison_activity_still_refuses_geometry() -> None:
    identity = F.activity_identity(formula="NaO0.5")
    experiment = F.kems_experiment(
        orifice_area=Decimal("3.14e-7"),
        clausing=Decimal("0.9"),
        kn=Decimal("20"),
        calibrated=True,
    )
    reference = replace(
        F.observation(
            "different-cell-comparison-activity",
            experiment.experiment_id,
            identity,
            Decimal("0.2"),
            evidence=EvidenceClass.MEASURED_DIRECT,
        ),
        provenance=_comparison_activity_provenance("different_cells_or_geometry"),
    )
    gate = underdetermined_apparatus(
        experiment, Quantity.ACTIVITY, observation=reference
    )
    assert gate.passed is False
    assert gate.reason is RefusalReason.UNDERDETERMINED_APPARATUS
    assert gate.primary_check == "geometry_determinants"
    geometry_check = next(
        check for check in gate.checks if check.name == "geometry_determinants"
    )
    assert "comparison_pairing_different_cells_or_geometry" in geometry_check.detail[
        "missing"
    ]

    residual, _ = _compile(
        reference,
        experiment,
        _predict(Decimal("0.2"), identity),
        review="reviewed",
    )
    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.UNDERDETERMINED_APPARATUS


@pytest.mark.parametrize(
    "quantity", (Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT)
)
@pytest.mark.parametrize(
    ("orifice_area", "clausing"),
    (
        (None, None),
        (None, Decimal("0.9")),
        (Decimal("3.14e-7"), None),
    ),
)
def test_kems_activity_with_unverified_regime_scores_in_flagged_stratum(
    quantity: Quantity,
    orifice_area: Decimal | None,
    clausing: Decimal | None,
) -> None:
    from simulator.battery.score import (
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
        flagged_stratum_payloads,
        flagged_stratum_rows,
        flagged_strata,
        headline_payloads,
        headline_rows,
    )

    identity = replace(
        F.activity_identity(formula="NaO0.5"),
        quantity=quantity,
    )
    experiment = F.kems_experiment(
        orifice_area=orifice_area,
        clausing=clausing,
        kn=None,
        calibrated=True,
    )
    reference = F.observation(
        "comparison-activity-coefficient-unverified-regime",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.FIGURE_ONLY,
    )

    gates = run_validity_gates(experiment, reference)
    assert gates.passed is False
    assert gates.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    context = _context(F.work(), experiment, reference, review="reviewed")
    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        comparison_ids={reference.observation_id},
        predict=lambda _engine, _reference, **_kwargs: _predict(
            Decimal("0.2"), identity
        ),
    )

    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.numeric.decision_band is None
    assert residual.score_eligible is False
    assert residual.refusal is None
    pressure_check = next(
        check
        for check in gates.checks
        if check.name == "in_cell_partial_pressure_sum"
    )
    geometry_check = next(
        check for check in gates.checks if check.name == "geometry_determinants"
    )
    apparatus_notices = [
        item
        for item in residual.notices
        if item.kind is NoticeKind.UNVERIFIED_APPARATUS
    ]
    pressure_notice = next(
        item
        for item in apparatus_notices
        if item.reason.startswith("apparatus_unverified:in_cell_partial_pressure_sum")
    )
    assert pressure_check.detail["reason"] in pressure_notice.reason
    assert "check_detail=" in pressure_notice.reason
    pressure_limit = pressure_check.detail["pressure_limit_Pa"]
    assert f"regime_limit={pressure_limit} Pa" in pressure_notice.reason
    assert pressure_notice.band == (
        f"free-molecular in-cell pressure sum <= {pressure_limit} Pa"
    )
    geometry_notice = next(
        item
        for item in apparatus_notices
        if item.reason.startswith("apparatus_unverified:geometry_determinants")
    )
    assert "check_detail=" in geometry_notice.reason
    for missing_fact in geometry_check.detail["missing"]:
        assert f'"{missing_fact}"' in geometry_notice.reason
    assert all(
        item.authority is Authority.EXTRAPOLATED for item in apparatus_notices
    )
    assert FLAGGED_STRATUM_UNVERIFIED_APPARATUS in flagged_strata(
        residual.notices
    )
    assert headline_rows(
        (residual,), context=context, engines=(Engine.INTERNAL_ANALYTICAL,)
    )[0]["n"] == 0
    assert {
        row["stratum"]: row["n"]
        for row in flagged_stratum_rows(
            (residual,), engines=(Engine.INTERNAL_ANALYTICAL,)
        )
    }[FLAGGED_STRATUM_UNVERIFIED_APPARATUS] == 1
    payload = residual_to_plain(residual)
    for tier in ("measured", "compilation"):
        assert headline_payloads(
            (payload,), (Engine.INTERNAL_ANALYTICAL,), tier=tier
        )[0]["n"] == 0
    assert {
        row["stratum"]: row["n"]
        for row in flagged_stratum_payloads(
            (payload,), (Engine.INTERNAL_ANALYTICAL,)
        )
    }[FLAGGED_STRATUM_UNVERIFIED_APPARATUS] == 1

    valueless = replace(
        reference,
        value=Value(
            kind=ValueKind.UNAVAILABLE, unavailable_reason="no printed value"
        ),
    )
    refused, _candidate = compile_residual(
        valueless,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, valueless, review="reviewed"),
        comparison_ids={valueless.observation_id},
        predict=lambda _engine, _reference, **_kwargs: _predict(
            Decimal("0.2"), identity
        ),
    )
    assert refused.status is ResidualStatus.REFUSED
    assert refused.numeric is None
    assert refused.refusal is not None
    assert refused.refusal.reason is RefusalReason.METRIC_DOMAIN


@pytest.mark.parametrize(
    ("orifice_area", "clausing", "invalid_field"),
    (
        (Decimal("-1"), None, "orifice_area_m2"),
        (None, Decimal("2"), "clausing_factor"),
    ),
)
@pytest.mark.parametrize(
    "quantity", (Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT)
)
def test_kems_activity_with_invalid_geometry_still_refuses(
    quantity: Quantity,
    orifice_area: Decimal | None,
    clausing: Decimal | None,
    invalid_field: str,
) -> None:
    identity = replace(F.activity_identity(formula="NaO0.5"), quantity=quantity)
    experiment = F.kems_experiment(
        orifice_area=orifice_area,
        clausing=clausing,
        kn=None,
        calibrated=True,
    )
    reference = F.observation(
        f"invalid-geometry-{quantity.value}-{invalid_field}",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.FIGURE_ONLY,
    )

    gates = run_validity_gates(experiment, reference)
    geometry_check = next(
        check for check in gates.checks if check.name == "geometry_determinants"
    )
    assert gates.passed is False
    assert gates.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    assert geometry_check.passed is False
    assert geometry_check.detail["invalid"] == [invalid_field]

    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        comparison_ids={reference.observation_id},
        predict=lambda _engine, _reference, **_kwargs: _predict(
            Decimal("0.2"), identity
        ),
    )

    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    assert not any(
        notice.kind is NoticeKind.UNVERIFIED_APPARATUS for notice in residual.notices
    )


def _kems_experiment_with_geometry_value(field: str, value: Value):
    experiment = F.kems_experiment(
        orifice_area=None,
        clausing=None,
        kn=None,
        calibrated=True,
    )
    geometry = replace(
        experiment.apparatus.geometry,
        **{field: F.located(value)},
    )
    return replace(
        experiment,
        apparatus=replace(experiment.apparatus, geometry=geometry),
    )


@pytest.mark.parametrize(
    ("field", "low", "high"),
    (
        ("orifice_area_m2", "-2", "-1"),
        ("orifice_diameter_m", "-2", "-1"),
        ("clausing_factor", "2", "3"),
    ),
)
@pytest.mark.parametrize(
    "quantity", (Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT)
)
def test_kems_activity_with_impossible_geometry_interval_still_refuses(
    quantity: Quantity, field: str, low: str, high: str
) -> None:
    identity = replace(F.activity_identity(formula="NaO0.5"), quantity=quantity)
    experiment = _kems_experiment_with_geometry_value(
        field,
        Value(
            ValueKind.INTERVAL,
            interval_low=Decimal(low),
            interval_high=Decimal(high),
        ),
    )
    reference = F.observation(
        f"impossible-geometry-interval-{quantity.value}-{field}",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.FIGURE_ONLY,
    )

    gates = run_validity_gates(experiment, reference)
    geometry_check = next(
        check for check in gates.checks if check.name == "geometry_determinants"
    )
    assert gates.passed is False
    assert gates.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    assert geometry_check.passed is False
    assert geometry_check.detail["invalid"] == [field]

    residual, _candidate = _compile(
        reference,
        experiment,
        _predict(Decimal("0.2"), identity),
        review="reviewed",
    )

    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    assert not any(
        notice.kind is NoticeKind.UNVERIFIED_APPARATUS for notice in residual.notices
    )


@pytest.mark.parametrize(
    ("field", "operator", "bound", "direction", "inclusivity"),
    (
        ("orifice_area_m2", "<=", "-1", None, None),
        ("orifice_diameter_m", "<=", "-1", None, None),
        ("clausing_factor", ">=", "2", None, None),
        ("clausing_factor", ">", "1", None, None),
        (
            "clausing_factor",
            None,
            "2",
            BoundDirection.LOWER,
            BoundInclusivity.INCLUDED,
        ),
        (
            "clausing_factor",
            None,
            "1",
            BoundDirection.LOWER,
            BoundInclusivity.EXCLUDED,
        ),
    ),
)
@pytest.mark.parametrize(
    "quantity", (Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT)
)
def test_kems_activity_with_impossible_geometry_bound_still_refuses(
    quantity: Quantity,
    field: str,
    operator: str | None,
    bound: str,
    direction: BoundDirection | None,
    inclusivity: BoundInclusivity | None,
) -> None:
    identity = replace(F.activity_identity(formula="NaO0.5"), quantity=quantity)
    value = Value(
        ValueKind.BOUND,
        bound_operator=operator,
        bound_value=Decimal(bound),
        bound_direction=direction,
        bound_inclusivity=inclusivity,
    )
    experiment = _kems_experiment_with_geometry_value(field, value)
    reference = F.observation(
        (
            f"impossible-geometry-bound-{quantity.value}-{field}-"
            f"{operator or inclusivity}"
        ),
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.FIGURE_ONLY,
    )

    gates = run_validity_gates(experiment, reference)
    geometry_check = next(
        check for check in gates.checks if check.name == "geometry_determinants"
    )
    assert gates.passed is False
    assert gates.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    assert geometry_check.passed is False
    assert geometry_check.detail["invalid"] == [field]

    residual, _candidate = _compile(
        reference,
        experiment,
        _predict(Decimal("0.2"), identity),
        review="reviewed",
    )
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    assert not any(
        notice.kind is NoticeKind.UNVERIFIED_APPARATUS for notice in residual.notices
    )


@pytest.mark.parametrize(
    ("field", "value"),
    (
        (
            "orifice_area_m2",
            Value(
                ValueKind.INTERVAL,
                interval_low=Decimal("-1"),
                interval_high=Decimal("2"),
            ),
        ),
        (
            "orifice_diameter_m",
            Value(
                ValueKind.INTERVAL,
                interval_low=Decimal("-1"),
                interval_high=Decimal("2"),
            ),
        ),
        (
            "clausing_factor",
            Value(
                ValueKind.INTERVAL,
                interval_low=Decimal("0.5"),
                interval_high=Decimal("1.2"),
            ),
        ),
        (
            "orifice_area_m2",
            Value(ValueKind.BOUND, bound_operator=">=", bound_value=Decimal("-1")),
        ),
        (
            "orifice_area_m2",
            Value(ValueKind.BOUND, bound_operator="<=", bound_value=Decimal("1")),
        ),
        (
            "orifice_diameter_m",
            Value(ValueKind.BOUND, bound_operator=">=", bound_value=Decimal("-1")),
        ),
        (
            "orifice_diameter_m",
            Value(ValueKind.BOUND, bound_operator="<=", bound_value=Decimal("1")),
        ),
        (
            "clausing_factor",
            Value(ValueKind.BOUND, bound_operator=">=", bound_value=Decimal("1")),
        ),
        (
            "clausing_factor",
            Value(
                ValueKind.BOUND,
                bound_value=Decimal("1"),
                bound_direction=BoundDirection.LOWER,
                bound_inclusivity=BoundInclusivity.UNKNOWN,
            ),
        ),
    ),
)
@pytest.mark.parametrize(
    "quantity", (Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT)
)
def test_kems_activity_with_possible_geometry_ranges_stays_flagged(
    quantity: Quantity, field: str, value: Value
) -> None:
    identity = replace(F.activity_identity(formula="NaO0.5"), quantity=quantity)
    experiment = _kems_experiment_with_geometry_value(field, value)
    reference = F.observation(
        f"possible-geometry-range-{quantity.value}-{field}",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.FIGURE_ONLY,
    )

    gates = run_validity_gates(experiment, reference)
    geometry_check = next(
        check for check in gates.checks if check.name == "geometry_determinants"
    )
    assert gates.passed is False
    assert gates.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    assert geometry_check.passed is False
    assert "invalid" not in geometry_check.detail

    residual, _candidate = _compile(
        reference,
        experiment,
        _predict(Decimal("0.2"), identity),
        review="reviewed",
    )
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.numeric.decision_band is None
    assert residual.score_eligible is False
    assert residual.refusal is None
    assert any(
        notice.kind is NoticeKind.UNVERIFIED_APPARATUS for notice in residual.notices
    )


@pytest.mark.parametrize(
    "quantity", (Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT)
)
def test_uncalibrated_kems_activity_preserves_calibration_stratum(
    quantity: Quantity,
) -> None:
    '''d-460: "Refusal is only for rows no engine can call. Any other unknown
    (method, pressure, phase, apparatus knob, regime, basis, reference state,
    source relation, alpha) takes a stated default with a typed flag in the
    flagged tier; never silent, no default written into an extract."'''

    from simulator.battery.score import (
        FLAGGED_STRATUM_CALIBRATION_NOT_GROUNDED,
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
        flagged_strata,
    )

    identity = replace(
        F.activity_identity(formula="NaO0.5"), quantity=quantity
    )
    experiment = F.kems_experiment(
        orifice_area=None, clausing=None, kn=Decimal("20"), calibrated=False
    )
    reference = replace(
        F.observation(
            "uncalibrated-comparison-activity",
            experiment.experiment_id,
            identity,
            Decimal("0.2"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="stolyarova-1996-cao-alumina-silica-kems",
        ),
        provenance=_comparison_activity_provenance(
            "same_effective_setup_assumed"
        ),
    )
    gates = run_validity_gates(experiment, reference)
    if quantity is Quantity.ACTIVITY_COEFFICIENT:
        assert gates.passed is False
        assert gates.reason is RefusalReason.UNDERDETERMINED_APPARATUS
        calibration_check = next(
            check for check in gates.checks if check.name == "kems_calibration"
        )
        assert calibration_check.passed is False
        assert calibration_check.detail["flag"] == "calibration_not_grounded"
        residual, _ = _compile(
            reference,
            experiment,
            _predict(Decimal("0.2"), identity),
            review="reviewed",
        )
        assert residual.status is ResidualStatus.NO_BAND
        assert residual.numeric is not None
        assert residual.score_eligible is False
        calibration_notice = next(
            notice
            for notice in residual.notices
            if notice.reason.startswith("calibration_not_grounded:")
        )
        assert calibration_notice.reason.startswith(
            "calibration_not_grounded: original_reason="
        )
        assert (
            "KEMS activity requires a recorded calibration"
            in calibration_notice.reason
        )
        assert "check_detail=" in calibration_notice.reason
        assert "authority=extrapolated" in calibration_notice.reason
        assert (
            "default=engine-native input path on the unchanged row"
            in calibration_notice.reason
        )
        assert calibration_notice.authority is Authority.EXTRAPOLATED
        apparatus_notice = next(
            notice
            for notice in residual.notices
            if notice.reason.startswith("apparatus_unverified:geometry_determinants")
        )
        assert "original_reason=underdetermined_apparatus" in apparatus_notice.reason
        assert '"calibration"' in apparatus_notice.reason
        assert '"orifice_area_m2"' in apparatus_notice.reason
        assert "default=engine-native input path on the unchanged row" in apparatus_notice.reason
        assert flagged_strata(residual.notices) == (
            FLAGGED_STRATUM_CALIBRATION_NOT_GROUNDED,
            FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
        )
        context = _context(F.work(), experiment, reference, review="reviewed")
        _assert_flagged_residual_is_excluded_from_measured_headline(
            residual, context, Engine.INTERNAL_ANALYTICAL
        )
        return

    calibration_check = next(
        check for check in gates.checks if check.name == "kems_calibration"
    )
    assert gates.passed
    assert calibration_check.passed
    assert calibration_check.detail["flag"] == "calibration_not_grounded"

    residual, _ = _compile(
        reference,
        experiment,
        _predict(Decimal("0.2"), identity),
        review="reviewed",
    )
    assert residual.status is not ResidualStatus.REFUSED
    assert residual.numeric is not None
    assert residual.score_eligible is False
    notice = next(
        notice
        for notice in residual.notices
        if notice.kind is NoticeKind.UNVERIFIED_APPARATUS
    )
    assert notice.reason.startswith(
        "calibration_not_grounded: original_reason=No calibration entry has been "
        "recorded yet."
    )
    assert "KEMS activity requires a recorded calibration" in notice.reason
    assert "check_detail=" in notice.reason
    assert "authority=extrapolated" in notice.reason
    assert "default=engine-native input path on the unchanged row" in notice.reason
    assert notice.authority is Authority.EXTRAPOLATED
    assert flagged_strata(residual.notices) == (
        FLAGGED_STRATUM_CALIBRATION_NOT_GROUNDED,
    )


@pytest.mark.parametrize(
    ("reason", "calibrated", "stratum"),
    (
        (
            "calibration_not_grounded: test has no calibration",
            False,
            "calibration-not-grounded",
        ),
        ("method_unknown: test method is missing", True, "unverified-apparatus"),
        (
            "apparatus_unverified: geometry is missing",
            True,
            "unverified-apparatus",
        ),
    ),
)
def test_ruled_unverified_apparatus_band_is_flagged_and_out_of_all_headlines(
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    calibrated: bool,
    stratum: str,
) -> None:
    import simulator.battery.score as score_module
    from simulator.battery.score import flagged_strata, flagged_stratum_rows, headline_rows

    experiment = F.kems_experiment(calibrated=calibrated)
    flagged_notice = Notice(
        kind=NoticeKind.UNVERIFIED_APPARATUS,
        affected_quantities=(Quantity.P_PARTIAL,),
        reason=reason,
        origin="ruled-uapp-band",
    )
    reference = replace(
        _uncalibrated_kems_partial_row(
            experiment, "ruled-uapp-band", Decimal("1")
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="± 0.01 Pa",
        ),
    )
    context = _context(F.work(), experiment, reference, review="reviewed")
    prediction = replace(
        _partial_prediction(Engine.INTERNAL_ANALYTICAL, reference),
        value=Decimal("1.015"),
    )
    if not reason.startswith("calibration_not_grounded:"):
        monkeypatch.setattr(
            score_module,
            "_flagged_stratum_notices",
            lambda *_args, **_kwargs: (flagged_notice,),
        )

    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        comparison_ids={reference.observation_id},
        prediction=prediction,
    )

    def assert_preserved_row(row):
        assert row.status is ResidualStatus.MATCH
        assert row.numeric is not None
        assert row.numeric.decision_band is not None
        assert flagged_strata(row.notices) == (stratum,)

    assert_preserved_row(residual)
    assert residual not in score_module._measured_residuals([residual], context)
    assert {
        row["stratum"]: row["n"]
        for row in flagged_stratum_rows(
            (residual,), engines=(Engine.INTERNAL_ANALYTICAL,)
        )
    } == {stratum: 1}

    def headline_n(tier, headline_context):
        return next(
            row["n"]
            for row in headline_rows(
                (residual,),
                context=headline_context,
                tier=tier,
                engines=(Engine.INTERNAL_ANALYTICAL,),
            )
            if row["rail"] == residual.rail.value
        )

    compilation_context = replace(
        context,
        origins={reference.observation_id: "compilations-test/ruled-uapp.yaml"},
    )
    assert headline_n("measured", context) == 0
    assert headline_n("compilation", compilation_context) == 0
    assert headline_n("all_numeric", context) == 0

    # Mutation probe: deleting d-055/d-488 preservation voids the printed band.
    with monkeypatch.context() as mutation:
        mutation.setattr(
            score_module,
            "_is_band_preserved_unverified_apparatus_notice",
            lambda _notice: False,
        )
        mutated, _candidate = compile_residual(
            reference,
            Engine.INTERNAL_ANALYTICAL,
            context=context,
            comparison_ids={reference.observation_id},
            prediction=prediction,
        )
        with pytest.raises(AssertionError):
            assert_preserved_row(mutated)

    # Mutation probe: losing the flagged class admits a preserved row to the
    # measured and compilation headlines.
    with monkeypatch.context() as mutation:
        mutation.setattr(
            score_module,
            "_classify_flagged_notice_facts",
            # Mirror the real keyword-only signature exactly (no **kwargs), so a
            # future classifier input fails this probe loudly instead of being
            # swallowed. The flag's own effect on the strata is pinned by
            # test_janaf_conversion_sigma_confidence_flag_reaches_scored_rows.
            lambda _notices, *, conversion_sigma_confidence_unstated=None: (),
        )
        with pytest.raises(AssertionError):
            assert headline_n("measured", context) == 0
        with pytest.raises(AssertionError):
            assert headline_n("compilation", compilation_context) == 0

    # Mutation probe: the all-numeric headline has the same flagged holdout.
    with monkeypatch.context() as mutation:
        mutation.setattr(
            score_module,
            "_has_band_preserved_unverified_apparatus_flag",
            lambda _notices: False,
        )
        with pytest.raises(AssertionError):
            assert headline_n("all_numeric", context) == 0


@pytest.mark.parametrize(
    ("kind", "reason"),
    (
        (
            NoticeKind.SOURCE_DISAGREEMENT,
            "sources disagree on the partial pressure",
        ),
        (
            NoticeKind.COMPOSITION_FROM_SAMPLE_CATALOG,
            "composition_from_sample_catalog: test source",
        ),
    ),
)
def test_unruled_band_gating_notice_still_voids_preserved_apparatus_band(
    monkeypatch: pytest.MonkeyPatch,
    kind: NoticeKind,
    reason: str,
) -> None:
    import simulator.battery.score as score_module
    from simulator.battery.score import (
        FLAGGED_STRATUM_CATALOGUE_COMPOSITION,
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
        flagged_strata,
    )

    experiment = F.kems_experiment(kn=Decimal("20"), calibrated=True)
    reference = replace(
        _uncalibrated_kems_partial_row(
            experiment, "unruled-kems-apparatus", Decimal("1")
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="± 0.01 Pa",
        ),
    )
    preserved_notice = Notice(
        kind=NoticeKind.UNVERIFIED_APPARATUS,
        affected_quantities=(Quantity.P_PARTIAL,),
        reason="apparatus_unverified:geometry is not verified",
        origin="unruled-kems-apparatus",
    )
    voiding_notice = Notice(
        kind=kind,
        affected_quantities=(Quantity.P_PARTIAL,),
        reason=reason,
        origin="unruled-kems-apparatus",
    )
    monkeypatch.setattr(
        score_module,
        "_flagged_stratum_notices",
        lambda *_args, **_kwargs: (preserved_notice, voiding_notice),
    )
    residual, _candidate = _compile(
        reference,
        experiment,
        replace(
            _partial_prediction(Engine.INTERNAL_ANALYTICAL, reference),
            value=Decimal("1.015"),
        ),
        review="reviewed",
    )

    assert residual.status is ResidualStatus.NO_BAND
    assert residual.refusal is None
    assert residual.numeric is not None
    assert residual.numeric.decision_band is None
    expected_strata = (FLAGGED_STRATUM_UNVERIFIED_APPARATUS,)
    if kind is NoticeKind.COMPOSITION_FROM_SAMPLE_CATALOG:
        expected_strata += (FLAGGED_STRATUM_CATALOGUE_COMPOSITION,)
    assert flagged_strata(residual.notices) == expected_strata
    assert any(
        notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        and notice.reason.startswith("apparatus_unverified:")
        for notice in residual.notices
    )

    # Mutation probe: removing the unruled kind restores the d-488 verdict.
    with monkeypatch.context() as mutation:
        mutation.setattr(
            score_module,
            "_flagged_stratum_notices",
            lambda *_args, **_kwargs: (preserved_notice,),
        )
        preserved, _candidate = _compile(
            reference,
            experiment,
            replace(
                _partial_prediction(Engine.INTERNAL_ANALYTICAL, reference),
                value=Decimal("1.015"),
            ),
            review="reviewed",
        )
        assert preserved.status is ResidualStatus.MATCH
        assert preserved.numeric is not None
        assert preserved.numeric.decision_band is not None


@pytest.mark.parametrize(
    "quantity", (Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT)
)
def test_kems_activity_pressure_sum_over_limit_scores_flagged(
    quantity: Quantity,
) -> None:
    identity = replace(
        F.activity_identity(formula="NaO0.5"), quantity=quantity
    )
    experiment = F.kems_experiment(
        orifice_area=None, clausing=None, kn=None, calibrated=False
    )
    activity = F.observation(
        "uncalibrated-over-limit-activity",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="stolyarova-1996-cao-alumina-silica-kems",
    )
    activity = replace(
        activity,
        provenance=_comparison_activity_provenance(
            "same_effective_setup_assumed"
        ),
    )
    partial_identity = replace(
        _partial_identity(),
        temperature_K=identity.temperature_K,
        fO2_Pa=identity.fO2_Pa,
        total_pressure_Pa=identity.total_pressure_Pa,
        composition=identity.composition,
    )
    sodium = F.observation(
        "over-limit-Na-pressure",
        experiment.experiment_id,
        partial_identity,
        Decimal("6"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="stolyarova-1996-cao-alumina-silica-kems",
    )
    silicon = F.observation(
        "over-limit-Si-pressure",
        experiment.experiment_id,
        replace(partial_identity, species=Species("Si", Phase.G)),
        Decimal("5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="stolyarova-1996-cao-alumina-silica-kems",
    )
    gates = run_validity_gates(
        experiment,
        activity,
        point_observations=(activity, sodium, silicon),
    )
    assert gates.passed is False
    assert gates.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    pressure_check = next(
        check for check in gates.checks if check.name == "in_cell_partial_pressure_sum"
    )
    assert pressure_check.passed is False
    assert pressure_check.detail["printed_partial_pressure_sum_Pa"] == "11"
    assert pressure_check.detail["pressure_limit_Pa"] == "10"

    context = _context(
        F.work(), experiment, activity, sodium, silicon, review="reviewed"
    )
    residual, _ = compile_residual(
        activity,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        comparison_ids={activity.observation_id, sodium.observation_id, silicon.observation_id},
        predict=lambda _engine, _reference, **_kwargs: _predict(
            Decimal("0.2"), identity
        ),
        point_observations=(activity, sodium, silicon),
    )
    # The gate above still records the over-limit cell. d-460 scores it
    # with the regime flag; the free-molecular ceiling is not a reason the
    # engine cannot be called.
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.score_eligible is False
    assert residual.refusal is None
    _assert_in_cell_regime_flag(
        residual, token="in_cell_pressure_sum_Pa=11", over_limit=True
    )


def test_d274_incomplete_printed_pressure_lower_bound_over_limit_scores_flagged() -> None:
    composition = Composition(
        basis="ordered_complete_mole_inventory",
        components=(
            ("Na2O", Decimal("0.25")),
            ("SiO2", Decimal("0.25")),
            ("Al2O3", Decimal("0.5")),
        ),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    identity = F.activity_identity(composition=composition)
    experiment = F.kems_experiment(
        orifice_area=None, clausing=None, kn=None, calibrated=False
    )
    activity = F.observation(
        "d274-incomplete-over-limit-activity",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="stolyarova-1996-cao-alumina-silica-kems",
    )
    activity = replace(
        activity,
        provenance=_comparison_activity_provenance("same_effective_setup_assumed"),
    )
    partial_identity = replace(
        _partial_identity(),
        temperature_K=identity.temperature_K,
        fO2_Pa=identity.fO2_Pa,
        total_pressure_Pa=identity.total_pressure_Pa,
        composition=State.of(composition),
    )
    sodium = F.observation(
        "d274-incomplete-over-limit-Na",
        experiment.experiment_id,
        partial_identity,
        Decimal("6"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="stolyarova-1996-cao-alumina-silica-kems",
    )
    silicon = F.observation(
        "d274-incomplete-over-limit-Si",
        experiment.experiment_id,
        replace(partial_identity, species=Species("Si", Phase.G)),
        Decimal("5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="stolyarova-1996-cao-alumina-silica-kems",
    )
    point_observations = (activity, sodium, silicon)
    gates = run_validity_gates(
        experiment, activity, point_observations=point_observations
    )
    pressure_check = next(
        check for check in gates.checks if check.name == "in_cell_partial_pressure_sum"
    )
    assert pressure_check.passed is False
    assert pressure_check.detail["reason"] == (
        "incomplete printed species coverage; pressure sum is only a lower bound"
    )
    assert pressure_check.detail["missing_species"] == ["Al"]
    assert pressure_check.detail["printed_partial_pressure_lower_bound_Pa"] == "11"
    assert pressure_check.detail["printed_partial_pressure_sum_Pa"] == "11"
    assert pressure_check.detail["pressure_limit_Pa"] == "10"

    context = _context(
        F.work(), experiment, *point_observations, review="reviewed"
    )
    residual, _ = compile_residual(
        activity,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        comparison_ids={row.observation_id for row in point_observations},
        predict=lambda _engine, _reference, **_kwargs: _predict(
            Decimal("0.2"), identity
        ),
        point_observations=point_observations,
    )
    # A lower bound already over the ceiling proves the regime. d-460 flags
    # that comparison and still reports the residual.
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.score_eligible is False
    assert residual.refusal is None
    _assert_in_cell_regime_flag(
        residual,
        token="in_cell_pressure_lower_bound_Pa=11",
        over_limit=True,
    )


@pytest.mark.parametrize(
    "composition_source", ("absent_point_conditions", "loader_unknown_alias")
)
def test_d274_own_pressure_over_limit_flags_regime_and_refuses_unknown_composition(
    composition_source: str,
) -> None:
    experiment = F.kems_experiment(
        f"d274-{composition_source}-own-pressure",
        orifice_area=None,
        clausing=None,
        kn=None,
        calibrated=False,
    )
    if composition_source == "absent_point_conditions":
        identity = replace(
            _partial_identity(),
            composition=State.unknown("run composition not reported"),
        )
        malformed_composition_alias = None
    else:
        from simulator.battery.migrate import _composition_located_from_plain

        identity = replace(_partial_identity(), composition=None)
        malformed_composition_alias = _composition_located_from_plain(
            {"state": {"tag": "invalid"}}
        )
    pressure = F.observation(
        f"d274-{composition_source}-11-Pa-pressure",
        experiment.experiment_id,
        identity,
        Decimal("11"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="stolyarova-1996-cao-alumina-silica-kems",
    )
    if composition_source == "absent_point_conditions":
        pressure = replace(pressure, point_conditions=None)
    else:
        pressure = replace(
            pressure,
            point_conditions={
                "composition": malformed_composition_alias
            },
        )

    point_observations = (pressure,)
    gates = run_validity_gates(
        experiment, pressure, point_observations=point_observations
    )
    pressure_check = next(
        check for check in gates.checks if check.name == "in_cell_partial_pressure_sum"
    )
    assert gates.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    assert pressure_check.passed is False
    assert pressure_check.detail["printed_partial_pressure_lower_bound_Pa"] == "11"
    assert pressure_check.detail["printed_partial_pressure_sum_Pa"] == "11"
    assert pressure_check.detail["pressure_limit_Pa"] == "10"
    if composition_source == "absent_point_conditions":
        assert pressure_check.detail["reason"] == (
            "same-point temperature/point_conditions are incomplete"
        )
    else:
        assert pressure_check.detail["reason"] == (
            "composition is unknown; printed species coverage cannot be established"
        )
        assert malformed_composition_alias is not None
        assert pressure_check.detail["composition_scope_details"] == [
            malformed_composition_alias.state.reason
        ]

    context = _context(F.work(), experiment, pressure, review="reviewed")
    residual, _ = compile_residual(
        pressure,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        comparison_ids={pressure.observation_id},
        predict=lambda _engine, _reference, **_kwargs: _predict(
            Decimal("0.2"), identity
        ),
        point_observations=point_observations,
    )
    # The copied over-limit bound is a regime flag. Unknown composition is
    # still a missing identity input, so the residual stays refused and
    # carries the flag.
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_UNKNOWN
    assert residual.refusal.detail["fields"] == ["composition"]
    _assert_in_cell_regime_flag(
        residual,
        token="in_cell_pressure_lower_bound_Pa=11",
        over_limit=True,
    )


@pytest.mark.parametrize(
    "conditions_case", ("absent", "incomplete", "unknown", "complete")
)
@pytest.mark.parametrize("composition_case", ("unknown_alias", "unary", "multi"))
@pytest.mark.parametrize("pressure_text", ("0.4", "11"))
def test_d274_coverage_never_uses_the_scored_row_exemption(
    conditions_case: str,
    composition_case: str,
    pressure_text: str,
) -> None:
    experiment = F.kems_experiment(
        f"d274-{conditions_case}-{composition_case}-{pressure_text}",
        orifice_area=None,
        clausing=None,
        kn=None,
        calibrated=False,
    )
    composition_value = (
        Composition(
            basis="ordered_complete_mole_inventory",
            components=(("SiO2", Decimal("1")),),
            amount_basis=AmountBasis.MOLE_FRACTION,
        )
        if composition_case == "unary"
        else Composition(
            basis="ordered_complete_mole_inventory",
            components=(("SiO2", Decimal("0.5")), ("Al2O3", Decimal("0.5"))),
            amount_basis=AmountBasis.MOLE_FRACTION,
        )
        if composition_case == "multi"
        else None
    )
    composition_state = (
        State.of(composition_value)
        if composition_value is not None
        else State.unknown("run composition not published")
    )
    temperature_state = (
        State.unknown("temperature not published")
        if conditions_case == "incomplete"
        else State.of(Decimal("1500"))
    )
    fO2_state = (
        State.unknown("not published")
        if conditions_case == "unknown"
        else State.of(Decimal("1e-8"))
    )
    point_conditions: Mapping[str, Located] | None
    if conditions_case == "absent":
        point_conditions = None
    elif conditions_case == "incomplete":
        point_conditions = {
            "composition": (
                Located(composition_state, locator=F.loc())
                if composition_case == "unknown_alias"
                else F.located(composition_value)
            )
        }
    else:
        composition_condition = (
            Located(composition_state, locator=F.loc())
            if composition_case == "unknown_alias"
            else F.located(composition_value)
        )
        oxygen_condition = (
            Located(fO2_state, locator=F.loc())
            if fO2_state.is_unknown
            else F.located(fO2_state.value)
        )
        point_conditions = {
            "temperature_K": F.located(Decimal("1500")),
            "composition": composition_condition,
            "fO2_Pa": oxygen_condition,
        }
    pressure = _d274_sio_pressure_observation(
        experiment,
        f"d274-{conditions_case}-{composition_case}-{pressure_text}-SiO",
        Decimal(pressure_text),
        composition=composition_state,
        temperature=temperature_state,
        fO2=fO2_state,
        point_conditions=point_conditions,
    )

    pressure_sum, detail = validity_mod._printed_in_cell_pressure_sum(
        experiment, pressure, (pressure,)
    )
    base_coverage_eligible = (
        validity_mod._point_temperature(pressure) is not None
        and bool(pressure.point_conditions)
        and validity_mod._same_point_conditions(pressure, pressure)
    )
    assert pressure_sum is None or base_coverage_eligible
    if conditions_case != "complete" or composition_case != "unary":
        assert pressure_sum is None
        assert detail["printed_partial_pressure_lower_bound_Pa"] == pressure_text
    else:
        assert pressure_sum == Decimal(pressure_text)
        assert detail["printed_partial_pressure_sum_Pa"] == pressure_text


@pytest.mark.parametrize("pressure_text", ("0.4", "11"))
def test_d274_unknown_point_condition_flags_regime_and_refuses_unknown_fo2(
    pressure_text: str,
) -> None:
    experiment = F.kems_experiment(
        f"d274-unknown-fo2-{pressure_text}",
        orifice_area=None,
        clausing=None,
        kn=None,
        calibrated=False,
    )
    composition = Composition(
        basis="ordered_complete_mole_inventory",
        components=(("SiO2", Decimal("1")),),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    conditions = {
        "temperature_K": F.located(Decimal("1500")),
        "composition": F.located(composition),
        "fO2_Pa": Located(State.unknown("not published"), locator=F.loc()),
    }
    pressure = _d274_sio_pressure_observation(
        experiment,
        f"d274-unknown-fo2-{pressure_text}-SiO",
        Decimal(pressure_text),
        composition=State.of(composition),
        temperature=State.of(Decimal("1500")),
        fO2=State.unknown("not published"),
        point_conditions=conditions,
    )
    point_observations = (pressure,)
    gates = run_validity_gates(
        experiment, pressure, point_observations=point_observations
    )
    pressure_check = next(
        check
        for check in gates.checks
        if check.name == "in_cell_partial_pressure_sum"
    )
    assert pressure_check.passed is False
    assert pressure_check.detail["reason"] == (
        "incomplete printed species coverage; pressure sum is only a lower bound"
    )
    assert pressure_check.detail["missing_species"] == ["Si"]
    assert (
        pressure_check.detail["printed_partial_pressure_lower_bound_Pa"]
        == pressure_text
    )
    assert pressure_check.detail["pressure_limit_Pa"] == "10"
    if Decimal(pressure_text) > Decimal("10"):
        assert pressure_check.detail["printed_partial_pressure_sum_Pa"] == pressure_text
    else:
        # The scored row's own pressure is a lower bound only. Unknown fO2
        # fails the same-point check, so coverage is not established.
        assert "printed_partial_pressure_sum_Pa" not in pressure_check.detail

    residual, _ = compile_residual(
        pressure,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, pressure, review="reviewed"),
        comparison_ids={pressure.observation_id},
        predict=lambda _engine, _reference, **_kwargs: _predict(
            Decimal("0.2"), pressure.identity
        ),
        point_observations=point_observations,
    )
    # Unknown fO2 is a missing identity input on both sides of the limit.
    # The in-cell check is a flag on that refusal. Neither side claims a
    # direction for the measured-pressure bias.
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_UNKNOWN
    assert residual.refusal.detail["fields"] == ["fO2_Pa"]
    _assert_in_cell_regime_flag(
        residual,
        token=f"in_cell_pressure_lower_bound_Pa={pressure_text}",
        over_limit=Decimal(pressure_text) > Decimal("10"),
    )


@pytest.mark.parametrize(
    "composition_source", ("proxy", "sample_only", "malformed_own")
)
def test_d274_over_limit_pressure_flags_regime_without_run_composition(
    composition_source: str,
) -> None:
    composition = Composition(
        basis="ordered_complete_mole_inventory",
        components=(("Na2O", Decimal("1")),),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    experiment = F.kems_experiment(
        f"d274-{composition_source}-over-limit-pressure",
        orifice_area=None,
        clausing=None,
        kn=None,
        calibrated=False,
    )
    identity = _partial_identity()
    if composition_source == "proxy":
        identity = replace(
            identity,
            composition=State.of(
                replace(composition, proxy_flag=INITIAL_CHARGE_ONLY_PROXY_FLAG)
            ),
        )
    else:
        if composition_source == "sample_only":
            identity = replace(
                identity,
                composition=State.unknown("run composition not reported"),
            )
            experiment = replace(
                experiment,
                sample=replace(
                    experiment.sample,
                    initial_composition=F.located(composition),
                ),
            )
        else:
            identity = replace(
                identity,
                composition=State.of(_raw_composition((("Na2O", "tr"),))),
            )
    pressure = F.observation(
        f"d274-{composition_source}-11-Pa-pressure",
        experiment.experiment_id,
        identity,
        Decimal("11"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="stolyarova-1996-cao-alumina-silica-kems",
    )
    point_observations = (pressure,)
    gates = run_validity_gates(
        experiment, pressure, point_observations=point_observations
    )
    pressure_check = next(
        check for check in gates.checks if check.name == "in_cell_partial_pressure_sum"
    )
    assert gates.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    assert pressure_check.passed is False
    assert pressure_check.detail["printed_partial_pressure_lower_bound_Pa"] == "11"
    assert pressure_check.detail["printed_partial_pressure_sum_Pa"] == "11"
    assert pressure_check.detail["pressure_limit_Pa"] == "10"
    assert "required_dominant_species" not in pressure_check.detail
    assert pressure_check.detail["reason"] == (
        "composition is unknown; printed species coverage cannot be established"
    )
    if composition_source == "malformed_own":
        assert pressure_check.detail["composition_scope_details"] == [
            "composition component amount is not a decimal"
        ]
        assert "skipped_composition_candidates" not in pressure_check.detail

    context = _context(F.work(), experiment, pressure, review="reviewed")
    residual, _ = compile_residual(
        pressure,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        comparison_ids={pressure.observation_id},
        predict=lambda _engine, _reference, **_kwargs: _predict(
            Decimal("0.2"), identity
        ),
        point_observations=point_observations,
    )
    # The over-limit bound is flagged on every row. A sample-catalog
    # composition that never reaches the identity stays unknown. A proxy
    # charge and a malformed amount compare equal on components, so those
    # two rows score in the flagged tier.
    _assert_in_cell_regime_flag(
        residual,
        token="in_cell_pressure_lower_bound_Pa=11",
        over_limit=True,
    )
    if composition_source == "sample_only":
        assert residual.status is ResidualStatus.REFUSED
        assert residual.numeric is None
        assert residual.refusal is not None
        assert residual.refusal.reason is RefusalReason.IDENTITY_UNKNOWN
        assert residual.refusal.detail["fields"] == ["composition"]
    else:
        assert residual.status is ResidualStatus.NO_BAND
        assert residual.numeric is not None
        assert residual.score_eligible is False
        assert residual.refusal is None


@pytest.mark.parametrize("incomplete_coverage", (False, True))
def test_d274_uncalibrated_partial_pressure_over_limit_scores_flagged(
    incomplete_coverage: bool,
) -> None:
    components = (
        (("NaO0.5", Decimal("0.5")), ("SiO2", Decimal("0.5")))
        if incomplete_coverage
        else (("NaO0.5", Decimal("1")),)
    )
    composition = Composition(
        basis="ordered_complete_mole_inventory",
        components=components,
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    identity = replace(
        _partial_identity(), composition=State.of(composition)
    )
    experiment = F.kems_experiment(
        orifice_area=None, clausing=None, kn=None, calibrated=False
    )
    reference = F.observation(
        f"d274-uncalibrated-over-limit-partial-{incomplete_coverage}",
        experiment.experiment_id,
        identity,
        Decimal("11"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="stolyarova-1996-cao-alumina-silica-kems",
    )
    gates = run_validity_gates(
        experiment, reference, point_observations=(reference,)
    )
    pressure_check = next(
        check for check in gates.checks if check.name == "in_cell_partial_pressure_sum"
    )
    assert gates.passed is False
    assert pressure_check.passed is False
    assert pressure_check.detail["pressure_limit_Pa"] == "10"
    assert pressure_check.detail[
        "printed_partial_pressure_lower_bound_Pa"
        if incomplete_coverage
        else "printed_partial_pressure_sum_Pa"
    ] == "11"

    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        comparison_ids={reference.observation_id},
        predict=_partial_prediction,
        point_observations=(reference,),
    )
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.score_eligible is False
    assert residual.refusal is None
    _assert_in_cell_regime_flag(
        residual,
        token=(
            "in_cell_pressure_lower_bound_Pa=11"
            if incomplete_coverage
            else "in_cell_pressure_sum_Pa=11"
        ),
        over_limit=True,
    )


def test_d274_uncalibrated_kems_psat_missing_sum_scores_with_calibration_flag() -> None:
    experiment = F.kems_experiment(kn=None, calibrated=False)
    reference = F.observation(
        "d274-uncalibrated-psat-without-sum",
        experiment.experiment_id,
        F.psat_identity("Na"),
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="kems-uncalibrated-psat",
    )
    reference = replace(
        reference,
        evidence=replace(
            reference.evidence,
            original_method_class="measured_direct",
        ),
    )
    gates = run_validity_gates(experiment, reference)
    calibration_check = next(
        check for check in gates.checks if check.name == "kems_calibration"
    )
    assert calibration_check.passed is False
    assert calibration_check.detail["reason"] == (
        "KEMS pressure requires a recorded calibration"
    )
    assert gates.passed is False
    assert gates.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED

    context = _context(F.work(), experiment, reference, review="reviewed")
    residual, _ = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        prediction=_partial_prediction(Engine.INTERNAL_ANALYTICAL, reference),
    )
    # The missing sum and the ungrounded P_SAT calibration are both
    # unverified apparatus. Neither is a reason the engine cannot be called.
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.score_eligible is False
    assert residual.refusal is None
    _assert_in_cell_regime_flag(
        residual,
        token="in_cell_pressure_sum=unavailable",
        over_limit=False,
    )
    assert any(
        notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        and notice.reason.startswith("calibration_not_grounded:")
        for notice in residual.notices
    )


def test_unverified_kems_value_scores_flagged_without_printed_in_cell_pressures() -> None:
    experiment = F.kems_experiment(calibrated=True, kn=None)
    experiment = replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=Located(State.unknown("not printed")),
        ),
    )
    identity = replace(
        _partial_identity(),
        total_pressure_Pa=State.of(Decimal("1e-6")),
    )
    reference = F.observation(
        "unverified-pressure",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="ferguson-2004-iron-vapor-pressure",
    )
    reference = replace(
        reference,
        evidence=replace(
            reference.evidence,
            original_method_class="measured_direct",
        ),
    )
    gates = run_validity_gates(experiment, reference)
    pressure_check = next(
        check for check in gates.checks if check.name == "in_cell_partial_pressure_sum"
    )
    assert pressure_check.passed is False
    prediction = _partial_prediction(Engine.INTERNAL_ANALYTICAL, reference)
    context = _context(F.work(), experiment, reference, review="reviewed")
    residual, _ = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        prediction=prediction,
    )
    # d-274 scores an uncomputable printed sum with an apparatus notice.
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.score_eligible is False
    assert residual.refusal is None
    notice = next(
        notice
        for notice in residual.notices
        if notice.kind is NoticeKind.UNVERIFIED_APPARATUS
    )
    assert (
        "original_reason=incomplete printed species coverage; pressure sum is only a lower bound"
        in notice.reason
    )
    assert notice.reason.count("original_reason=") == 1
    assert "regime unverified" in notice.reason
    assert (
        "in_cell_pressure_lower_bound_Pa="
        + pressure_check.detail["printed_partial_pressure_lower_bound_Pa"]
        in notice.reason
    )
    assert _NO_CLAIMED_BIAS in notice.reason
    assert "authority=extrapolated" in notice.reason
    pressure_limit = pressure_check.detail["pressure_limit_Pa"]
    assert (
        "; authority=extrapolated; default=engine-native input path on the unchanged row; "
        "flag=regime_unverified: source claims molecular-flow Knudsen effusion; "
        "regime_default=authors' molecular-flow Knudsen claim; "
        f"regime_limit={pressure_limit} Pa"
    ) in notice.reason
    assert notice.authority is Authority.EXTRAPOLATED
    assert notice.band == (
        f"free-molecular in-cell pressure sum <= {pressure_limit} Pa"
    )

    from simulator.battery.score import (
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
        flagged_stratum_rows,
        headline_rows,
    )

    assert headline_rows(
        (residual,), context=context, engines=(Engine.INTERNAL_ANALYTICAL,)
    )[0]["n"] == 0
    assert [
        (row["stratum"], row["n"])
        for row in flagged_stratum_rows(
            (residual,), engines=(Engine.INTERNAL_ANALYTICAL,)
        )
    ] == [(FLAGGED_STRATUM_UNVERIFIED_APPARATUS, 1)]
    payload = residual_to_plain(residual)
    for tier in ("measured", "compilation"):
        assert headline_payloads(
            (payload,), (Engine.INTERNAL_ANALYTICAL,), tier=tier
        )[0]["n"] == 0
    assert flagged_stratum_payloads(
        (payload,), (Engine.INTERNAL_ANALYTICAL,)
    )[0]["n"] == 1

    missing = replace(
        reference,
        value=Value(kind=ValueKind.UNAVAILABLE, unavailable_reason="printed dash"),
    )
    refused, _ = compile_residual(
        missing,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, missing, review="reviewed"),
        prediction=prediction,
    )
    assert refused.status is ResidualStatus.REFUSED
    assert refused.numeric is None


def test_catalogue_composition_is_flagged_and_excluded_from_headline() -> None:
    experiment = F.kems_experiment()
    composition = Composition(
        basis="sample_catalog_proxy",
        components=(("SiO2", Decimal("0.5")), ("Na2O", Decimal("0.5"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
        proxy_flag="composition_from_sample_catalog",
        proxy_source="catalogue-10017",
        analysis_selection_rule="first complete whole-sample analysis",
    )
    identity = F.activity_identity(composition=composition)
    reference = F.observation(
        "catalogue-composition",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    prediction = _predict(Decimal("0.3"), identity)
    context = _context(F.work(), experiment, reference, review="reviewed")
    residual, _ = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        prediction=prediction,
    )
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.score_eligible is False
    assert "not_flagged_stratum" in residual.exclusions
    assert any(
        notice.kind is NoticeKind.COMPOSITION_FROM_SAMPLE_CATALOG
        for notice in residual.notices
    )

    from simulator.battery.score import flagged_stratum_rows, headline_rows

    assert headline_rows((residual,), context=context, engines=(Engine.INTERNAL_ANALYTICAL,))[0][
        "n"
    ] == 0
    rows = flagged_stratum_rows((residual,), engines=(Engine.INTERNAL_ANALYTICAL,))
    assert [(row["stratum"], row["n"]) for row in rows] == [
        ("catalogue-composition", 1)
    ]
    payload = residual_to_plain(residual)
    for tier in ("measured", "compilation"):
        assert headline_payloads(
            (payload,), (Engine.INTERNAL_ANALYTICAL,), tier=tier
        )[0]["n"] == 0
    assert [(row["stratum"], row["n"]) for row in flagged_stratum_payloads(
        (payload,), (Engine.INTERNAL_ANALYTICAL,)
    )] == [("catalogue-composition", 1)]


@pytest.mark.parametrize(
    ("relation", "scores"),
    (
        ("binary_complement", True),
        ("printed_mole_fraction", False),
        ("extract_inference", False),
    ),
)
def test_only_binary_complement_point_compositions_score_and_flag(
    relation: str, scores: bool
) -> None:
    from simulator.battery.score import (
        FLAGGED_STRATUM_BINARY_COMPLEMENT_COMPOSITION,
        flagged_strata,
    )

    experiment = F.tabulation_experiment()
    composition = Composition(
        basis="binary_complement",
        components=(("SrO", Decimal("0.33")), ("Al2O3", Decimal("0.67"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    inference = Derivation(
        relation=relation,
        inputs=("caption: 33 mol% SrO",),
        parameters=(),
        output_unit="mole_fraction",
    )
    identity = replace(
        _partial_identity(),
        composition=State.unknown("composition is recorded on the source point"),
    )
    reference = replace(
        F.observation(
            f"binary-complement-{relation}",
            experiment.experiment_id,
            identity,
            Decimal("1"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="binary-complement-source",
        ),
        point_conditions={
            "composition": Located(
                State.of(composition),
                locator=F.loc(table="S7", note="sample 1 caption: 33 mol% SrO"),
                inference=inference,
            )
        },
    )
    prediction = (
        replace(
            _partial_prediction(Engine.INTERNAL_ANALYTICAL, reference),
            requested_composition=State.of(composition),
        )
        if scores
        else _partial_prediction(Engine.INTERNAL_ANALYTICAL, reference)
    )
    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        prediction=prediction,
    )

    complement_notices = tuple(
        notice
        for notice in residual.notices
        if notice.kind is NoticeKind.COMPOSITION_BINARY_COMPLEMENT
    )
    if scores:
        assert residual.status is not ResidualStatus.REFUSED
        assert residual.numeric is not None
        assert len(complement_notices) == 1
        assert (
            "complement of the caption mole percent"
            in complement_notices[0].reason
        )
        assert flagged_strata(residual.notices) == (
            FLAGGED_STRATUM_BINARY_COMPLEMENT_COMPOSITION,
        )
        payload_notice = next(
            notice
            for notice in residual_to_plain(residual)["notices"]
            if notice["kind"] == "composition_binary_complement"
        )
        assert payload_notice["kind"] == "composition_binary_complement"
    else:
        assert residual.status is ResidualStatus.REFUSED
        assert residual.refusal is not None
        assert residual.refusal.reason is RefusalReason.IDENTITY_UNKNOWN
        assert complement_notices == ()


@pytest.mark.parametrize(
    ("quantity", "effusion_refusal"),
    ((Quantity.ION_INTENSITY, False), (Quantity.P_PARTIAL, True)),
)
def test_binary_complement_notice_requires_composition_consumption(
    quantity: Quantity, effusion_refusal: bool
) -> None:
    composition = Composition(
        basis="binary_complement",
        components=(("SrO", Decimal("0.33")), ("Al2O3", Decimal("0.67"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    inference = Derivation(
        relation="binary_complement",
        inputs=("caption: 33 mol% SrO",),
        parameters=(),
        output_unit="mole_fraction",
    )

    def point_observation(experiment, observation_id, identity, value):
        reference = F.observation(
            observation_id,
            experiment.experiment_id,
            identity,
            value,
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="binary-complement-source",
        )
        return replace(
            reference,
            point_conditions={
                "composition": Located(
                    State.of(composition),
                    locator=F.loc(table="S7", note="sample 1 caption: 33 mol% SrO"),
                    inference=inference,
                )
            },
        )

    experiment = (
        F.kems_experiment(orifice_area=None, clausing=None, kn=None, calibrated=False)
        if effusion_refusal
        else F.tabulation_experiment()
    )
    identity = replace(
        _partial_identity(),
        quantity=quantity,
        composition=State.unknown("composition is recorded on the source point"),
        total_pressure_Pa=(
            State.of(Decimal("1e-6")) if effusion_refusal else None
        ),
    )
    reference = point_observation(
        experiment,
        "binary-complement-effusion-refusal"
        if effusion_refusal
        else "binary-complement-ion-intensity",
        identity,
        Decimal("11") if effusion_refusal else Decimal("1"),
    )
    compile_kwargs = {}
    if effusion_refusal:
        # The regime flag lets the comparison run. Pass the stub so this
        # pin does not launch an engine. The stub does not consume the
        # point composition, so the complement notice stays absent.
        compile_kwargs["prediction"] = _partial_prediction(
            Engine.INTERNAL_ANALYTICAL, reference
        )
    residual, _ = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(
            F.work(), experiment, reference, review="reviewed"
        ),
        **compile_kwargs,
    )
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal is not None
    if effusion_refusal:
        assert residual.refusal.reason is RefusalReason.IDENTITY_UNKNOWN
        assert residual.refusal.detail["fields"] == ["composition"]
        _assert_in_cell_regime_flag(
            residual,
            token="in_cell_pressure_lower_bound_Pa=11",
            over_limit=True,
        )
    else:
        assert residual.refusal.reason is RefusalReason.UNSUPPORTED
        assert residual.refusal.detail["reason"] == "not_a_vapour_quantity"
    assert all(
        notice.kind is not NoticeKind.COMPOSITION_BINARY_COMPLEMENT
        for notice in residual.notices
    )


def _oxide_from_element_inference(oxide_sum: str) -> Derivation:
    return Derivation(
        relation="oxide_from_element_mass_percent",
        inputs=(
            "Table 2 printed slag elemental mass percent (Ca), (Si), (Al); "
            "locator page 2 published_page 178 table 2 row ACS2",
            f"printed_oxide_sum_wt_percent: {oxide_sum}",
        ),
        parameters=(),
        output_unit="mole_fraction",
    )


def _oxide_point_observation(experiment, observation_id, identity, value, oxide_sum):
    composition = Composition(
        basis="derived_from_table2_element_mass_percent",
        components=(
            ("CaO", Decimal("0.30465979")),
            ("SiO2", Decimal("0.30850866")),
            ("Al2O3", Decimal("0.38683155")),
        ),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    reference = F.observation(
        observation_id,
        experiment.experiment_id,
        identity,
        value,
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="cho-suito-1994-cas-slag-activities",
    )
    return replace(
        reference,
        point_conditions={
            "composition": Located(
                State.of(composition),
                locator=F.loc(table="2", note="Table 2 element mass percent ACS2"),
                inference=_oxide_from_element_inference(oxide_sum),
            )
        },
    )


@pytest.mark.parametrize(
    ("relation", "scores"),
    (
        ("oxide_from_element_mass_percent", True),
        ("extract_inference", False),
        ("invented_oxide_balance", False),
    ),
)
def test_only_allowlisted_exact_derivations_supply_point_composition(
    relation: str, scores: bool
) -> None:
    from simulator.battery.score import (
        FLAGGED_STRATUM_OXIDE_FROM_ELEMENT_MASS_PERCENT_COMPOSITION,
        _printed_point_composition,
        flagged_strata,
    )

    oxide_sum = "100.204223"
    experiment = F.tabulation_experiment()
    composition = Composition(
        basis="derived_from_table2_element_mass_percent",
        components=(
            ("CaO", Decimal("0.30465979")),
            ("SiO2", Decimal("0.30850866")),
            ("Al2O3", Decimal("0.38683155")),
        ),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    inference = Derivation(
        relation=relation,
        inputs=(
            "Table 2 printed slag elemental mass percent (Ca), (Si), (Al)",
            f"printed_oxide_sum_wt_percent: {oxide_sum}",
        ),
        parameters=(),
        output_unit="mole_fraction",
    )
    identity = replace(
        _partial_identity(),
        composition=State.unknown("composition is recorded on the source point"),
    )
    reference = replace(
        F.observation(
            f"oxide-derivation-{relation}",
            experiment.experiment_id,
            identity,
            Decimal("1"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="oxide-derivation-source",
        ),
        point_conditions={
            "composition": Located(
                State.of(composition),
                locator=F.loc(table="2", note="Table 2 row ACS2"),
                inference=inference,
            )
        },
    )
    point_composition, notice = _printed_point_composition(reference)
    if not scores:
        assert point_composition is None
        assert notice is None
        return

    assert point_composition is not None
    assert point_composition.value == composition
    assert notice is not None
    assert notice.kind is NoticeKind.COMPOSITION_OXIDE_FROM_ELEMENT_MASS_PERCENT
    assert oxide_sum in notice.reason
    assert "99.25" not in notice.reason
    prediction = replace(
        _partial_prediction(Engine.INTERNAL_ANALYTICAL, reference),
        requested_composition=point_composition,
    )
    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        prediction=prediction,
    )
    oxide_notices = tuple(
        item
        for item in residual.notices
        if item.kind is NoticeKind.COMPOSITION_OXIDE_FROM_ELEMENT_MASS_PERCENT
    )
    assert residual.status is not ResidualStatus.REFUSED
    assert len(oxide_notices) == 1
    assert oxide_sum in oxide_notices[0].reason
    assert flagged_strata(residual.notices) == (
        FLAGGED_STRATUM_OXIDE_FROM_ELEMENT_MASS_PERCENT_COMPOSITION,
    )


def test_oxide_sum_notice_reads_the_derivation_record() -> None:
    from simulator.battery.score import _printed_point_composition

    experiment = F.tabulation_experiment()
    identity = replace(
        _partial_identity(),
        composition=State.unknown("composition is recorded on the source point"),
    )
    reference = _oxide_point_observation(
        experiment,
        "oxide-sum-from-record",
        identity,
        Decimal("1"),
        "99.254073",
    )
    _point, notice = _printed_point_composition(reference)
    assert notice is not None
    assert "printed_oxide_sum_wt_percent=99.254073" in notice.reason

    blank = replace(
        reference,
        point_conditions={
            "composition": Located(
                reference.point_conditions["composition"].state,
                locator=reference.point_conditions["composition"].locator,
                inference=Derivation(
                    relation="oxide_from_element_mass_percent",
                    inputs=("Table 2 locator only",),
                    parameters=(),
                    output_unit="mole_fraction",
                ),
            )
        },
    )
    _blank_point, blank_notice = _printed_point_composition(blank)
    assert blank_notice is not None
    assert blank_notice.reason.endswith("printed_oxide_sum_wt_percent=")
    assert "99." not in blank_notice.reason
    assert "100." not in blank_notice.reason


def test_oxide_notice_requires_composition_consumption() -> None:
    oxide_sum = "100.204223"
    experiment = F.tabulation_experiment()
    identity = replace(
        _partial_identity(),
        quantity=Quantity.ION_INTENSITY,
        composition=State.unknown("composition is recorded on the source point"),
    )
    reference = _oxide_point_observation(
        experiment,
        "oxide-derivation-not-consumed",
        identity,
        Decimal("1"),
        oxide_sum,
    )
    residual, _ = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference, review="reviewed"),
    )
    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.detail["reason"] == "not_a_vapour_quantity"
    assert all(
        notice.kind is not NoticeKind.COMPOSITION_OXIDE_FROM_ELEMENT_MASS_PERCENT
        for notice in residual.notices
    )


def test_binary_complement_on_identity_does_not_grow_a_second_notice() -> None:
    from simulator.battery.score import _printed_point_composition

    experiment = F.tabulation_experiment()
    composition = Composition(
        basis="binary_complement",
        components=(("SrO", Decimal("0.33")), ("Al2O3", Decimal("0.67"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    identity = replace(_partial_identity(), composition=State.of(composition))
    reference = replace(
        F.observation(
            "binary-complement-already-on-identity",
            experiment.experiment_id,
            identity,
            Decimal("1"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="binary-complement-source",
        ),
        point_conditions={
            "composition": Located(
                State.of(composition),
                locator=F.loc(table="S7"),
                inference=Derivation(
                    relation="binary_complement",
                    inputs=("caption: 33 mol% SrO",),
                    parameters=(),
                    output_unit="mole_fraction",
                ),
            )
        },
    )
    point_composition, notice = _printed_point_composition(reference)
    assert point_composition is None
    assert notice is None


def test_hastie_initial_charge_notice_reaches_residual() -> None:
    from simulator.battery.score import (
        FLAGGED_STRATUM_SOURCE_INTERNALLY_INCONSISTENT,
        flagged_strata,
    )

    experiment = F.kems_experiment()
    identity = F.activity_identity()
    assert identity.composition is not None and identity.composition.is_value
    identity = replace(
        identity,
        composition=State.of(
            replace(
                identity.composition.value,
                proxy_flag="initial_charge_only",
            )
        ),
    )
    reference = F.observation(
        "hastie-initial-charge-point",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="kems-020-hastie-1981-nbsir",
    )
    residual, _ = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        prediction=_predict(Decimal("0.3"), identity),
    )
    hastie_notices = [
        notice
        for notice in residual.notices
        if "composition = printed initial charge; run composition evolves during vaporization"
        in notice.reason
    ]
    assert len(hastie_notices) == 1
    assert residual.numeric is not None
    assert residual.score_eligible is False
    assert "not_flagged_stratum" in residual.exclusions
    assert flagged_strata(residual.notices) == (
        FLAGGED_STRATUM_SOURCE_INTERNALLY_INCONSISTENT,
    )


def test_persisted_initial_charge_notice_still_strips_global_kems_band() -> None:
    from simulator.battery.score import _initial_charge_composition_notice

    experiment = F.kems_experiment("initial-charge-band-neutral", kn=Decimal("20"))
    identity = _partial_identity()
    assert identity.composition is not None and identity.composition.is_value
    identity = replace(
        identity,
        composition=State.of(
            replace(
                identity.composition.value,
                proxy_flag=INITIAL_CHARGE_ONLY_PROXY_FLAG,
            )
        ),
    )
    reference = F.observation(
        "persisted-initial-charge-model-pressure",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MODEL_DERIVED,
        source_id="shornikov-2026-wollastonite-kems",
    )
    notice = _initial_charge_composition_notice(reference)
    assert notice is not None
    reference = replace(reference, notices=(notice,))

    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        prediction=_partial_prediction(Engine.INTERNAL_ANALYTICAL, reference),
        derived_band=DecisionBand(
            Decimal("0.1"),
            "dimensionless",
            "KEMS p_partial measured uncertainty: source-printed pressure envelope",
        ),
    )

    assert residual.numeric is not None
    assert residual.numeric.decision_band is None
    assert residual.status is ResidualStatus.NO_BAND
    assert notice in residual.notices


def test_figure_only_evidence_adds_notice_to_scored_residual() -> None:
    from simulator.battery.score import FLAGGED_STRATUM_FIGURE_ONLY, flagged_strata

    experiment = F.kems_experiment()
    identity = F.activity_identity()
    reference = F.observation(
        "figure-only-scored-point",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.FIGURE_ONLY,
        source_id="kems-020-hastie-1981-nbsir",
    )
    residual, _ = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        prediction=_predict(Decimal("0.3"), identity),
    )

    assert any(notice.kind is NoticeKind.FIGURE_ONLY for notice in residual.notices)
    assert FLAGGED_STRATUM_FIGURE_ONLY in flagged_strata(residual.notices)


@pytest.mark.parametrize("approximate", (False, True))
def test_approximate_reference_value_is_scored_but_left_out_of_headline(
    approximate: bool,
) -> None:
    from simulator.battery.score import (
        FLAGGED_STRATUM_APPROXIMATE_VALUE,
        flagged_strata,
        flagged_stratum_rows,
        headline_rows,
    )

    experiment = F.kems_experiment()
    identity = F.activity_identity()
    reference = F.observation(
        f"approximate-value-{approximate}",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    reference = replace(
        reference,
        value=replace(reference.value, approximate=approximate),
    )
    context = _context(F.work(), experiment, reference, review="reviewed")
    residual, _ = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        prediction=_predict(Decimal("0.3"), identity),
    )

    assert residual.numeric is not None
    assert ("not_flagged_stratum" in residual.exclusions) is approximate
    expected_strata = (
        (FLAGGED_STRATUM_APPROXIMATE_VALUE,) if approximate else ()
    )
    assert flagged_strata(residual.notices) == expected_strata
    headline = next(
        row
        for row in headline_rows(
            (residual,), context=context, engines=(Engine.INTERNAL_ANALYTICAL,)
        )
        if row["rail"] == residual.rail.value
    )
    assert headline["n"] == (0 if approximate else 1)
    assert [
        row["stratum"]
        for row in flagged_stratum_rows(
            (residual,), engines=(Engine.INTERNAL_ANALYTICAL,)
        )
    ] == list(expected_strata)


def test_source_internal_inconsistency_is_flagged_reported_and_excluded() -> None:
    from simulator.battery.score import (
        FLAGGED_STRATUM_SOURCE_INTERNALLY_INCONSISTENT,
        flagged_strata,
        flagged_stratum_rows,
        headline_rows,
    )

    notice = Notice(
        kind=NoticeKind.SOURCE_DISAGREEMENT,
        affected_quantities=(Quantity.P_PARTIAL,),
        reason=(
            "source_internally_inconsistent: JANAF equilibrium check of "
            "Ca(g) + 1/2 O2(g) = CaO(g) predicts P_CaO 3.70 dex below "
            "printed; reconciling requires about 141 kJ/mol."
        ),
        origin="stolyarova-cao-row",
    )
    experiment = F.kems_experiment()
    identity = replace(
        _partial_identity(),
        total_pressure_Pa=State.of(Decimal("1e-6")),
    )
    reference = F.observation(
        "source-inconsistent-kems-row",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="kems-053-stolyarova-1991",
        notices=(notice,),
    )
    reference = replace(
        reference,
        evidence=replace(
            reference.evidence,
            original_method_class="measured_direct",
        ),
    )
    prediction = _partial_prediction(Engine.INTERNAL_ANALYTICAL, reference)
    context = _context(F.work(), experiment, reference, review="reviewed")
    residual, _ = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        prediction=prediction,
    )
    assert residual.score_eligible is False
    assert "not_flagged_stratum" in residual.exclusions
    assert flagged_strata(residual.notices) == (
        FLAGGED_STRATUM_SOURCE_INTERNALLY_INCONSISTENT,
    )

    banded = F.residual(
        f"source-inconsistent-banded::{Engine.INTERNAL_ANALYTICAL.value}",
        reference.observation_id,
        candidate="engine-row",
        status=ResidualStatus.MISMATCH,
        rail=Rail.VAPOUR,
        score_eligible=True,
        notices=(notice,),
        numeric=ResidualNumeric(
            operation=MetricOperation.DEX,
            unit="dimensionless",
            value=Decimal("3.70"),
            decision_band=DecisionBand(Decimal("0.1461"), "dimensionless", "kems"),
        ),
        quantity=Quantity.P_PARTIAL,
    )
    work = F.work()
    issues = validate_residual(
        banded,
        {reference.observation_id: reference},
        {experiment.experiment_id: experiment},
        {work.work_id: work},
    )
    assert any(
        issue.path == "residual.score_eligible"
        and "flagged stratum" in issue.detail
        for issue in issues
    )
    vapour_headline = next(
        row
        for row in headline_rows((banded,), engines=(Engine.INTERNAL_ANALYTICAL,))
        if row["rail"] == Rail.VAPOUR.value
    )
    assert vapour_headline["n"] == 0
    assert [(row["stratum"], row["n"]) for row in flagged_stratum_rows(
        (banded,), engines=(Engine.INTERNAL_ANALYTICAL,)
    )] == [(FLAGGED_STRATUM_SOURCE_INTERNALLY_INCONSISTENT, 1)]
    payload = residual_to_plain(banded)
    for tier in ("measured", "compilation"):
        assert headline_payloads(
            (payload,), (Engine.INTERNAL_ANALYTICAL,), tier=tier
        )[0]["n"] == 0
    assert [(row["stratum"], row["n"]) for row in flagged_stratum_payloads(
        (payload,), (Engine.INTERNAL_ANALYTICAL,)
    )] == [(FLAGGED_STRATUM_SOURCE_INTERNALLY_INCONSISTENT, 1)]

    ordinary_disagreement = replace(notice, reason="independent source values differ")
    assert flagged_strata((ordinary_disagreement,)) == ()


def test_e15_level_shape_pin_and_constant_offset_mutation() -> None:
    from dataclasses import replace

    from simulator.battery.score import _E15ResidualPoint, _e15_level_shape_rows

    points = tuple(
        _E15ResidualPoint(
            source="stolyarova-1995-cao-alumina-kems",
            table="2",
            series="stolyarova_1995_ca_partial_pressure_table2",
            temperature_K=Decimal("1933"),
            engine=Engine.OPENIMCC.value,
            population="liquid",
            flags=(),
            x_axis="x(CaO)",
            x=x,
            residual_dex=r,
        )
        for x, r in zip(
            (Decimal("0.1"), Decimal("0.2"), Decimal("0.3"), Decimal("0.4")),
            (Decimal("1"), Decimal("3"), Decimal("3"), Decimal("5")),
        )
    )
    level, shape = _e15_level_shape_rows(points)
    assert level["level_dex"] == Decimal("3")
    assert shape["shape_rms_dex"].quantize(Decimal("0.000001")) == Decimal("1.414214")
    assert shape["slope_dex_per_x"] == Decimal("12")
    assert shape["x_axis"] == "x(CaO)"
    # Mutation: adding the same offset changes level while mean-removed shape
    # remains pinned. A pure offset therefore has zero shape RMS and slope.
    shifted = tuple(
        replace(point, residual_dex=point.residual_dex + Decimal("7"))
        for point in points
    )
    shifted_level, shifted_shape = _e15_level_shape_rows(shifted)
    assert shifted_level["level_dex"] == Decimal("10")
    assert shifted_shape["shape_rms_dex"] == shape["shape_rms_dex"]
    assert shifted_shape["slope_dex_per_x"] == shape["slope_dex_per_x"]
    constant = tuple(replace(point, residual_dex=Decimal("7")) for point in points)
    _constant_level, constant_shape = _e15_level_shape_rows(constant)
    assert constant_shape["shape_rms_dex"] == 0
    assert constant_shape["slope_dex_per_x"] == 0


def test_e15_report_rows_cover_three_stolyarova_sources() -> None:
    from simulator.battery.migrate import to_plain
    from simulator.battery.score import render_score_report_from_payloads

    context = load_score_context(
        sources=("stolyarova-1991", "stolyarova-1995", "stolyarova-1996")
    )
    selected = (
        (
            "kems-053-stolyarova-1991",
            "stolyarova_1991_ca_partial_pressure_1993k_complete_evaporation",
            "SiO2",
        ),
        (
            "stolyarova-1995-cao-alumina-kems",
            "stolyarova_1995_ca_partial_pressure_table2",
            "CaO",
        ),
        (
            "stolyarova-1996-cao-alumina-silica-kems",
            "stolyarova_1996_table2_pCa_1933k",
            "CaO",
        ),
    )
    rows = []
    for source, series, axis_component in selected:
        candidates = [
            observation
            for observation in context.observations.values()
            if observation.source_id == source
            and observation.observation_id.split("::")[1] == series
            and observation.value.point is not None
            and axis_component
            in dict(observation.point_conditions["composition"].state.value.components)
        ]
        candidates.sort(
            key=lambda observation: dict(
                observation.point_conditions["composition"].state.value.components
            )[axis_component]
        )
        if source == "kems-053-stolyarova-1991":
            candidates = [
                observation
                for observation in candidates
                if dict(observation.point_conditions["composition"].state.value.components)[
                    axis_component
                ] >= Decimal("0.41")
            ]
        assert len(candidates) >= 3
        for index, observation in enumerate(candidates[:3]):
            rows.append(
                {
                    "key": observation.observation_id,
                    "reference": observation.observation_id,
                    "candidate_request": {"engine": Engine.OPENIMCC.value},
                    "rail": Rail.VAPOUR.value,
                    "status": ResidualStatus.NO_BAND.value,
                    "score_eligible": False,
                    "exclusions": [],
                    "numeric": {
                        "operation": MetricOperation.DEX.value,
                        "unit": "dimensionless",
                        "value": str(index + 1),
                    },
                    "notices": to_plain(observation.notices),
                }
            )

    contested_row = next(
        row
        for row in rows
        if row["reference"].startswith(
            "stolyarova-1996-cao-alumina-silica-kems::"
        )
    )
    contested_row["notices"].append(
        {
            "kind": NoticeKind.LIQUIDUS_POSITION_CONTESTED.value,
            "reason": "liquidus_position_contested:test",
        }
    )
    from simulator.battery.score import _ScorePayloadAccumulator, _e15_report_lines

    aggregate = _ScorePayloadAccumulator.from_rows(
        rows, context=context, engines=(Engine.OPENIMCC,)
    )
    contested_points = [
        point for point in aggregate.e15_points if point.population == "contested"
    ]
    assert contested_points
    assert _e15_report_lines(contested_points, context.observations)

    report = render_score_report_from_payloads(
        rows,
        engines=(Engine.OPENIMCC,),
        hostname="test",
        observations=context.observations,
    )
    assert "## E15 level, shape, and activity pre-check" in report
    assert "kems-053-stolyarova-1991" in report and "x(SiO2)" in report
    assert "stolyarova-1995-cao-alumina-kems" in report and "x(CaO)" in report
    assert "stolyarova-1996-cao-alumina-silica-kems" in report
    assert "level anchored to the x(SiO2)=0.25 row" in report
    assert "Table 2 partial pressures only; activities are figure_only" in report
    assert "level tied to the absolute p(Ca) and p(O) scales" in report
    assert "0.551 ± 0.031 | x(SiO2) | 9 |" in report
    assert "CaO(phase unspecified) -> Ca(g) + O(g)" in report
    assert "not computed: reference phase not printed" in report
    assert "not computed: no same-T composition/run pressure pair for CaO(cr) -> Ca(g) + O(g)" in report
    assert "not computed: no same-T composition/run pressure pair for Al2O3(cr) -> 2 Al(g) + 3 O(g)" in report


@pytest.mark.parametrize(
    (
        "source_token",
        "source",
        "series",
        "x_axis",
        "expected_n",
        "expected_excluded_n",
        "expected_excluded_ids",
        "expected_slope",
        "expected_population",
    ),
    (
        (
            "stolyarova-1991",
            "kems-053-stolyarova-1991",
            "stolyarova_1991_ca_partial_pressure_1993k_complete_evaporation",
            "x(SiO2)",
            0,
            11,
            frozenset(
                {
                    "h=152b6c6f5a56",
                    "h=1bfd4b1639bf",
                    "h=282ee65d0821",
                    "h=768e0d005467",
                    "h=85597494691b",
                    "h=8d2f4121b757",
                    "h=94e8ffc1182a",
                    "h=a6caa72e31a2",
                    "h=d12cc8ef719b",
                    "h=dabddbc4ea29",
                    "h=f9affe9e9d30",
                }
            ),
            None,
            None,
        ),
        # Table 2 oxygen is measured_reduced (author reduction of KEMS
        # currents, Eq. (5), p. 688). The printed-cell-pO slope is 2.33;
        # 1.04 is the engine-balance slope when that command is dropped.
        # The paper prints the pressures, not this residual slope.
        (
            "stolyarova-1995",
            "stolyarova-1995-cao-alumina-kems",
            "stolyarova_1995_ca_partial_pressure_table2",
            "x(CaO)",
            8,
            0,
            frozenset(),
            Decimal("2.33"),
            "liquid",
        ),
    ),
    ids=("stolyarova-1991", "stolyarova-1995"),
)
def test_e15_production_accumulator_pins_stolyarova_pca(
    tmp_path: Path,
    source_token: str,
    source: str,
    series: str,
    x_axis: str,
    expected_n: int,
    expected_excluded_n: int,
    expected_excluded_ids: frozenset[str],
    expected_slope: Decimal | None,
    expected_population: str | None,
) -> None:
    from simulator.battery import score as score_mod
    from simulator.battery.score import _ScorePayloadAccumulator

    context = load_score_context(sources=(source_token,))
    residuals, _ = score_store(context, engines=(Engine.OPENIMCC,))
    payloads = [residual_to_plain(residual) for residual in residuals]
    aggregate = _ScorePayloadAccumulator.from_rows(
        payloads, context=context, engines=(Engine.OPENIMCC,)
    )
    _assert_no_model_derived_e15_points(residuals, context)
    if expected_n == 0:
        source_rows = [
            row
            for row in residuals
            if (observation := context.observations.get(row.reference)) is not None
            and observation.source_id == source
            and series in observation.observation_id
            and row.numeric is not None
        ]
        # Table Ia (PDF p. 2 / published p. 3711) prints 11 complete-evaporation
        # Ca pressure points, each with a row uncertainty. The five rows
        # h=152b6c6f5a56, h=768e0d005467, h=94e8ffc1182a,
        # h=a6caa72e31a2 and h=d12cc8ef719b were previously liquid E15 points;
        # d-488 holds them out because the unprinted in-cell total-pressure sum
        # gives every point the ruled apparatus flag. The other six remain
        # independently flagged for the contested liquidus position.
        assert len(source_rows) == expected_excluded_n
        assert {
            row.reference.rsplit(":", 1)[-1] for row in source_rows
        } == expected_excluded_ids
        assert all(
            score_mod._has_band_preserved_unverified_apparatus_flag(row.notices)
            for row in source_rows
        )
        assert all(
            row.numeric is not None
            and row.numeric.decision_band is not None
            and row.numeric.decision_band.band_basis == "row_printed"
            for row in source_rows
        )
        assert not any(
            point.source == source and point.series == series
            for point in aggregate.e15_points
        )
        return
    shape = next(
        row
        for row in score_mod._e15_level_shape_rows(aggregate.e15_points)
        if row["source"] == source
        and row["series"] == series
        and row["statistic"] == "shape"
    )
    assert shape["population"] == expected_population
    assert shape["x_axis"] == x_axis
    assert shape["n"] == expected_n
    assert shape["slope_dex_per_x"].quantize(Decimal("0.01")) == expected_slope


def _series_stem(observation_id: str) -> str:
    """Drop a trailing ``:h=<12 hex>`` extract-row hash."""
    head, separator, tail = observation_id.rpartition(":h=")
    if (
        separator
        and len(tail) == 12
        and all(character in "0123456789abcdef" for character in tail)
    ):
        return head
    return observation_id


def _context_for_sibling_oxygen(
    context: ScoreContext,
    tmp_path: Path,
    *,
    extract_name: str,
    oxygen_id_contains: str,
) -> ScoreContext:
    """Score the store, or a fresh migration when its oxygen is stale.

    The regenerated sibling is ``quoted_attributed`` and its observation
    ids match a fresh migration of ``extract_name``. Anything else is
    stale: ``model_derived``, or a quoted relabel that kept the previous
    ``:h=`` ids (stable_ids.py hashes the extract row). Every store
    series stem, that suffix stripped, must still be in the fresh
    migration. A fresh stem the store does not have is allowed only when
    every observation on it is figure-only evidence.
    """
    from simulator.battery.migrate import load_migrated_context
    from tests.battery.test_migrate import _migrate_real_extract

    oxygen = tuple(
        observation
        for observation in context.observations.values()
        if oxygen_id_contains in observation.observation_id
        and isinstance(observation.identity, Identity)
        and observation.identity.species is not None
        and observation.identity.species.formula in {"O", "O2"}
        and observation.evidence.class_.is_value
    )
    assert oxygen
    oxygen_class = oxygen[0].evidence.class_.value
    assert all(
        observation.evidence.class_.value is oxygen_class for observation in oxygen
    )
    assert oxygen_class in {
        EvidenceClass.QUOTED_ATTRIBUTED,
        EvidenceClass.MODEL_DERIVED,
    }
    fresh = _migrate_real_extract(
        tmp_path,
        extract_name,
        use_repository_index_row=True,
    )
    if (
        oxygen_class is EvidenceClass.QUOTED_ATTRIBUTED
        and set(fresh.observations) == set(context.observations)
    ):
        return context
    store_stems = {
        _series_stem(observation_id) for observation_id in context.observations
    }
    fresh_stems = {
        _series_stem(observation_id) for observation_id in fresh.observations
    }
    missing = store_stems - fresh_stems
    assert not missing, missing
    extra = fresh_stems - store_stems
    for observation_id, observation in fresh.observations.items():
        if _series_stem(observation_id) not in extra:
            continue
        evidence = observation.evidence.class_
        assert (
            evidence.is_value and evidence.value is EvidenceClass.FIGURE_ONLY
        ), observation_id
    validation = validate_corpus(
        context.works,
        context.experiments,
        fresh.observations,
        benches=context.benches,
        context_rows=load_migrated_context(context.root),
    )
    return replace(
        context,
        observations=dict(fresh.observations),
        hard_issues_by_observation=validation.hard_issues_by_observation,
    )


def _assert_no_model_derived_e15_points(
    residuals: tuple[Residual, ...],
    context: ScoreContext,
) -> None:
    from simulator.battery import score as score_mod
    nonmeasured_oxygen_sources = {
        observation.source_id
        for observation in context.observations.values()
        if observation.source_id in score_mod._E15_LEVEL_BASIS
        and isinstance(observation.identity, Identity)
        and observation.identity.species.formula in {"O", "O2"}
        and observation.evidence.class_.is_value
        and observation.evidence.class_.value
        in {EvidenceClass.MODEL_DERIVED, EvidenceClass.QUOTED_ATTRIBUTED}
    }
    # 1995 now has measured oxygen; 1991/1996 retain quoted oxygen.
    expected = {
        row.source_id for row in context.observations.values()
        if row.source_id in {
            "kems-053-stolyarova-1991",
            "stolyarova-1996-cao-alumina-silica-kems",
        }
    }
    assert nonmeasured_oxygen_sources == expected
    for residual in residuals:
        observation = context.observations.get(residual.reference)
        if observation is None:
            continue
        evidence = observation.evidence.class_
        is_model_derived = (
            evidence.is_value
            and evidence.value is EvidenceClass.MODEL_DERIVED
        )
        quoted_oxygen = (
            evidence.is_value
            and evidence.value is EvidenceClass.QUOTED_ATTRIBUTED
            and isinstance(observation.identity, Identity)
            and observation.identity.species is not None
            and observation.identity.species.formula in {"O", "O2"}
        )
        point = score_mod._e15_residual_point(residual, observation)
        if point is not None:
            assert not is_model_derived
            assert not quoted_oxygen


@pytest.mark.parametrize(
    "preserved_apparatus_reason",
    (
        "calibration_not_grounded: no calibration is recorded",
        "method_unknown: method is not stated",
        "apparatus_unverified: geometry is not verified",
    ),
)
def test_e15_production_accumulator_uses_exact_residual_predicate(
    monkeypatch: pytest.MonkeyPatch,
    preserved_apparatus_reason: str,
) -> None:
    from simulator.battery import score as score_mod
    from simulator.battery.enums import MEASURED_EVIDENCE
    from simulator.battery.score import _ScorePayloadAccumulator

    context = load_score_context(
        sources=("stolyarova-1991", "stolyarova-1995", "stolyarova-1996")
    )

    def payload(
        observation,
        *,
        status: ResidualStatus = ResidualStatus.NO_BAND,
        numeric: bool = True,
        notice: NoticeKind | None = None,
        preserved_apparatus_reason: str | None = None,
    ) -> dict[str, object]:
        reference = observation.observation_id
        notices = []
        if notice is not None:
            notices.append(
                {
                    "kind": notice.value,
                    "reason": f"{notice.value}:test",
                }
            )
        if preserved_apparatus_reason is not None:
            notices.append(
                {
                    "kind": NoticeKind.UNVERIFIED_APPARATUS.value,
                    "reason": preserved_apparatus_reason,
                }
            )
        return {
            "key": f"e15-predicate-test::{Engine.OPENIMCC.value}",
            "reference": reference,
            "candidate_request": {"engine": Engine.OPENIMCC.value},
            "rail": Rail.VAPOUR.value,
            "status": status.value,
            "score_eligible": False,
            "exclusions": [],
            "numeric": (
                {
                    "operation": MetricOperation.DEX.value,
                    "unit": "dimensionless",
                    "value": "1",
                }
                if numeric
                else None
            ),
            "notices": notices,
        }

    measured_reference = next(
        observation
        for observation in context.observations.values()
        if observation.source_id in score_mod._E15_LEVEL_BASIS
        and observation.evidence.class_.is_value
        and observation.evidence.class_.value in MEASURED_EVIDENCE
        and score_mod._e15_residual_point(payload(observation), observation)
        is not None
    )
    preserved_apparatus_payload = payload(
        measured_reference,
        preserved_apparatus_reason=preserved_apparatus_reason,
    )
    assert (
        score_mod._e15_residual_point(
            preserved_apparatus_payload, measured_reference
        )
        is None
    )
    with monkeypatch.context() as mutation:
        mutation.setattr(
            score_mod,
            "_has_band_preserved_unverified_apparatus_flag",
            lambda _notices: False,
        )
        assert (
            score_mod._e15_residual_point(
                preserved_apparatus_payload, measured_reference
            )
            is not None
        )
    model_derived_oxygen = [
        observation
        for observation in context.observations.values()
        if observation.source_id in score_mod._E15_LEVEL_BASIS
        and observation.identity.species.formula == "O"
        and observation.evidence.class_.is_value
        and observation.evidence.class_.value is EvidenceClass.MODEL_DERIVED
    ]
    synthetic_model_derived = None
    if not model_derived_oxygen:
        # The reviewed Stolyarova typing now keeps these source rows quoted.
        # Use one otherwise eligible oxygen row to retain the invariant test.
        template = None
        for observation in context.observations.values():
            if (
                observation.observation_id == measured_reference.observation_id
                or observation.source_id not in score_mod._E15_LEVEL_BASIS
                or observation.identity.species.formula != "O"
                or not observation.evidence.class_.is_value
            ):
                continue
            measured_observation = replace(
                observation,
                evidence=replace(
                    observation.evidence,
                    class_=State.of(EvidenceClass.MEASURED_DIRECT),
                ),
            )
            if (
                score_mod._e15_residual_point(
                    payload(measured_observation), measured_observation
                )
                is not None
            ):
                template = observation
                break
        assert template is not None
        synthetic_model_derived = replace(
            template,
            evidence=replace(
                template.evidence,
                class_=State.of(EvidenceClass.MODEL_DERIVED),
            ),
        )
        model_derived_oxygen = [synthetic_model_derived]
    model_derived_e15 = []
    for observation in model_derived_oxygen:
        measured_observation = replace(
            observation,
            evidence=replace(
                observation.evidence,
                class_=State.of(EvidenceClass.MEASURED_DIRECT),
            ),
        )
        if (
            score_mod._e15_residual_point(
                payload(measured_observation), measured_observation
            )
            is not None
        ):
            model_derived_e15.append(observation)
    assert model_derived_e15
    two_phase_reference = replace(
        measured_reference,
        observation_id=f"{measured_reference.observation_id}::two-phase-fixture",
        notices=(*measured_reference.notices, _two_phase_notice()),
    )
    outside_single_liquid_reference = replace(
        measured_reference,
        observation_id=f"{measured_reference.observation_id}::outside-single-liquid-fixture",
        notices=(
            *measured_reference.notices,
            Notice(
                kind=NoticeKind.OUT_OF_CERTIFIED_BAND,
                affected_quantities=(Quantity.P_PARTIAL,),
                origin="test_score",
                reason="outside_single_liquid_field:e15-predicate-fixture",
            ),
        ),
    )
    context = replace(
        context,
        observations={
            **context.observations,
            **(
                {synthetic_model_derived.observation_id: synthetic_model_derived}
                if synthetic_model_derived is not None
                else {}
            ),
            two_phase_reference.observation_id: two_phase_reference,
            outside_single_liquid_reference.observation_id: (
                outside_single_liquid_reference
            ),
        },
    )
    rows = [payload(observation) for observation in model_derived_e15]
    rows.extend(
        (
            payload(measured_reference, status=ResidualStatus.REFUSED),
            payload(measured_reference, numeric=False),
            preserved_apparatus_payload,
            payload(two_phase_reference),
            payload(outside_single_liquid_reference),
            payload(
                measured_reference,
                notice=NoticeKind.CELL_MATERIAL_INFERRED,
            ),
            payload(
                measured_reference,
                notice=NoticeKind.LIQUIDUS_POSITION_CONTESTED,
            ),
        )
    )
    aggregate = _ScorePayloadAccumulator.from_rows(
        rows, context=context, engines=(Engine.OPENIMCC,)
    )

    assert len(aggregate.e15_points) == 2
    for phase_reference in (
        two_phase_reference,
        outside_single_liquid_reference,
    ):
        phase_aggregate = _ScorePayloadAccumulator.from_rows(
            (payload(phase_reference),),
            context=context,
            engines=(Engine.OPENIMCC,),
        )
        assert phase_aggregate.e15_points == []
    flagged_liquid = next(
        point for point in aggregate.e15_points if point.population == "liquid"
    )
    contested = next(
        point for point in aggregate.e15_points if point.population == "contested"
    )
    assert (
        score_mod.FLAGGED_STRATUM_CELL_MATERIAL_INFERRED in flagged_liquid.flags
    )
    assert (
        score_mod.FLAGGED_STRATUM_LIQUIDUS_POSITION_CONTESTED in contested.flags
    )


def test_measured_no_rail_refusal_stays_in_accumulator_and_legacy_report() -> None:
    from simulator.battery import score as score_mod
    from simulator.battery.score import _ScorePayloadAccumulator
    from tests.battery import test_compilation_tier as fixture

    identity = fixture._na2o_liquid(Quantity.VISCOSITY)
    experiment = fixture.F.tabulation_experiment()
    observation = fixture.F.observation(
        "viscosity-no-rail",
        experiment.experiment_id,
        identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="ror-measured-viscosity-source",
    )
    context = fixture._context(observation)
    residual, _ = compile_residual(
        observation, Engine.OPENIMCC, context=context
    )
    payload = score_mod.residual_to_plain(residual)
    aggregate = _ScorePayloadAccumulator.from_rows(
        (payload,), context=context, engines=(Engine.OPENIMCC,)
    )

    assert residual.rail is None
    assert aggregate.refusal_counts == {"unsupported:no_headline_rail:viscosity": 1}
    report = score_mod._render_score_report_from_payloads_legacy(
        (payload,), context=context, engines=(Engine.OPENIMCC,)
    )
    refusal_census = report.split("## Refusal census", 1)[1].split(
        "## Admission", 1
    )[0]
    assert "`unsupported:no_headline_rail:viscosity` | 1" in refusal_census


def test_e15_stolyarova_1996_real_axis_slope_and_report_path(tmp_path: Path) -> None:
    from simulator.battery import score as score_mod

    source_id = "stolyarova-1996-cao-alumina-silica-kems"
    context = load_score_context(sources=(source_id,))
    # t-1534 (742704443) is extract-only. Green's committed sibling
    # relabels Table 2 oxygen quoted_attributed and keeps the old :h= ids.
    context = _context_for_sibling_oxygen(
        context,
        tmp_path,
        extract_name=f"{source_id}.yaml",
        oxygen_id_contains="stolyarova_1996_table2_pO",
    )
    residuals, _ = score_store(context, engines=(Engine.OPENIMCC,))
    selected = [
        (residual, point)
        for residual in residuals
        if (
            point := score_mod._e15_residual_point(
                residual, context.observations.get(residual.reference)
            )
        ) is not None
        and point.series == "stolyarova_1996_table2_pCa_1933k"
    ]
    assert len(selected) == 22
    # d-488 removes the seven printed-pressure fallback rows from E15 while
    # preserving their numeric match/mismatch results in the flagged stratum.
    # d-460 adds h=337916c30ca0: Table 2 pCa whose in-cell sum is 11.05 Pa
    # against a 10 Pa limit. OpenIMCC still returns a number; the regime
    # notice preserves the printed band, so E15 keeps the row out.
    unverified_keys = {
        residual.reference.rsplit(":", 1)[-1]
        for residual, _point in selected
        if any(
            notice.kind is NoticeKind.UNVERIFIED_APPARATUS
            for notice in residual.notices
        )
    }
    excluded_uapp_keys = {
        residual.reference.rsplit(":", 1)[-1]
        for residual in residuals
        if residual.numeric is not None
        and residual.reference.startswith(f"{source_id}::stolyarova_1996_table2_pCa_1933k::")
        and score_mod._has_band_preserved_unverified_apparatus_flag(
            residual.notices
        )
    }
    assert unverified_keys == set()
    assert excluded_uapp_keys == {
        "h=15e3aebeca85",
        "h=1b65d2b9485a",
        "h=29181d3aa8bb",
        "h=306f8c55d11e",
        "h=337916c30ca0",
        "h=485a267bf37a",
        "h=63f27b05b715",
        "h=e37db2ee7220",
    }
    e15_residual = selected[0][0]
    e15_observation = context.observations[e15_residual.reference]
    assert (
        score_mod._e15_residual_point(
            replace(e15_residual, status=ResidualStatus.REFUSED), e15_observation
        )
        is None
    )
    assert (
        score_mod._e15_residual_point(
            replace(e15_residual, numeric=None), e15_observation
        )
        is None
    )
    points = tuple(point for _residual, point in selected)
    shape = score_mod._e15_level_shape_rows(points)[1]
    assert shape["x_axis"] == "x(CaO)"
    # t-1534 (742704443) labels Table 2's 55 calculated oxygen columns
    # quoted_attributed (eqs 7–9; d-110). resolve_source_oxygen commands that
    # printed cell pO as fO2. d-488 excludes the seven apparatus-flagged pCa
    # rows from this E15 population; the paper prints pressures, not slope.
    assert shape["slope_dex_per_x"].quantize(Decimal("0.01")) == Decimal("4.18")

    from simulator.battery.score import (
        _ScorePayloadAccumulator,
        residual_to_plain,
    )

    payloads = [residual_to_plain(residual) for residual in residuals]
    aggregate = _ScorePayloadAccumulator.from_rows(
        payloads, context=context, engines=(Engine.OPENIMCC,)
    )
    _assert_no_model_derived_e15_points(residuals, context)
    production_shape = next(
        row
        for row in score_mod._e15_level_shape_rows(aggregate.e15_points)
        if row["source"] == "stolyarova-1996-cao-alumina-silica-kems"
        and row["series"] == "stolyarova_1996_table2_pCa_1933k"
        and row["statistic"] == "shape"
    )
    assert production_shape["n"] == 22
    assert production_shape["population"] == "liquid"
    assert production_shape["x_axis"] == "x(CaO)"
    assert production_shape["slope_dex_per_x"].quantize(
        Decimal("0.01")
    ) == Decimal("4.18")
    assert (
        score_mod.FLAGGED_STRATUM_CELL_MATERIAL_INFERRED
        in production_shape["flags"]
    )

    si_axis_points = tuple(
        replace(
            point,
            x_axis="x(SiO2)",
            x=dict(
                context.observations[residual.reference]
                .point_conditions["composition"].state.value.components
            )["SiO2"],
        )
        for residual, point in selected
    )
    wrong_axis_shape = score_mod._e15_level_shape_rows(si_axis_points)[1]
    # d-488's eligible cohort on x(SiO2) yields -3.67 dex per unit fraction.
    assert wrong_axis_shape["slope_dex_per_x"].quantize(
        Decimal("0.01")
    ) == Decimal("-3.67")

    contested_payload = next(
        payload
        for payload in payloads
        if payload["reference"] == selected[0][0].reference
    )
    contested_payload = dict(contested_payload)
    contested_payload["notices"] = [
        *contested_payload["notices"],
        {
            "kind": NoticeKind.LIQUIDUS_POSITION_CONTESTED.value,
            "reason": "liquidus_position_contested:test",
        },
    ]
    report = score_mod._render_score_report_from_payloads_legacy(
        (*payloads, contested_payload),
        context=context,
        engines=(Engine.OPENIMCC,),
    )
    assert "## E15 level, shape, and activity pre-check" in report
    assert "| contested | stolyarova-1996-cao-alumina-silica-kems |" in report


def test_flagged_stratum_classifiers_agree_for_each_stratum() -> None:
    from simulator.battery.score import (
        FLAGGED_STRATUM_BINARY_COMPLEMENT_COMPOSITION,
        FLAGGED_STRATUM_OXIDE_FROM_ELEMENT_MASS_PERCENT_COMPOSITION,
        FLAGGED_STRATUM_CATALOGUE_COMPOSITION,
        FLAGGED_STRATUM_IMCC_COMPLEX_SATURATION,
        FLAGGED_STRATUM_LIQUIDUS_POSITION_CONTESTED,
        FLAGGED_STRATUM_APPROXIMATE_VALUE,
        FLAGGED_STRATUM_STATED_DEFAULT_FO2,
        FLAGGED_STRATUM_STATED_DEFAULT_TOTAL_PRESSURE,
        FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION,
        FLAGGED_STRATUM_REFERENCE_POLYMORPH_INFERRED,
        FLAGGED_STRATUM_SOURCE_FLAGGED_LESS_RELIABLE,
        FLAGGED_STRATUM_SOURCE_INTERNALLY_INCONSISTENT,
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
        _flagged_payload_strata,
        _is_flagged_stratum_notice,
        flagged_strata,
    )

    cases = (
        (
            FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
            NoticeKind.UNVERIFIED_APPARATUS,
            "apparatus_unverified:probe",
        ),
        (
            FLAGGED_STRATUM_CATALOGUE_COMPOSITION,
            NoticeKind.COMPOSITION_FROM_SAMPLE_CATALOG,
            "catalogue_composition:probe",
        ),
        (
            FLAGGED_STRATUM_BINARY_COMPLEMENT_COMPOSITION,
            NoticeKind.COMPOSITION_BINARY_COMPLEMENT,
            "composition_binary_complement:probe",
        ),
        (
            FLAGGED_STRATUM_OXIDE_FROM_ELEMENT_MASS_PERCENT_COMPOSITION,
            NoticeKind.COMPOSITION_OXIDE_FROM_ELEMENT_MASS_PERCENT,
            "composition_oxide_from_element_mass_percent: printed_oxide_sum_wt_percent=100.204223",
        ),
        (
            FLAGGED_STRATUM_SOURCE_INTERNALLY_INCONSISTENT,
            NoticeKind.SOURCE_DISAGREEMENT,
            "source_internally_inconsistent: probe",
        ),
        (
            FLAGGED_STRATUM_IMCC_COMPLEX_SATURATION,
            NoticeKind.IMCC_COMPLEX_SATURATION,
            "imcc_complex_saturation:probe",
        ),
        (
            FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION,
            NoticeKind.DERIVATION_USES_COMPILATION,
            "reference_converted_via_fusion;probe",
        ),
        (
            FLAGGED_STRATUM_REFERENCE_POLYMORPH_INFERRED,
            NoticeKind.DERIVATION_USES_COMPILATION,
            'reference_polymorph_inferred_stable_phase:{"phase": "quartz"}',
        ),
        (
            FLAGGED_STRATUM_SOURCE_FLAGGED_LESS_RELIABLE,
            NoticeKind.DERIVATION_USES_COMPILATION,
            "source_flagged_less_reliable:probe",
        ),
        (
            FLAGGED_STRATUM_LIQUIDUS_POSITION_CONTESTED,
            NoticeKind.LIQUIDUS_POSITION_CONTESTED,
            "liquidus_position_contested:probe",
        ),
        (
            FLAGGED_STRATUM_APPROXIMATE_VALUE,
            NoticeKind.APPROXIMATE_VALUE,
            "approximate_printed_value",
        ),
        (
            FLAGGED_STRATUM_STATED_DEFAULT_FO2,
            NoticeKind.FALLBACK,
            "stated_default_fo2: default=ambient air",
        ),
        (
            FLAGGED_STRATUM_STATED_DEFAULT_TOTAL_PRESSURE,
            NoticeKind.FALLBACK,
            "stated_default_total_pressure: default=1 atm",
        ),
    )
    for stratum, kind, reason in cases:
        notice = Notice(
            kind=kind,
            affected_quantities=(Quantity.P_PARTIAL,),
            reason=reason,
            origin=f"probe:{stratum}",
        )
        payload = {"notices": [{"kind": kind.value, "reason": reason}]}

        assert flagged_strata((notice,)) == (stratum,)
        assert _is_flagged_stratum_notice(notice) is True
        assert _flagged_payload_strata(payload) == (stratum,)


def test_flagged_stratum_classifiers_pin_order_and_combined_output() -> None:
    from simulator.battery.score import (
        FLAGGED_STRATUM_CALIBRATION_NOT_GROUNDED,
        FLAGGED_STRATUM_BINARY_COMPLEMENT_COMPOSITION,
        FLAGGED_STRATUM_OXIDE_FROM_ELEMENT_MASS_PERCENT_COMPOSITION,
        FLAGGED_STRATUM_CATALOGUE_COMPOSITION,
        FLAGGED_STRATUM_CELL_MATERIAL_INFERRED,
        FLAGGED_STRATUM_FIGURE_ONLY,
        FLAGGED_STRATUM_APPROXIMATE_VALUE,
        FLAGGED_STRATUM_IMCC_COMPLEX_SATURATION,
        FLAGGED_STRATUM_LIQUIDUS_POSITION_CONTESTED,
        FLAGGED_STRATUM_REACTIVE_CELL_NOT_MODELLED,
        FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION,
        FLAGGED_STRATUM_REFERENCE_POLYMORPH_INFERRED,
        FLAGGED_STRATUM_SOURCE_FLAGGED_LESS_RELIABLE,
        FLAGGED_STRATUM_SOURCE_INTERNALLY_INCONSISTENT,
        FLAGGED_STRATUM_STATED_DEFAULT_FO2,
        FLAGGED_STRATUM_STATED_DEFAULT_TOTAL_PRESSURE,
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
        _flagged_payload_strata,
        flagged_strata,
    )

    facts = (
        (NoticeKind.UNVERIFIED_APPARATUS, "calibration_not_grounded:probe"),
        (NoticeKind.UNVERIFIED_APPARATUS, "apparatus_unverified:probe"),
        (NoticeKind.CELL_MATERIAL_INFERRED, "cell_material_inferred:probe"),
        (NoticeKind.COMPOSITION_FROM_SAMPLE_CATALOG, "catalogue_composition:probe"),
        (
            NoticeKind.COMPOSITION_BINARY_COMPLEMENT,
            "composition_binary_complement:probe",
        ),
        (
            NoticeKind.COMPOSITION_OXIDE_FROM_ELEMENT_MASS_PERCENT,
            "composition_oxide_from_element_mass_percent: printed_oxide_sum_wt_percent=99.254073",
        ),
        (NoticeKind.SOURCE_DISAGREEMENT, "source_internally_inconsistent:probe"),
        (NoticeKind.FALLBACK, "stated_default_fo2: default=ambient air"),
        (NoticeKind.FALLBACK, "stated_default_total_pressure: default=1 atm"),
        (NoticeKind.IMCC_COMPLEX_SATURATION, "imcc_complex_saturation:probe"),
        (
            NoticeKind.DERIVATION_USES_COMPILATION,
            "reference_converted_via_fusion;probe",
        ),
        (
            NoticeKind.DERIVATION_USES_COMPILATION,
            'reference_polymorph_inferred_stable_phase:{"phase": "quartz"}',
        ),
        (
            NoticeKind.DERIVATION_USES_COMPILATION,
            "source_flagged_less_reliable:probe",
        ),
        (NoticeKind.FIGURE_ONLY, "figure_only:probe"),
        (NoticeKind.APPROXIMATE_VALUE, "approximate_printed_value"),
        (NoticeKind.REACTIVE_CELL_NOT_MODELLED, "reactive_cell_not_modelled:probe"),
        (
            NoticeKind.LIQUIDUS_POSITION_CONTESTED,
            "liquidus_position_contested:probe",
        ),
    )
    notices = tuple(
        Notice(
            kind=kind,
            affected_quantities=(Quantity.P_PARTIAL,),
            reason=reason,
            origin="ordered-pin",
        )
        for kind, reason in facts
    )
    expected = (
        FLAGGED_STRATUM_CALIBRATION_NOT_GROUNDED,
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
        FLAGGED_STRATUM_CELL_MATERIAL_INFERRED,
        FLAGGED_STRATUM_CATALOGUE_COMPOSITION,
        FLAGGED_STRATUM_BINARY_COMPLEMENT_COMPOSITION,
        FLAGGED_STRATUM_OXIDE_FROM_ELEMENT_MASS_PERCENT_COMPOSITION,
        FLAGGED_STRATUM_SOURCE_INTERNALLY_INCONSISTENT,
        FLAGGED_STRATUM_IMCC_COMPLEX_SATURATION,
        FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION,
        FLAGGED_STRATUM_REFERENCE_POLYMORPH_INFERRED,
        FLAGGED_STRATUM_SOURCE_FLAGGED_LESS_RELIABLE,
        FLAGGED_STRATUM_FIGURE_ONLY,
        FLAGGED_STRATUM_APPROXIMATE_VALUE,
        FLAGGED_STRATUM_REACTIVE_CELL_NOT_MODELLED,
        FLAGGED_STRATUM_LIQUIDUS_POSITION_CONTESTED,
        FLAGGED_STRATUM_STATED_DEFAULT_FO2,
        FLAGGED_STRATUM_STATED_DEFAULT_TOTAL_PRESSURE,
    )
    payload = {
        "notices": [
            {"kind": kind.value, "reason": reason} for kind, reason in facts
        ]
    }

    assert flagged_strata(notices) == expected
    assert _flagged_payload_strata(payload) == expected

    evidence_class_notice = Notice(
        kind=NoticeKind.FIGURE_ONLY,
        affected_quantities=(Quantity.P_PARTIAL,),
        reason="evidence_class:model_derived",
        origin="evidence-class-pin",
    )
    assert FLAGGED_STRATUM_FIGURE_ONLY not in flagged_strata(
        (evidence_class_notice,)
    )
    assert FLAGGED_STRATUM_FIGURE_ONLY not in _flagged_payload_strata(
        {
            "notices": [
                {
                    "kind": NoticeKind.FIGURE_ONLY.value,
                    "reason": "evidence_class:model_derived",
                }
            ]
        }
    )


def test_chang_derived_value_flag_is_reported_but_excluded_from_unflagged_headline(
    tmp_path: Path,
) -> None:
    from copy import deepcopy

    from simulator.battery.score import (
        FLAGGED_STRATUM_SOURCE_FLAGGED_LESS_RELIABLE,
        flagged_strata,
    )
    from tests.battery.test_migrate import _migrate_real_extract

    name = "chang-derge-1947-trans-aime-172-90-cao-sio2-emf.yaml"
    extract_path = Path(__file__).parents[2] / "data/literature/extracts" / name
    document = yaml.safe_load(extract_path.read_text(encoding="utf-8"))
    rows = document["species"]["SiO2"]["observations"]
    chang_row = next(
        row
        for row in rows
        if row["observation_id"] == "chang_derge_1947_t14_0045_1575"
    )
    synthetic_row = deepcopy(chang_row)
    synthetic_row["observation_id"] = "synthetic_flagged_activity"
    synthetic_row["values"]["flag"] = "synthetic_derived_activity_flag"
    rows.append(synthetic_row)
    migrated = _migrate_real_extract(tmp_path, name, extract_doc=document)

    context = ScoreContext(
        works=migrated.works,
        experiments=migrated.experiments,
        observations=migrated.observations,
        benches=migrated.benches,
        extract_review={"chang-derge-1947-trans-aime-172-90-cao-sio2-emf": "reviewed"},
    )
    cases = (
        (
            "chang_derge_1947_t14_0045_1575",
            "source_flagged_less_reliable: flag=activity_reference_temperature_assumed",
        ),
        (
            "synthetic_flagged_activity",
            "source_flagged_less_reliable: flag=synthetic_derived_activity_flag",
        ),
    )
    for suffix, expected_reason in cases:
        reference = next(
            row
            for row in migrated.observations.values()
            if row.observation_id.endswith(f"::{suffix}")
        )
        residual, _ = compile_residual(
            reference, Engine.INTERNAL_ANALYTICAL, context=context
        )
        assert any(notice.reason == expected_reason for notice in residual.notices), (
            expected_reason
        )
        assert FLAGGED_STRATUM_SOURCE_FLAGGED_LESS_RELIABLE in flagged_strata(
            residual.notices
        )
        assert residual.status is not ResidualStatus.REFUSED
        assert residual.numeric is not None
        unflagged_headline = score_mod._measured_residuals([residual], context)
        assert residual not in unflagged_headline
        assert len(unflagged_headline) == 0


def test_chang_flag_score_pin_detects_removed_migration_carry_through(
    tmp_path: Path, monkeypatch
) -> None:
    import simulator.battery.migrate as migrate_mod

    monkeypatch.setattr(
        migrate_mod,
        "_source_value_flag_notices",
        lambda *_args, **_kwargs: (),
    )
    with pytest.raises(
        AssertionError,
        match="source_flagged_less_reliable: flag=activity_reference_temperature_assumed",
    ):
        test_chang_derived_value_flag_is_reported_but_excluded_from_unflagged_headline(
            tmp_path
        )


def test_knudsen_absolute_flux_requires_orifice_area() -> None:
    exp = F.kems_experiment(orifice_area=None, clausing=None)
    assert exp.apparatus is not None
    exp = replace(
        exp,
        apparatus=replace(
            exp.apparatus,
            geometry=ApparatusGeometry(
                exposed_area_m2=Located(State.of(Decimal("1e-4"))),
            ),
        ),
    )
    gate = underdetermined_apparatus(exp, Quantity.MASS_LOSS_RATE)
    assert gate.passed is False
    assert gate.reason is RefusalReason.UNDERDETERMINED_APPARATUS
    missing = next(
        c.detail["missing"] for c in gate.checks if c.name == "geometry_determinants"
    )
    assert "orifice_area_m2" in missing


@pytest.mark.parametrize(
    "calibration",
    (
        {"standard": Located(State.of("Ag"))},
        {
            "standard": Located(
                State.of("Ag"),
                locator=F.loc(page=271),
                inference=Derivation(
                    "extract_inference", ("inferred=true",), (), "as_published"
                ),
            )
        },
    ),
)
def test_kems_calibration_requires_located_recorded_provenance(calibration) -> None:
    experiment = F.kems_experiment(
        orifice_area=None,
        clausing=None,
        kn=None,
        calibrated=False,
    )
    assert experiment.apparatus is not None
    experiment = replace(
        experiment,
        apparatus=replace(experiment.apparatus, calibration=calibration),
    )

    gate = underdetermined_apparatus(experiment, Quantity.P_PARTIAL)

    assert gate.passed is False
    assert gate.reason is RefusalReason.UNDERDETERMINED_APPARATUS
    assert gate.primary_check == "kems_calibration"
    check = next(item for item in gate.checks if item.name == "kems_calibration")
    assert check.detail["missing"] == ["calibration"]


def test_battery_score_script_runs_status_diff() -> None:
    src = Path("scripts/battery_score.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    called = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "status_diff_rows" in called


def test_studio_requires_host_environment_variable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts import battery_score

    monkeypatch.delenv("REGOLITH_STUDIO_HOST", raising=False)
    with pytest.raises(SystemExit) as exc_info:
        battery_score.main(["--studio"])

    assert exc_info.value.code == 2
    assert "REGOLITH_STUDIO_HOST" in capsys.readouterr().err


def test_studio_dispatch_uses_caller_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from scripts import battery_score

    monkeypatch.setenv("REGOLITH_STUDIO_HOST", "example-studio.invalid")
    monkeypatch.setattr(battery_score.socket, "gethostname", lambda: "laptop")
    # Dispatch passes the cache path as an argument. It must not publish or
    # clear the runner cache in this process. CI sets that variable on purpose.
    cache_before = os.environ.get("REGOLITH_ENGINE_CACHE")
    engine_cache_path = tmp_path / "engine-cache.sqlite"

    def record_host(
        _engines: list[str],
        _extra: list[str],
        *,
        engine_cache_path: Path | None,
        studio_host: str,
        output_directory: Path,
        remote_output_directory: Path,
    ):
        assert engine_cache_path == tmp_path / "engine-cache.sqlite"
        assert studio_host == "example-studio.invalid"
        assert output_directory.name
        assert remote_output_directory.parts
        raise RuntimeError("dispatch host recorded")

    # Host dispatch is the assertion. The full store load is a separate path
    # and exceeds the default process CPU budget on its own.
    monkeypatch.setattr(battery_score, "load_score_context", lambda _root: None)
    monkeypatch.setattr(battery_score, "_run_studio", record_host)
    with pytest.raises(RuntimeError, match="dispatch host recorded"):
        battery_score.main(
            [
                "--studio",
                "--engines",
                "magemin",
                "--engine-cache",
                str(engine_cache_path),
            ]
        )
    assert os.environ.get("REGOLITH_ENGINE_CACHE") == cache_before


def test_battery_score_wrapper_matches_direct_score_store(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    literature = tmp_path / "data" / "literature"
    works = literature / "works"
    observations = literature / "observations-v2"
    battery = tmp_path / "data" / "battery"
    works.mkdir(parents=True)
    observations.mkdir()
    battery.mkdir()
    work_name = (
        "94aef07ca77601ab38121f5c1f9ae3d4dad4a6404dab4bbcf595c56a9a049471.yaml"
    )
    shutil.copy2(
        repo_root / "data" / "literature" / "works" / work_name,
        works / work_name,
    )
    observation_name = "vacuum_pyrolysis_measurements.yaml"
    shutil.copy2(
        repo_root / "data" / "literature" / "observations-v2" / observation_name,
        observations / observation_name,
    )
    (battery / "migration-report.md").write_text(
        "\n".join(
            (
                "rows in: 1",
                "records out (observations): 1",
                "works: 1",
                "experiments: 1",
                "queue size: 0",
                "hard issues: 0",
            )
        )
        + "\n",
        encoding="utf-8",
    )
    (battery / "migration-queue.yaml").write_text("\n", encoding="utf-8")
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
            "test battery store",
        ],
        check=True,
    )

    source_id = "pomeroy_cardiff_2006_measurements"
    completed = subprocess.run(
        [
            sys.executable,
            str(repo_root / "scripts" / "battery_score.py"),
            "--root",
            str(tmp_path),
            "--engines",
            "internal-analytical",
            "--work",
            source_id,
            "--limit",
            "1",
            "--workers",
            "3",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr

    subset_residuals = tuple(
        (tmp_path / "data" / "battery" / "subsets").glob("*/residuals.jsonl")
    )
    assert len(subset_residuals) == 1
    wrapper_rows = tuple(
        json.loads(line)
        for line in subset_residuals[0].read_text(encoding="utf-8").splitlines()
        if line.strip()
    )
    wrapper_records = tuple(
        row for row in wrapper_rows if row.get("kind") != "battery_store_stamp"
    )

    engines = engines_from_names(["internal-analytical"])
    context = load_score_context(tmp_path)
    residuals, candidates = score_store(
        context,
        engines=engines,
        work_id=source_id,
        limit=1,
    )
    direct_records = tuple(
        json.loads(
            dumps_residual_line(residual, candidates.get(residual.candidate or ""))
        )
        for residual in residuals
    )
    assert wrapper_records == direct_records

    wrapper_digest = hashlib.sha256(
        "\n".join(
            json.dumps(
                record, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            for record in wrapper_records
        ).encode("utf-8")
    ).hexdigest()
    direct_digest = hashlib.sha256(
        "\n".join(
            json.dumps(
                record, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            for record in direct_records
        ).encode("utf-8")
    ).hexdigest()
    assert wrapper_digest == direct_digest


def test_status_diff_names_schema_axis_on_outcome_change() -> None:
    from simulator.battery.score import status_diff_rows

    diffs, unmapped = status_diff_rows(
        old_rows=[{"key": "old-a", "status": "match"}],
        new_rows=[{"key": "new-a", "status": "refused", "score_eligible": False}],
        key_map={"old-a": "new-a"},
    )
    assert unmapped == []
    assert len(diffs) == 1
    assert diffs[0]["old"] == "scored"
    assert diffs[0]["new"] == "refused"
    assert diffs[0]["axis"] == "score_eligible/admission/evidence/gate"

    match_flip, _ = status_diff_rows(
        old_rows=[{"key": "old-b", "status": "match"}],
        new_rows=[{"key": "new-b", "status": "mismatch", "score_eligible": True}],
        key_map={"old-b": "new-b"},
    )
    assert match_flip[0]["axis"] == "decision_band"
    assert match_flip[0]["old"] == "match"
    assert match_flip[0]["new"] == "mismatch"


def test_report_states_admission_alone_deaths_without_changing_the_rule() -> None:
    exp = F.tabulation_experiment()
    ident = F.o2_identity()
    admitted = F.observation(
        "o2-admitted",
        exp.experiment_id,
        ident,
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    pending = replace(
        admitted,
        observation_id="o2-pending",
        admission=replace(admitted.admission, status=AdmissionStatus.PENDING),
    )
    residual_admitted, _ = _compile(admitted, exp, _predict(Decimal("0"), ident))
    residual_pending, _ = _compile(pending, exp, _predict(Decimal("0"), ident))
    assert residual_admitted.score_eligible is True
    assert residual_pending.score_eligible is False
    assert residual_pending.status is ResidualStatus.NO_BAND
    assert residual_pending.numeric is not None
    assert residual_pending.exclusions == ("admission_admitted",)

    from simulator.battery.score import admission_census, render_score_report

    ctx = _context(F.work(), exp, admitted, pending)
    census = admission_census(
        (residual_admitted, residual_pending),
        context=ctx,
    )
    assert census["comparison_candidates_pending"] == 1
    assert census["comparison_candidates_admitted"] == 1
    assert census["residuals_admission_alone"] == 1
    assert census["unique_obs_admission_alone"] == 1
    report = render_score_report(
        (residual_admitted, residual_pending),
        context=ctx,
        engines=(Engine.INTERNAL_ANALYTICAL,),
    )
    assert "## Admission" in report
    assert "die on admission alone" in report
    assert "| residuals that die on admission alone | 1 |" in report
    assert "stay in the comparison set as diagnostics" in report
    assert "The admission rule is unchanged." in report


def test_non_thermo_quantities_keep_numeric_residual_without_invented_band() -> None:
    """Vapour / activity / alpha / yield keep residuals without a band."""

    from simulator.battery.score import populate_numeric

    for quantity in (
        Quantity.P_SAT,
        Quantity.P_PARTIAL,
        Quantity.ACTIVITY,
        Quantity.ACTIVITY_COEFFICIENT,
        Quantity.EVAPORATION_COEFFICIENT_ALPHA,
        Quantity.YIELD_FRACTION,
        Quantity.MASS_LOSS_FRACTION,
        Quantity.O2_YIELD,
    ):
        numeric, reason, detail = populate_numeric(
            quantity=quantity,
            candidate=Decimal("1"),
            reference=Decimal("1"),
            source_relation=SourceRelation.INDEPENDENT,
        )
        assert numeric is not None
        assert numeric.decision_band is None
        assert reason is None
        assert detail == {}

    thermo, reason, _ = populate_numeric(
        quantity=Quantity.DELTA_FG,
        candidate=Decimal("0"),
        reference=Decimal("0"),
        source_relation=SourceRelation.INDEPENDENT,
    )
    assert reason is None
    assert thermo is not None
    assert thermo.decision_band is None

    exp = F.tabulation_experiment()
    ident = F.psat_identity("Na")
    ref = F.observation(
        "na-psat-perfect",
        exp.experiment_id,
        ident,
        Decimal("0.1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    residual, _ = _compile(ref, exp, _predict(Decimal("0.1"), ident))
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.score_eligible is True
    assert residual.numeric is not None
    assert residual.numeric.decision_band is None
    assert residual.refusal is None


def test_unstated_printed_uncertainty_sets_a_band_and_notice() -> None:
    exp = F.tabulation_experiment()
    ident = F.psat_identity("Na")
    ref = replace(
        F.observation(
            "na-psat-sigma",
            exp.experiment_id,
            ident,
            Decimal("0.1"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="work-1",
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim={"sigma": "0.02"},
        ),
    )
    residual, _ = _compile(ref, exp, _predict(Decimal("0.2"), ident))
    assert residual.numeric is not None
    assert residual.numeric.metric_uncertainty == ref.uncertainty
    assert residual.numeric.value == Decimal(str(math.log10(2)))
    assert residual.numeric.decision_band is not None
    assert residual.numeric.decision_band.rule.startswith("printed_unstated:")
    assert any(
        notice.reason == "confidence_level_not_stated"
        and "field=sigma" in notice.band
        and "printed_width=0.02" in notice.band
        for notice in residual.notices
    )


def test_assumed_one_sigma_notice_reports_flipped_two_sigma_verdict() -> None:
    exp = F.tabulation_experiment()
    ident = F.psat_identity("Na")
    ref = replace(
        F.observation(
            "na-psat-unstated-plus-minus",
            exp.experiment_id,
            ident,
            Decimal("1"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="work-1",
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="± 0.01 Pa",
        ),
    )

    residual, _ = _compile(ref, exp, _predict(Decimal("1.015"), ident))

    assert residual.numeric is not None
    assert residual.refusal is None
    assert residual.status is ResidualStatus.MATCH
    notice = next(
        notice
        for notice in residual.notices
        if notice.reason == "uncertainty_confidence_level_assumed_1sigma"
    )
    assert notice.band is not None
    assert "two_sigma_reading_verdict=mismatch" in notice.band


def test_source_method_confidence_level_overrides_assumption() -> None:
    from simulator.battery.records import Locator, SourceMethodUncertainty

    exp = F.tabulation_experiment()
    ident = F.psat_identity("Na")
    ref = replace(
        F.observation(
            "na-psat-method-two-sigma",
            exp.experiment_id,
            ident,
            Decimal("1"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="work-1",
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="± 0.01 Pa",
        ),
    )
    method_uncertainty = SourceMethodUncertainty(
        value=Decimal("0.01"),
        meaning="two_sigma",
        quantity=Quantity.P_SAT,
        basis="absolute",
        quantity_basis="partial pressure in Pa",
        locator=Locator(
            page=2,
            paragraph="Methods",
            note="Reported ± uncertainties are two standard deviations.",
        ),
    )
    work = replace(
        F.work(), source_method_uncertainties={"work-1": method_uncertainty}
    )
    context = _context(work, exp, ref)

    residual, _ = compile_residual(
        ref,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        comparison_ids={ref.observation_id},
        prediction=_predict(Decimal("1.015"), ident),
    )

    assert residual.numeric is not None
    assert residual.numeric.decision_band is not None
    assert residual.numeric.decision_band.rule.startswith("printed_2sigma:")
    assert not any(
        notice.reason == "uncertainty_confidence_level_assumed_1sigma"
        for notice in residual.notices
    )


def test_headline_records_keep_tiers_separate_and_count_no_band() -> None:
    from simulator.battery.score import (
        headline_payload_records,
        headline_records,
        residual_to_plain,
    )

    exp = F.tabulation_experiment()
    measured_obs = F.observation(
        "headline-measured",
        exp.experiment_id,
        F.psat_identity("Na"),
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    compilation_obs = F.observation(
        "headline-compilation",
        exp.experiment_id,
        F.psat_identity("Na"),
        Decimal("1"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    ctx = replace(
        _context(F.work(), exp, measured_obs, compilation_obs),
        origins={compilation_obs.observation_id: "compilations-janaf/Na.yaml"},
    )
    band = DecisionBand(Decimal("0.1"), "dimensionless", "test")
    derived_band = DecisionBand(
        Decimal("0.1"),
        "dimensionless",
        "derived_scatter: source-only sigma=1.4826×MAD; n_sources=10; mad=0.01",
    )
    measured = F.residual(
        "headline-measured::p_sat::vapour::internal-analytical",
        measured_obs.observation_id,
        candidate="engine-measured",
        status=ResidualStatus.MATCH,
        rail=Rail.VAPOUR,
        score_eligible=True,
        numeric=ResidualNumeric(
            operation=MetricOperation.DEX,
            unit="dimensionless",
            value=Decimal("0.1"),
            decision_band=band,
        ),
    )
    no_band = replace(
        measured,
        key="headline-no-band::p_sat::vapour::internal-analytical",
        reference=measured_obs.observation_id,
        status=ResidualStatus.NO_BAND,
        score_eligible=False,
        numeric=ResidualNumeric(
            operation=MetricOperation.DEX,
            unit="dimensionless",
            value=Decimal("0.2"),
            decision_band=None,
        ),
    )
    compilation = F.residual(
        "headline-compilation::p_sat::vapour::internal-analytical",
        compilation_obs.observation_id,
        candidate="engine-compilation",
        status=ResidualStatus.MISMATCH,
        rail=Rail.VAPOUR,
        score_eligible=False,
        numeric=ResidualNumeric(
            operation=MetricOperation.DEX,
            unit="dimensionless",
            value=Decimal("0.3"),
            decision_band=derived_band,
        ),
    )
    records = headline_records(
        (measured, no_band, compilation),
        context=ctx,
        engines=(Engine.INTERNAL_ANALYTICAL,),
    )
    by_tier = {
        row["tier"]: row
        for row in records
        if row["rail"] == Rail.VAPOUR.value
        and row["engine"] == Engine.INTERNAL_ANALYTICAL.value
    }
    assert by_tier["measured"]["n"] == 2
    assert by_tier["measured"]["n_score_eligible"] == 1
    assert by_tier["measured"]["n_inside_band"] == 1
    assert by_tier["measured"]["band_width_dex"] == "0.1"
    assert by_tier["measured"]["n_no_band"] == 1
    assert by_tier["measured"]["match_rate"] == 1.0
    assert by_tier["compilation"]["n"] == 1
    assert by_tier["compilation"]["n_no_band"] == 0
    assert by_tier["compilation"]["rms_dex"] == "0.3"
    stratum = by_tier["compilation"]["decision_strata"][0]
    assert stratum["band_kind"] == "derived_scatter"
    assert stratum["band_derived_n"] == 10
    assert stratum["tail_out_count"] is None
    assert stratum["tail_in_count"] is None
    assert by_tier["compilation"]["match_rate_label"] == "band membership"
    payload_record = next(
        row
        for row in headline_payload_records(
            [residual_to_plain(compilation)],
            engines=(Engine.INTERNAL_ANALYTICAL,),
            observations=ctx.observations,
            origins=ctx.origins,
        )
        if row["tier"] == "compilation"
        and row["rail"] == Rail.VAPOUR.value
        and row["engine"] == Engine.INTERNAL_ANALYTICAL.value
    )
    payload_stratum = payload_record["decision_strata"][0]
    assert payload_stratum["band_kind"] == "derived_scatter"
    assert payload_stratum["band_derived_n"] == 10
    assert payload_stratum["tail_out_count"] is None
    assert payload_record["match_rate_label"] == "band membership"


def test_measured_engine_headline_counts_flags_refusals_and_native_rms() -> None:
    from simulator.battery.records import ResidualRefusal
    from simulator.battery.score import dumps_residual_line

    work = F.work()
    experiment = F.tabulation_experiment(work_id=work.work_id)
    observations = tuple(
        F.observation(
            f"headline-{name}",
            experiment.experiment_id,
            F.psat_identity("Na"),
            Decimal("1"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id=work.work_id,
        )
        for name in ("a", "b", "flagged", "refused")
    )
    context = _context(work, experiment, *observations)
    engine = Engine.INTERNAL_ANALYTICAL
    unit = "dimensionless"
    band = DecisionBand(Decimal("20"), unit, "fixture band")

    def measured(index: int, value: str) -> Residual:
        return F.residual(
            f"headline::{observations[index].observation_id}::{engine.value}",
            observations[index].observation_id,
            candidate="produced",
            status=ResidualStatus.MATCH,
            rail=Rail.VAPOUR,
            numeric=ResidualNumeric(MetricOperation.DEX, unit, Decimal(value), band),
        )

    flagged_notice = Notice(
        NoticeKind.OUT_OF_CERTIFIED_BAND,
        (Quantity.P_SAT,),
        "fixture outside certified domain",
        "engine:fixture",
    )
    residuals = (
        measured(0, "3"),
        measured(1, "4"),
        replace(measured(2, "10"), notices=(flagged_notice,)),
        F.residual(
            f"headline::{observations[3].observation_id}::{engine.value}",
            observations[3].observation_id,
            candidate="produced",
            status=ResidualStatus.REFUSED,
            rail=Rail.VAPOUR,
            refusal=ResidualRefusal(RefusalReason.UNSUPPORTED, {"reason": "unsupported"}),
        ),
    )
    row = next(
        row for row in measured_engine_rail_records(
            tuple(json.loads(dumps_residual_line(item)) for item in residuals),
            context=context,
            engines=(engine,),
        )
        if row["rail"] == Rail.VAPOUR.value
        and row["source_relation"] == SourceRelation.INDEPENDENT.value
        and row["candidates"]
    )
    assert row["engine"] == engine.value  # key attribution is resolved by _engine_of.
    assert row["candidates"] == 4
    assert row["numeric"] == 3
    assert row["certified_numeric"] == 2
    assert row["flagged_numeric"] == 1
    assert row["refused"] == 1
    assert row["refused_by_reason"] == {RefusalReason.UNSUPPORTED.value: 1}
    assert row["in_band"] == 3
    metric = row["metrics"][0]
    # RMS = sqrt((3² + 4²) / 2) = sqrt(12.5); the refused row is absent.
    assert Decimal(metric["certified"]["rms"]).quantize(Decimal("0.001")) == Decimal("3.536")
    assert metric["certified"]["median_abs"] == "3.5"
    assert metric["flagged"]["rms"] == "10"
    assert metric["flagged"]["median_abs"] == "10"
    assert metric["unit"] == "dex"
    assert metric["certified"]["n"] == 2
    assert metric["flagged"]["n"] == 1
    from scripts.battery_score import _measured_report

    report = _measured_report(
        {
            "store_revision": "fixture",
            "observation_store_sha256": "fixture",
            "wall_seconds": 0,
            "process_cpu_seconds": 0,
            "load_average": None,
            "engine_identities": {engine.value: {}},
            "records": [row],
        }
    )
    assert "certified RMS" in report and "flagged RMS" in report
    assert "population / source relation" in report
    assert "| 10 | 10 | unsupported=1 |" in report


def test_measured_engine_rail_records_group_source_relation() -> None:
    from simulator.battery.score import dumps_residual_line
    engine = Engine.INTERNAL_ANALYTICAL
    work = F.work()
    experiment = F.tabulation_experiment(work_id=work.work_id)
    training = F.observation(
        "relation-training",
        experiment.experiment_id,
        F.psat_identity("Na"),
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=work.work_id,
    )
    independent = replace(training, observation_id="relation-independent")
    context = _context(work, experiment, training, independent)
    numeric = ResidualNumeric(
        MetricOperation.DEX,
        "dimensionless",
        Decimal("1"),
        DecisionBand(Decimal("2"), "dimensionless", "fixture band"),
    )
    residuals = (
        replace(
            F.residual(
                f"relation::{training.observation_id}::{engine.value}",
                training.observation_id,
                candidate="produced",
                status=ResidualStatus.MATCH,
                rail=Rail.VAPOUR,
                numeric=numeric,
            ),
            source_relation=SourceRelation.TRAINING,
        ),
        replace(
            F.residual(
                f"relation::{independent.observation_id}::{engine.value}",
                independent.observation_id,
                candidate="produced",
                status=ResidualStatus.MATCH,
                rail=Rail.VAPOUR,
                numeric=replace(numeric, value=Decimal("100")),
            ),
            source_relation=SourceRelation.INDEPENDENT,
        ),
    )

    rows = [
        row
        for row in measured_engine_rail_records(
            tuple(json.loads(dumps_residual_line(item)) for item in residuals),
            context=context,
            engines=(engine,),
        )
        if row["rail"] == Rail.VAPOUR.value and row["candidates"]
    ]

    assert [(row["source_relation"], row["candidates"]) for row in rows] == [
        (SourceRelation.INDEPENDENT.value, 1),
        (SourceRelation.TRAINING.value, 1),
    ]


def test_paired_engine_rail_comparisons_include_all_shared_rows() -> None:
    rows = [
        {
            "rail": Rail.VAPOUR.value,
            "reference": "shared",
            "candidate_request": {"engine": "internal-analytical"},
            "numeric": {"operation": "dex", "value": "3"},
        },
        {
            "rail": Rail.VAPOUR.value,
            "reference": "internal-vaporock",
            "candidate_request": {"engine": "internal-analytical"},
            "numeric": {"operation": "dex", "value": "3"},
        },
        {
            "rail": Rail.VAPOUR.value,
            "reference": "shared",
            "candidate_request": {"engine": "openimcc"},
            "numeric": {"operation": "dex", "value": "1"},
        },
        {
            "rail": Rail.VAPOUR.value,
            "reference": "comparison-only",
            "candidate_request": {"engine": "vaporock"},
            "numeric": {"operation": "dex", "value": "100"},
        },
        {
            "rail": Rail.VAPOUR.value,
            "reference": "shared",
            "candidate_request": {"engine": "thermoengine"},
            "numeric": {"operation": "dex", "value": "2"},
        },
        {
            "rail": Rail.VAPOUR.value,
            "reference": "shared",
            "candidate_request": {"engine": "vaporock"},
            "numeric": {"operation": "dex", "value": "4"},
        },
        {
            "rail": Rail.VAPOUR.value,
            "reference": "internal-vaporock",
            "candidate_request": {"engine": "vaporock"},
            "numeric": {"operation": "dex", "value": "4"},
        },
        {
            "rail": Rail.REDOX.value,
            "reference": "redox-primary",
            "candidate_request": {"engine": "internal-analytical"},
            "numeric": {"operation": "dex", "value": "0.3"},
        },
        {
            "rail": Rail.REDOX.value,
            "reference": "redox-primary",
            "candidate_request": {"engine": "openimcc"},
            "numeric": {"operation": "dex", "value": "0.2"},
        },
    ]

    # Hand check: openimcc/VapoRock (4^2)=16, n=1, sqrt(16/1)=4;
    # internal/VapoRock (4^2+4^2)=32, n=2, sqrt(32/2)=4;
    # internal/ThermoEngine (2^2)=4, n=1, sqrt(4/1)=2.
    records = _paired_engine_rail_comparisons(
        rows,
        primary_engines=("openimcc", "internal-analytical"),
        comparison_engines=("vaporock", "thermoengine", "alphamelts", "magemin"),
        rails=(Rail.VAPOUR.value, Rail.REDOX.value),
    )
    by_key = {
        (record["rail"], record["primary_engine"]): record for record in records
    }

    assert by_key[(Rail.VAPOUR.value, "openimcc")] == {
        "rail": Rail.VAPOUR.value,
        "primary_engine": "openimcc",
        "comparisons": [
            {
                "engine": "thermoengine",
                "n_shared": 1,
                "outside_rms_dex": "2",
                "primary_rms_dex_on_shared": "1",
            },
            {
                "engine": "vaporock",
                "n_shared": 1,
                "outside_rms_dex": "4",
                "primary_rms_dex_on_shared": "1",
            },
        ],
    }
    assert by_key[(Rail.VAPOUR.value, "internal-analytical")] == {
        "rail": Rail.VAPOUR.value,
        "primary_engine": "internal-analytical",
        "comparisons": [
            {
                "engine": "vaporock",
                "n_shared": 2,
                "outside_rms_dex": "4",
                "primary_rms_dex_on_shared": "3",
            },
            {
                "engine": "thermoengine",
                "n_shared": 1,
                "outside_rms_dex": "2",
                "primary_rms_dex_on_shared": "3",
            },
        ],
    }
    for primary in ("openimcc", "internal-analytical"):
        assert by_key[(Rail.REDOX.value, primary)] == {
            "rail": Rail.REDOX.value,
            "primary_engine": primary,
            "comparisons": [],
        }


def test_residual_engine_observability_uses_scorer_domain_decisions() -> None:
    from simulator.battery.compilation_tier import _engine_thermo_quantities

    unsupported_thermo = {
        "rail": Rail.THERMOCHEMISTRY.value,
        "candidate_request": {
            "engine": Engine.ALPHAMELTS.value,
            "quantity": Quantity.H_MINUS_H298.value,
        },
        "refusal": {
            "reason": RefusalReason.UNSUPPORTED.value,
            "detail": {"reason": "quantity_not_predicted"},
        },
        "execution": {"state": ExecutionState.UNSUPPORTED.value},
    }
    assert Quantity.H_MINUS_H298 not in _engine_thermo_quantities(Engine.ALPHAMELTS)
    assert not _residual_engine_observable(unsupported_thermo)

    supported_thermo = {
        "rail": Rail.THERMOCHEMISTRY.value,
        "candidate_request": {
            "engine": Engine.THERMOENGINE.value,
            "quantity": Quantity.CP.value,
        },
        "refusal": {
            "reason": RefusalReason.UNSUPPORTED.value,
            "detail": {"reason": "quantity_not_predicted"},
        },
        "execution": {"state": ExecutionState.UNSUPPORTED.value},
    }
    assert Quantity.CP in _engine_thermo_quantities(Engine.THERMOENGINE)
    assert _residual_engine_observable(supported_thermo)

    for reason in (
        RefusalReason.IDENTITY_INCOMPLETE,
        RefusalReason.METRIC_DOMAIN,
    ):
        assert _residual_engine_observable(
            {
                "rail": Rail.REDOX.value,
                "candidate_request": {
                    "engine": Engine.INTERNAL_ANALYTICAL.value,
                    "quantity": Quantity.FE3_FE2_RATIO.value,
                },
                "execution": {"state": ExecutionState.NOT_PROBED.value},
                "refusal": {"reason": reason.value},
            }
        )

    assert not _residual_engine_observable(
        {
            "rail": Rail.VAPOUR.value,
            "candidate_request": {"engine": Engine.MAGEMIN.value},
            "refusal": {"reason": RefusalReason.UNSUPPORTED.value},
        }
    )
    assert not _residual_engine_observable(
        {
            "rail": Rail.MELT_ACTIVITY.value,
            "candidate_request": {"engine": Engine.MAGEMIN.value},
            "refusal": {"reason": RefusalReason.UNSUPPORTED.value},
        }
    )
    assert not _residual_engine_observable(
        {
            "rail": Rail.REDOX.value,
            "candidate_request": {"engine": Engine.ALPHAMELTS.value},
            "refusal": {
                "reason": RefusalReason.ENGINE_DOES_NOT_REPORT_FE_REDOX.value
            },
        }
    )
    assert _residual_engine_observable(
        {
            "rail": Rail.VAPOUR.value,
            "candidate_request": {"engine": Engine.VAPOROCK.value},
            "refusal": {"reason": RefusalReason.UNSUPPORTED.value},
        }
    )
    # Line 3,981,466 in the pinned battery archive: this is one of the 92
    # MAGEMin vapour refusals after equilibrate_cell ran.
    attempted_magemin_vapour = {
        "rail": Rail.VAPOUR.value,
        "candidate_request": {
            "engine": Engine.MAGEMIN.value,
            "channel": Engine.MAGEMIN.value,
            "quantity": Quantity.P_SAT.value,
        },
        "execution": {
            "state": "unsupported",
            "call_evidence": "equilibrate_cell:magemin:host=example-host:exit=None",
        },
        "refusal": {
            "reason": RefusalReason.UNSUPPORTED.value,
            "detail": {
                "engine_reason": "forbidden_species",
                "refusal_reason": "out_of_basis",
            },
        },
    }
    assert _residual_engine_observable(attempted_magemin_vapour)
    assert not _residual_engine_observable(
        {
            **attempted_magemin_vapour,
            "execution": {"state": "not_probed"},
        }
    )


def test_magemin_melt_activity_call_stays_observable() -> None:
    """A melt-activity run stays observable. An unasked unsupported refusal does not."""

    called = {
        "rail": Rail.MELT_ACTIVITY.value,
        "candidate_request": {"engine": Engine.MAGEMIN.value},
        "execution": {
            "state": "unsupported",
            "call_evidence": "equilibrate_cell:magemin:exit=None",
        },
        "refusal": {"reason": RefusalReason.UNSUPPORTED.value},
    }
    assert _residual_engine_observable(called)
    assert _residual_engine_observable(
        {
            **called,
            "refusal": {"reason": "unsupported_species"},
        }
    )
    # The domain gate refuses before a call. That refusal is still an
    # observation: the reason is metric_domain, not unsupported.
    assert _residual_engine_observable(
        {
            "rail": Rail.MELT_ACTIVITY.value,
            "candidate_request": {"engine": Engine.MAGEMIN.value},
            "execution": {"state": ExecutionState.NOT_PROBED.value},
            "refusal": {"reason": RefusalReason.METRIC_DOMAIN.value},
        }
    )
    for engine in (
        Engine.MAGEMIN,
        Engine.OPENIMCC,
        Engine.ALPHAMELTS,
        Engine.THERMOENGINE,
        Engine.INTERNAL_ANALYTICAL,
    ):
        for reason in (RefusalReason.UNSUPPORTED.value, "unsupported_species"):
            assert not _residual_engine_observable(
                {
                    "rail": Rail.MELT_ACTIVITY.value,
                    "candidate_request": {"engine": engine.value},
                    "refusal": {"reason": reason},
                }
            )


def test_alphamelts_invalid_activity_notice_reaches_typed_score_notice() -> None:
    """Kill mutation: drop_activity_repair_warnings_before_score_notices."""
    from types import SimpleNamespace

    from engines.alphamelts.domain import (
        _canonical_oxide_activity_map_with_notices,
    )
    from simulator.battery.score import (
        _match_reported_species_with_notices,
        cell_notices,
        match_reported_species,
    )
    from simulator.diagnostic_helpers.binary_pot_battery import (
        engine_flags_from_result,
    )

    activities = {'SiO2': 0.42, 'Al2O3': float('nan'), 'FeO': 0.0}
    oxide_activities, repair_warnings = (
        _canonical_oxide_activity_map_with_notices(activities)
    )
    assert oxide_activities == {'SiO2': 0.42}
    assert match_reported_species(
        'SiO2', activities, oxide_activity=True
    ) == ('SiO2', 0.42)
    matched, score_repair_warnings = _match_reported_species_with_notices(
        'SiO2', activities, oxide_activity=True
    )
    assert matched == ('SiO2', 0.42)
    assert score_repair_warnings == repair_warnings

    result = SimpleNamespace(warnings=repair_warnings, diagnostics={})
    raw_notices, _authority, _band = engine_flags_from_result(result)
    scored_notices = cell_notices(
        Quantity.ACTIVITY,
        Engine.ALPHAMELTS,
        SimpleNamespace(notices=raw_notices),
    )

    assert [notice.kind for notice in scored_notices] == [NoticeKind.INPUT_OMITTED] * 2
    assert [notice.reason for notice in scored_notices] == list(repair_warnings)
    assert all(notice.origin == 'engine:alphamelts' for notice in scored_notices)


def _hero_deck_score_row(
    *,
    rail: str,
    formula: str,
    quantity: str,
    composition: dict[str, object],
    residual_dex: Decimal,
    candidate_value: str,
    fO2_pa: str | None = None,
    engine: str = "openimcc",
) -> dict[str, object]:
    identity = {
        "composition": {"tag": "value", "value": composition},
        "fO2_Pa": (
            {"tag": "value", "value": fO2_pa}
            if fO2_pa is not None
            else {"tag": "unknown", "reason": "not reported"}
        ),
        "quantity": {"tag": "value", "value": quantity},
        "species": {"formula": formula},
        "temperature_K": {"tag": "value", "value": "1200"},
    }
    return {
        "candidate_request": {"engine": engine, "experiment_id": "deck-test"},
        "candidate_observation": {
            "engine": {"name": engine},
            "experiment_id": "deck-test",
            "identity": identity,
            "value": {"kind": "point", "point": candidate_value},
        },
        "execution": {"state": "produced"},
        "notices": [],
        "numeric": {
            "operation": "dex",
            "unit": "dimensionless",
            "value": str(residual_dex),
        },
        "rail": rail,
        "reference": "measured-row",
        "status": "no_band",
    }


def test_battery_hero_deck_scores_polymerisation_and_delta_iw() -> None:
    from simulator.oxygen_buffers import feo_iw_log10_fO2_bar

    composition = {
        "amount_basis": AmountBasis.MOLE_FRACTION.value,
        "components": [["MgO", "0.5"], ["SiO2", "0.5"]],
    }
    row = _hero_deck_score_row(
        rail=Rail.VAPOUR.value,
        formula="Fe",
        quantity="p_partial",
        composition=composition,
        residual_dex=Decimal("0.2"),
        candidate_value="2.5",
        fO2_pa="100000",
    )

    stored = F.observation(
        "measured-row",
        "deck-test-experiment",
        Identity(
            quantity=Quantity.P_PARTIAL,
            species=Species("Fe", Phase.G),
            temperature_K=State.of(Decimal("1200")),
            fO2_Pa=State.of(Decimal("100000")),
        ),
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="deck-test",
    )
    result = score_mod._battery_hero_deck_records(
        [row], observations={stored.observation_id: stored}
    )
    polymerisation = next(
        point for point in result["points"]
        if point["chart"] == "polymerisation"
    )
    redox = next(
        point for point in result["points"]
        if point["chart"] == "redox_sensitivity"
    )

    # MgSiO3 has two non-bridging oxygens per tetrahedral Si in the standard
    # oxide stoichiometry. The output is pinned by exact binary value.
    assert float(polymerisation["x_value"]).hex() == "0x1.0000000000000p+1"
    assert float(polymerisation["y_value"]).hex() == "0x1.999999999999ap-3"
    expected_delta_iw = -feo_iw_log10_fO2_bar(1200.0)
    assert float(redox["x_value"]).hex() == expected_delta_iw.hex()


def test_battery_hero_nbo_t_refuses_free_oxygen_beyond_four() -> None:
    def composition(cao: str, sio2: str) -> dict[str, object]:
        return {
            "amount_basis": AmountBasis.MOLE_FRACTION.value,
            "components": [["CaO", cao], ["SiO2", sio2]],
        }

    below_limit = score_mod._battery_hero_nbo_t(composition("0.5", "0.5"))
    orthosilicate = score_mod._battery_hero_nbo_t(
        composition(
            "0.6666666666666666666666666667",
            "0.3333333333333333333333333333",
        )
    )
    beyond_limit = score_mod._battery_hero_nbo_t(composition("0.75", "0.25"))

    assert below_limit == Decimal("2")
    assert orthosilicate == Decimal("4")
    assert beyond_limit.reason == "free_oxygen_beyond_orthosilicate"
    assert beyond_limit.detail == {"computed_value": Decimal("6")}

    over_orthosilicate_row = _hero_deck_score_row(
        rail=Rail.VAPOUR.value,
        formula="Fe",
        quantity="p_partial",
        composition=composition("0.75", "0.25"),
        residual_dex=Decimal("0.2"),
        candidate_value="2.5",
    )
    records = score_mod._battery_hero_deck_records([over_orthosilicate_row])
    assert not any(
        point["chart"] == "polymerisation" for point in records["points"]
    )
    assert records["axis_refusals"][
        (
            "polymerisation",
            "openimcc",
            "free_oxygen_beyond_orthosilicate",
        )
    ] == 1


def test_battery_hero_deck_scores_pO2_decade_and_measured_redox() -> None:
    from simulator.battery.score import compute_metric
    from simulator.oxygen_buffers import feo_iw_log10_fO2_bar

    composition = {
        "amount_basis": AmountBasis.MOLE_FRACTION.value,
        "components": [["SiO2", "0.5"], ["CaO", "0.5"]],
    }
    pO2_row = _hero_deck_score_row(
        rail=Rail.SIO_EVOLUTION.value,
        formula="SiO",
        quantity="p_partial",
        composition=composition,
        residual_dex=Decimal("0.125"),
        candidate_value="2.0",
        fO2_pa="1000",
    )
    sio_redox_row = _hero_deck_score_row(
        rail=Rail.SIO_EVOLUTION.value,
        formula="SiO",
        quantity="p_partial",
        composition=composition,
        residual_dex=Decimal("-0.25"),
        candidate_value="1.5",
        fO2_pa="100000",
    )
    sio_observations = {
        "sio-pO2-reference": F.observation(
            "sio-pO2-reference",
            "deck-sio-experiment",
            Identity(
                quantity=Quantity.P_PARTIAL,
                species=Species("SiO", Phase.G),
                temperature_K=State.of(Decimal("1200")),
                fO2_Pa=State.of(Decimal("1000")),
            ),
            Decimal("1"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="deck-test",
        ),
        "sio-redox-high-fo2": F.observation(
            "sio-redox-high-fo2",
            "deck-sio-experiment",
            Identity(
                quantity=Quantity.P_PARTIAL,
                species=Species("SiO", Phase.G),
                temperature_K=State.of(Decimal("1200")),
                fO2_Pa=State.of(Decimal("100000")),
            ),
            Decimal("1"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="deck-test",
        ),
    }
    pO2_row["reference"] = "sio-pO2-reference"
    sio_redox_row["reference"] = "sio-redox-high-fo2"
    dex = compute_metric(
        MetricOperation.DEX, Decimal("2.5"), Decimal("1.25")
    )
    assert dex is not None
    redox_row = _hero_deck_score_row(
        rail=Rail.REDOX.value,
        formula="Fe",
        quantity="fe3_fe2_ratio",
        composition=composition,
        residual_dex=dex,
        candidate_value="2.5",
        fO2_pa="20892.96130854039",
    )

    result = score_mod._battery_hero_deck_records(
        [pO2_row, sio_redox_row, redox_row],
        observations=sio_observations,
    )
    sio = next(
        point for point in result["points"]
        if point["chart"] == "sio_evolution"
    )
    cross = next(
        point for point in result["points"]
        if point["chart"] == "fo2_cross_comparison"
    )
    sio_redox = next(
        point for point in result["points"]
        if point["chart"] == "redox_sensitivity"
        and point["reference"] == "sio-redox-high-fo2"
    )

    assert sio["group_label"] == "10^-2–10^-1 bar"
    assert float(cross["x_value"]) == pytest.approx(1.25, rel=1e-15)
    assert float(cross["y_value"]).hex() == "0x1.4000000000000p+1"
    assert float(sio_redox["x_value"]).hex() == (
        -feo_iw_log10_fO2_bar(1200.0)
    ).hex()


def test_battery_hero_deck_uses_store_oxygen_request_for_axis() -> None:
    composition = {
        "amount_basis": AmountBasis.MOLE_FRACTION.value,
        "components": [["SiO2", "0.5"], ["MgO", "0.5"]],
    }
    oxygen_identity = Identity(
        quantity=Quantity.P_PARTIAL,
        species=Species("Fe", Phase.G),
        temperature_K=State.of(Decimal("1200")),
        fO2_Pa=State.of(Decimal("10")),
    )
    stored = F.observation(
        "store-oxygen-reference",
        "deck-oxygen-experiment",
        oxygen_identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="deck-test",
    )
    row = _hero_deck_score_row(
        rail=Rail.VAPOUR.value,
        formula="Fe",
        quantity=Quantity.P_PARTIAL.value,
        composition=composition,
        residual_dex=Decimal("0.2"),
        candidate_value="2.5",
        engine=Engine.OPENIMCC.value,
    )
    row["reference"] = stored.observation_id

    result = score_mod._battery_hero_deck_records(
        [row], observations={stored.observation_id: stored}
    )
    point = next(
        point for point in result["points"]
        if point["chart"] == "redox_sensitivity"
    )

    # The scorer's Po2Request converts 10 Pa to 1e-4 bar; do not trust the
    # deliberately absent fO2 on the residual candidate payload.
    expected = score_mod._battery_hero_delta_iw(Decimal("1200"), Decimal("10"))
    assert expected is not None
    assert float(point["x_value"]).hex() == float(expected).hex()
    assert Decimal(str(point["fO2_Pa"])) == Decimal("10")


def test_solved_effusion_po2_bar_keeps_its_binary_value() -> None:
    notice = Notice(
        kind=NoticeKind.SOURCE_DISAGREEMENT,
        affected_quantities=(Quantity.P_PARTIAL,),
        reason=(
            score_mod.OXYGEN_BALANCE_NOTICE_PREFIX
            + ' {"pO2_bar":2.747e-10}'
        ),
        origin=f"engine:{Engine.OPENIMCC.value}",
    )
    prediction = EnginePrediction(
        engine=Engine.OPENIMCC,
        channel="test",
        execution=Execution(state=ExecutionState.PRODUCED),
        notices=(notice,),
    )

    assert score_mod._solved_effusion_po2_bar(prediction).hex() == (
        "0x1.2e092d150c4aap-32"
    )


def test_battery_hero_deck_uses_solved_oxygen_balance_notice() -> None:
    from simulator.oxygen_buffers import feo_iw_log10_fO2_bar

    composition = {
        "amount_basis": AmountBasis.MOLE_FRACTION.value,
        "components": [["SiO2", "0.5"], ["MgO", "0.5"]],
    }
    oxygen_identity = Identity(
        quantity=Quantity.P_PARTIAL,
        species=Species("Fe", Phase.G),
        temperature_K=State.of(Decimal("1200")),
    )
    fe = F.observation(
        "solved-fe-reference",
        "deck-solved-oxygen-experiment",
        oxygen_identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="deck-test",
    )
    sio = F.observation(
        "solved-sio-reference",
        "deck-solved-oxygen-experiment",
        replace(
            oxygen_identity,
            species=Species("SiO", Phase.G),
        ),
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="deck-test",
    )
    solved_notice = {
        "kind": NoticeKind.SOURCE_DISAGREEMENT.value,
        "origin": f"engine:{Engine.OPENIMCC.value}",
        "reason": (
            score_mod.OXYGEN_BALANCE_NOTICE_PREFIX
            + ' {"kind":"fo2_oxygen_balance_effusion_solved",'
            + '"oxygen_condition_source":"openimcc_oxygen_balance_condition_only",'
            + '"pO2_bar":2.747e-10}'
        ),
    }
    fe_row = _hero_deck_score_row(
        rail=Rail.VAPOUR.value,
        formula="Fe",
        quantity=Quantity.P_PARTIAL.value,
        composition=composition,
        residual_dex=Decimal("0.2"),
        candidate_value="2.5",
    )
    sio_row = _hero_deck_score_row(
        rail=Rail.SIO_EVOLUTION.value,
        formula="SiO",
        quantity=Quantity.P_PARTIAL.value,
        composition=composition,
        residual_dex=Decimal("-0.25"),
        candidate_value="1.5",
    )
    fe_row["reference"] = fe.observation_id
    sio_row["reference"] = sio.observation_id
    fe_row["notices"] = [solved_notice]
    sio_row["notices"] = [solved_notice]

    result = score_mod._battery_hero_deck_records(
        [fe_row, sio_row],
        observations={fe.observation_id: fe, sio.observation_id: sio},
    )
    redox = next(
        point
        for point in result["points"]
        if point["chart"] == "redox_sensitivity"
    )
    evolution = next(
        point
        for point in result["points"]
        if point["chart"] == "sio_evolution"
    )
    pO2_bar = Decimal("2.747e-10")
    expected_delta_iw = pO2_bar.log10() - Decimal(
        str(feo_iw_log10_fO2_bar(1200.0, a_feo=1.0))
    )

    assert redox["oxygen_mode"] == "solved"
    assert redox["oxygen_source"] == "openimcc_oxygen_balance_condition_only"
    assert redox["oxygen_kind"] == "fo2_oxygen_balance_effusion_solved"
    assert float(redox["x_value"]).hex() == float(expected_delta_iw).hex()
    assert Decimal(str(redox["fO2_Pa"])) == pO2_bar * Decimal("1e5")
    assert evolution["oxygen_mode"] == "solved"
    assert evolution["oxygen_source"] == redox["oxygen_source"]
    assert evolution["oxygen_kind"] == redox["oxygen_kind"]
    assert evolution["group_label"] == "10^-10–10^-9 bar"


def test_battery_hero_residue_requires_typed_mass_loss_at_same_time() -> None:
    composition = {
        "amount_basis": AmountBasis.MOLE_FRACTION.value,
        "components": [["SiO2", "0.5"], ["MgO", "0.5"]],
    }
    temperature = State.of(Decimal("1200"))
    residue_identity = Identity(
        quantity=Quantity.RESIDUE_COMPONENT_COMPOSITION,
        species=Species("Fe", Phase.L),
        temperature_K=temperature,
    )
    mass_loss_identity = Identity(
        quantity=Quantity.MASS_LOSS_FRACTION,
        species=Species("Fe", Phase.G),
        temperature_K=temperature,
    )
    residue = F.observation(
        "residue-at-10-min",
        "deck-residue-experiment",
        residue_identity,
        Decimal("2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="deck-test",
    )
    other_residue = F.observation(
        "residue-at-20-min",
        "deck-residue-experiment",
        residue_identity,
        Decimal("3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="deck-test",
    )
    mass_loss = F.observation(
        "typed-mass-loss-at-10-min",
        "deck-residue-experiment",
        mass_loss_identity,
        Decimal("0.25"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="deck-test",
    )
    residue = replace(
        residue,
        point_conditions={
            **(residue.point_conditions or {}),
            "time_min": Located(State.of(Decimal("10"))),
        },
    )
    other_residue = replace(
        other_residue,
        point_conditions={
            **(other_residue.point_conditions or {}),
            "time_min": Located(State.of(Decimal("20"))),
        },
    )
    mass_loss = replace(
        mass_loss,
        point_conditions={"time_min": Located(State.of(Decimal("10")))},
    )
    rows = [
        _hero_deck_score_row(
            rail=Rail.RESIDUE_COMPOSITION.value,
            formula="Fe",
            quantity=Quantity.RESIDUE_COMPONENT_COMPOSITION.value,
            composition=composition,
            residual_dex=Decimal("0.125"),
            candidate_value="2",
            engine=Engine.INTERNAL_ANALYTICAL.value,
        ),
        _hero_deck_score_row(
            rail=Rail.RESIDUE_COMPOSITION.value,
            formula="Fe",
            quantity=Quantity.RESIDUE_COMPONENT_COMPOSITION.value,
            composition=composition,
            residual_dex=Decimal("-0.25"),
            candidate_value="3",
            engine=Engine.INTERNAL_ANALYTICAL.value,
        ),
    ]
    rows[0]["reference"] = residue.observation_id
    rows[1]["reference"] = other_residue.observation_id

    result = score_mod._battery_hero_deck_records(
        rows,
        observations={
            residue.observation_id: residue,
            other_residue.observation_id: other_residue,
            mass_loss.observation_id: mass_loss,
        },
    )
    points = [
        point for point in result["points"]
        if point["chart"] == "residue_composition"
    ]

    assert len(points) == 1
    assert float(points[0]["x_value"]).hex() == "0x1.0000000000000p-2"
    assert float(points[0]["y_value"]).hex() == "0x1.0000000000000p-3"
    assert result["axis_refusals"][
        ("residue_composition", Engine.INTERNAL_ANALYTICAL.value, "no recorded mass loss")
    ] == 1


def test_battery_hero_sweet_spot_scores_shared_mole_fraction_bins() -> None:
    mole_composition = {
        "amount_basis": AmountBasis.MOLE_FRACTION.value,
        "components": [["SiO2", "0.02"]],
    }
    assert _battery_hero_sio2_mole_fraction(mole_composition) == Decimal("0.02")
    assert _battery_hero_sio2_mole_fraction(
        {
            "amount_basis": AmountBasis.MASS_PERCENT.value,
            "components": [["SiO2", "2"]],
        }
    ) is None
    assert _battery_hero_sio2_mole_fraction(
        {
            "amount_basis": AmountBasis.MOLE_FRACTION.value,
            "components": [["SiO2", "1.01"]],
        }
    ) is None
    samples = [
        (Rail.VAPOUR.value, "openimcc", "100", mole_composition, "-1"),
        (Rail.VAPOUR.value, "openimcc", "199.9", mole_composition, "3"),
        (
            Rail.VAPOUR.value,
            "openimcc",
            "200",
            {
                "amount_basis": AmountBasis.MOLE_FRACTION.value,
                "components": [["SiO2", "0.05"]],
            },
            "6",
        ),
        (
            Rail.VAPOUR.value,
            "openimcc",
            "199",
            {
                "amount_basis": AmountBasis.MASS_PERCENT.value,
                "components": [["SiO2", "0.02"]],
            },
            "100",
        ),
        (
            Rail.VAPOUR.value,
            "vaporock",
            "500",
            {
                "amount_basis": AmountBasis.MOLE_FRACTION.value,
                "components": [["FeO", "1"]],
            },
            "-7",
        ),
        (
            Rail.VAPOUR.value,
            "vaporock",
            "500",
            {
                "amount_basis": AmountBasis.MOLE_FRACTION.value,
                "components": [["FeO", "1"]],
            },
            "-1",
        ),
        (
            Rail.VAPOUR.value,
            "vaporock",
            "500",
            {
                "amount_basis": AmountBasis.MOLE_FRACTION.value,
                "components": [["FeO", "1"]],
            },
            "-3",
        ),
        (
            Rail.VAPOUR.value,
            "vaporock",
            "600",
            {
                "amount_basis": AmountBasis.MOLE_FRACTION.value,
                "components": [["SiO2", "1"]],
            },
            "-8",
        ),
    ]

    records = _battery_hero_sweet_spot_records(samples)
    openimcc_cell = next(
        row
        for row in records
        if row["engine"] == "openimcc"
        and row["temperature_lower_K"] == "100"
        and row["sio2_lower"] == "0.00"
    )
    assert openimcc_cell["n"] == 2
    assert Decimal(str(openimcc_cell["median_abs_dex"])) == Decimal("2")
    assert openimcc_cell["color_eligible"] is False

    boundary_cell = next(
        row
        for row in records
        if row["engine"] == "openimcc"
        and row["temperature_lower_K"] == "200"
        and row["sio2_lower"] == "0.05"
    )
    assert boundary_cell["n"] == 1
    assert Decimal(str(boundary_cell["median_abs_dex"])) == Decimal("6")

    shared_empty_cell = next(
        row
        for row in records
        if row["engine"] == "openimcc"
        and row["temperature_lower_K"] == "500"
        and row["sio2_lower"] == "0.95"
    )
    assert shared_empty_cell["n"] == 0
    assert shared_empty_cell["median_abs_dex"] is None
    zero_sio2_cell = next(
        row
        for row in records
        if row["engine"] == "vaporock"
        and row["temperature_lower_K"] == "500"
        and row["sio2_lower"] == "0.00"
    )
    assert zero_sio2_cell["n"] == 3
    assert Decimal(str(zero_sio2_cell["median_abs_dex"])) == Decimal("3")
    assert zero_sio2_cell["color_eligible"] is True
    upper_boundary_cell = next(
        row
        for row in records
        if row["engine"] == "vaporock"
        and row["temperature_lower_K"] == "600"
        and row["sio2_lower"] == "0.95"
    )
    assert upper_boundary_cell["n"] == 1
    assert Decimal(str(upper_boundary_cell["median_abs_dex"])) == Decimal("8")
    assert upper_boundary_cell["color_eligible"] is False
    openimcc_temperature_bins = {
        (row["temperature_lower_K"], row["temperature_upper_K"])
        for row in records
        if row["engine"] == "openimcc"
    }
    vaporock_temperature_bins = {
        (row["temperature_lower_K"], row["temperature_upper_K"])
        for row in records
        if row["engine"] == "vaporock"
    }
    assert openimcc_temperature_bins == vaporock_temperature_bins


@pytest.mark.parametrize(
    ("formula", "is_alkali_salt"),
    [("Na", False), ("Na2O", False), ("NaCl", True), ("K2SO4", True)],
)
def test_battery_hero_alkali_salt_facets_require_a_salt_anion(
    formula: str, is_alkali_salt: bool
) -> None:
    assert (
        "minor:alkali_salts" in _battery_hero_minor_foulant_facets(formula)
    ) is is_alkali_salt


def test_measured_headline_mode_serializes_typed_residuals_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import simulator.battery.score as score_mod
    from scripts import battery_score

    work = F.work()
    experiment = F.tabulation_experiment(work_id=work.work_id)
    reference = F.observation(
        "measured-headline-mode",
        experiment.experiment_id,
        F.psat_identity("Na"),
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=work.work_id,
    )
    candidate_observation = F.observation(
        "synthetic-predicted-observation",
        experiment.experiment_id,
        F.psat_identity("Na"),
        Decimal("2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=work.work_id,
    )
    context = _context(work, experiment, reference, candidate_observation)
    residual = F.residual(
        f"headline::{reference.observation_id}::{Engine.INTERNAL_ANALYTICAL.value}",
        reference.observation_id,
        candidate=candidate_observation.observation_id,
        status=ResidualStatus.MATCH,
        rail=Rail.VAPOUR,
        numeric=ResidualNumeric(
            MetricOperation.ABSOLUTE,
            "Pa",
            Decimal("7"),
            DecisionBand(Decimal("2"), "Pa", "fixture certified band"),
        ),
    )
    root = tmp_path / "small-store"
    battery = root / "data" / "battery"
    (root / "data" / "literature" / "observations-v2").mkdir(parents=True)
    battery.mkdir(parents=True)
    (battery / "migration-report.md").write_text(
        "rows in: 1\nrecords out (observations): 1\nworks: 1\nexperiments: 1\n"
        "queue size: 0\nhard issues: 0\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "--quiet", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "data"], check=True)
    subprocess.run(
        [
            "git", "-C", str(root), "-c", "user.name=Fixture",
            "-c", "user.email=fixture@example.invalid", "commit", "--quiet",
            "-m", "fixture store",
        ],
        check=True,
    )
    monkeypatch.setattr(battery_score, "load_score_context", lambda _root: context)
    def score_fixture(store_context, *, engines, _stream, **_kwargs):
        _stream.append(residual, reference)
        _stream.finalize(context=store_context, engines=engines)
        return (), {}, []

    monkeypatch.setattr(score_mod, "_score_store_with_decisions", score_fixture)
    monkeypatch.setattr(battery_score, "_observation_store_hash", lambda _root: "fixture")

    result = battery_score.main(
        [
            "--measured-headline",
            "--root", str(root),
            "--engines", Engine.INTERNAL_ANALYTICAL.value,
        ]
    )

    assert result == 0
    jsonl = (battery / "residuals.jsonl").read_text(encoding="utf-8").splitlines()
    serialized = [json.loads(line) for line in jsonl]
    assert len(serialized) == 2  # store stamp plus the real residual serializer row
    assert serialized[1]["reference"] == reference.observation_id
    summary = json.loads((battery / "score-summary.json").read_text(encoding="utf-8"))
    assert summary["kind"] == "measured_engine_accuracy_headline"
    assert summary["records"]
    history = [
        json.loads(line)
        for line in (battery / "score-history.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(history) == 1 and history[0]["kind"] == summary["kind"]
    report = (battery / "score-report.md").read_text(encoding="utf-8")
    assert "certified RMS" in report and "flagged RMS" in report
    assert "7" in report


def test_score_history_replaces_same_store_revision(tmp_path: Path) -> None:
    from scripts.battery_score import _replace_history_revision

    path = tmp_path / "score-history.jsonl"
    first = {"store_revision": "abc", "observation_store_sha256": "hash", "run": 1}
    replacement = {**first, "run": 2}
    other = {"store_revision": "def", "observation_store_sha256": "other", "run": 3}
    _replace_history_revision(path, first)
    _replace_history_revision(path, other)
    _replace_history_revision(path, replacement)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert rows == [other, replacement]


def test_compilation_series_does_not_change_empirical_headline() -> None:
    from simulator.battery.score import ENGINE_CHANNELS, headline_rows

    engine = Engine.INTERNAL_ANALYTICAL
    experiment = F.tabulation_experiment()
    identity = F.oxide_identity(
        "Na2O",
        Phase.L,
        T_K=Decimal("2200"),
        metal_formula="Na",
    )
    measured = F.observation(
        "empirical-na2o",
        experiment.experiment_id,
        identity,
        Decimal("-3.886"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-measured-source",
    )
    series = F.observation(
        "compilation-na2o-series",
        experiment.experiment_id,
        replace(identity, temperature_K=State.unknown("series")),
        Decimal("0"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    series = replace(
        series,
        value=Value(
            ValueKind.SERIES,
            series=(
                (Decimal("2100"), Decimal("-4")),
                (Decimal("2200"), Decimal("-3.886")),
            ),
        ),
    )
    measured_context = _context(F.work(), experiment, measured)
    combined_context = replace(
        _context(F.work(), experiment, measured, series),
        origins={series.observation_id: "compilations-janaf/janaf-Na.yaml"},
    )

    def predict(engine, reference, **kwargs):
        del kwargs
        return EnginePrediction(
            engine,
            ENGINE_CHANNELS[engine],
            Execution(state=ExecutionState.PRODUCED, call_evidence="synthetic"),
            value=reference.value.point,
            unit=QUANTITY_UNITS[Quantity.DELTA_FG],
            identity=reference.identity,
        )

    measured_residuals, _ = score_store(
        measured_context,
        engines=(engine,),
        predict=predict,
    )
    combined_residuals, _ = score_store(
        combined_context,
        engines=(engine,),
        predict=predict,
    )
    before = headline_rows(
        measured_residuals,
        context=measured_context,
        tier="measured",
        engines=(engine,),
    )
    after = headline_rows(
        combined_residuals,
        context=combined_context,
        tier="measured",
        engines=(engine,),
    )
    assert before == after
    thermochemistry = next(
        row
        for row in after
        if row["rail"] == Rail.THERMOCHEMISTRY.value
        and row["engine"] == engine.value
    )
    assert (
        thermochemistry["n_candidates"],
        thermochemistry["n_scored"],
        thermochemistry["n_inside_band"],
    ) == (1, 1, 0)


def test_pyrolysis_yield_keeps_residual_without_robinot_floor() -> None:
    """n=2 same-rig O2 scatter is not a sourced agreement band."""

    from simulator.battery.score import decision_band_for, populate_numeric

    for quantity in (
        Quantity.YIELD_FRACTION,
        Quantity.O2_YIELD,
        Quantity.MASS_LOSS_FRACTION,
        Quantity.MASS_LOSS_FRACTION_VS_T,
        Quantity.EVOLVED_GAS_YIELD,
    ):
        assert decision_band_for(quantity, SourceRelation.INDEPENDENT) is None
        numeric, reason, detail = populate_numeric(
            quantity=quantity,
            candidate=Decimal("0.0105"),
            reference=Decimal("0.0105"),
            source_relation=SourceRelation.INDEPENDENT,
        )
        assert numeric is not None
        assert numeric.decision_band is None
        assert reason is None
        assert detail == {}


def test_vapour_rail_is_only_vapour_pressures() -> None:
    """Isotope and ion ratios, and Zn/Cu/Mg alphas, do not borrow a rail."""

    from simulator.battery.score import no_headline_rail_reason, rail_for_quantity

    for quantity in (Quantity.P_SAT, Quantity.P_PARTIAL, Quantity.P_REFERENCE):
        assert rail_for_quantity(quantity, species_formula="Na") is Rail.VAPOUR
        assert rail_for_quantity(quantity, species_formula="SiO") is Rail.SIO_EVOLUTION
        assert rail_for_quantity(quantity, species_formula="SiO2") is Rail.SIO_EVOLUTION
    assert rail_for_quantity(None) is None
    assert no_headline_rail_reason(None) == "quantity_unknown"
    for quantity in (
        Quantity.ISOTOPE_DELTA,
        Quantity.ION_INTENSITY_RATIO,
        Quantity.ION_INTENSITY,
    ):
        assert rail_for_quantity(quantity, species_formula="Si") is None
        assert no_headline_rail_reason(quantity) == "not_a_vapour_quantity"
    for formula in ("Zn", "Cu", "Mg"):
        rail = rail_for_quantity(
            Quantity.EVAPORATION_COEFFICIENT_ALPHA, species_formula=formula
        )
        assert rail is None
        assert rail is not Rail.SIO_EVOLUTION
        assert rail is not Rail.VAPOUR
    assert (
        no_headline_rail_reason(Quantity.EVAPORATION_COEFFICIENT_ALPHA)
        == "non_alkali_kinetic"
    )
    assert (
        rail_for_quantity(
            Quantity.EVAPORATION_COEFFICIENT_ALPHA, species_formula="SiO"
        )
        is Rail.SIO_EVOLUTION
    )
    assert (
        rail_for_quantity(Quantity.MASS_LOSS_RATE, species_formula="Na")
        is Rail.ALKALI_SHUTTLE
    )
    assert rail_for_quantity(Quantity.MASS_LOSS_RATE, species_formula="Zn") is None
    assert rail_for_quantity(Quantity.VISCOSITY) is None
    assert no_headline_rail_reason(Quantity.VISCOSITY) == "no_headline_rail:viscosity"


_SAMPLE_PHASE_NOT_MELT_OBSERVABLE = "sample_phase_not_melt_activity_observable"


def _oxide_activity_at_sample_phase(
    phase: Phase | State,
    *,
    quantity: Quantity = Quantity.ACTIVITY,
    observation_id: str = "sample-phase-activity",
) -> tuple[object, Observation]:
    """Al2O3 activity in a CaO–Al2O3 melt, with the sample phase replaced.

    The reference endmember stays liquid, so a phase gate is the only thing
    that can keep a crystalline sample off the melt engines.
    """

    experiment = F.tabulation_experiment()
    composition = Composition(
        basis="ordered_complete_mole_inventory",
        components=(("CaO", Decimal("0.5")), ("Al2O3", Decimal("0.5"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    identity = F.activity_identity(
        formula="Al2O3",
        component_basis="Al2O3",
        composition=composition,
    )
    polymorph = (
        State.unknown("source does not state polymorph")
        if phase is Phase.CR
        else State.not_applicable("not crystal")
    )
    identity = replace(
        identity,
        quantity=quantity,
        species=Species("Al2O3", phase, polymorph=polymorph),
    )
    reference = F.observation(
        observation_id,
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="sample-phase-activity",
    )
    return experiment, reference


def _score_sample_phase_activity(reference, experiment):
    calls: list[str] = []

    def predict(engine, obs, **_kwargs):
        calls.append(obs.observation_id)
        return _predict(Decimal("0.4"), obs.identity)

    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference),
        comparison_ids={reference.observation_id},
        predict=predict,
    )
    return residual, calls


@pytest.mark.parametrize(
    "quantity",
    (Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT),
)
def test_crystalline_sample_activity_is_refused_not_a_melt_miss(
    quantity: Quantity,
) -> None:
    """A crystalline solid solution is not an observable of a melt engine."""

    experiment, reference = _oxide_activity_at_sample_phase(
        Phase.CR,
        quantity=quantity,
        observation_id=f"spinel-ss-{quantity.value}",
    )
    residual, calls = _score_sample_phase_activity(reference, experiment)

    assert calls == []
    assert residual.rail is Rail.MELT_ACTIVITY
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.score_eligible is False
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.UNSUPPORTED
    assert residual.refusal.detail["reason"] == _SAMPLE_PHASE_NOT_MELT_OBSERVABLE
    assert residual.refusal.detail["sample_phase"] == Phase.CR.value
    assert residual.refusal.detail["quantity"] == quantity.value
    assert _residual_engine_observable(residual_to_plain(residual)) is False

    if quantity is Quantity.ACTIVITY:
        direct = predict_with_engine(Engine.INTERNAL_ANALYTICAL, reference)
        assert direct.value is None
        assert direct.refusal_reason is RefusalReason.UNSUPPORTED
        assert direct.refusal_detail["reason"] == _SAMPLE_PHASE_NOT_MELT_OBSERVABLE
        assert direct.execution.state is ExecutionState.NOT_PROBED
        assert direct.execution.call_evidence is None


def test_crystalline_malformed_composition_is_invalid_source() -> None:
    """A malformed activity print stays INVALID_SOURCE on a crystal sample.

    ``run_validity_gates`` does not read that composition. The activity
    contract does, and its source refusal wins over the phase refusal.
    The predictor is still not called.
    """

    experiment, reference = _oxide_activity_at_sample_phase(
        Phase.CR,
        observation_id="crystal-malformed-composition",
    )
    reference = replace(
        reference,
        point_conditions={
            **(reference.point_conditions or {}),
            "composition": Located(State.unknown("malformed declared amount")),
        },
    )
    residual, calls = _score_sample_phase_activity(reference, experiment)

    assert calls == []
    assert residual.rail is Rail.MELT_ACTIVITY
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.score_eligible is False
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.INVALID_SOURCE
    assert residual.refusal.detail["reason"] == RefusalReason.INVALID_SOURCE.value
    assert residual.refusal.detail.get("reason") != _SAMPLE_PHASE_NOT_MELT_OBSERVABLE
    (gap,) = residual.refusal.detail["gaps"]
    assert gap["waypoint"] == "normalized_composition"
    assert gap["reason"] == "unsupported_print_form"
    assert gap["missing"] == [
        f"observation[{reference.observation_id}].point_conditions.composition"
    ]


@pytest.mark.parametrize(
    "phase",
    (Phase.L, Phase.GLASS, Phase.SUPERCOOLED_L),
)
def test_melt_like_sample_activity_stays_on_the_melt_activity_rail(
    phase: Phase,
) -> None:
    """Liquid, glass, and supercooled liquid stay comparable melt activities."""

    experiment, reference = _oxide_activity_at_sample_phase(
        phase,
        observation_id=f"melt-like-{phase.value}",
    )
    residual, calls = _score_sample_phase_activity(reference, experiment)

    assert calls == [reference.observation_id]
    assert residual.rail is Rail.MELT_ACTIVITY
    assert residual.numeric is not None
    assert residual.status is not ResidualStatus.REFUSED


def test_unknown_sample_phase_activity_stays_on_the_melt_activity_rail() -> None:
    """An untyped phase is not a crystalline-sample statement.

    Identity comparison already refuses an unknown species phase, so the
    row is not a numeric melt miss. The phase gate must leave that refusal
    in place rather than reclassifying it.
    """

    experiment, reference = _oxide_activity_at_sample_phase(
        State.unknown("source does not state phase"),
        observation_id="unknown-sample-phase-activity",
    )
    residual, calls = _score_sample_phase_activity(reference, experiment)

    assert calls == [reference.observation_id]
    assert residual.rail is Rail.MELT_ACTIVITY
    assert residual.numeric is None
    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_UNKNOWN
    assert "species.phase" in residual.refusal.detail["fields"]
    assert residual.refusal.detail.get("reason") != _SAMPLE_PHASE_NOT_MELT_OBSERVABLE
    assert _residual_engine_observable(residual_to_plain(residual)) is True


_SAMPLE_PHASE_CRYSTALLINE_VS_LIQUID = "sample_phase_crystalline_vs_liquid_engine"


def _vapour_over_sample_form(form: str):
    """Mg partial pressure over a sample whose form token is ``form``.

    Tabulation keeps the effusion gate from firing, so a melt sample and
    a non-liquid engine reach the stub predictor. The gas species stays
    Phase.G; the sample phase is only the experiment form.
    """

    base = F.tabulation_experiment()
    experiment = replace(
        base, sample=replace(base.sample, form=F.located(form))
    )
    composition = Composition(
        basis="ordered_complete_mole_inventory",
        components=(("MgO", Decimal("0.5")), ("Al2O3", Decimal("0.5"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    identity = replace(
        F.psat_identity("Mg", T_K=Decimal("2100")),
        quantity=Quantity.P_PARTIAL,
        composition=State.of(composition),
        fO2_Pa=State.of(Decimal("1e-3")),
        total_pressure_Pa=State.of(Decimal("1e-6")),
        reservoir=State.unknown("source condensed reservoir not grounded"),
    )
    reference = F.observation(
        "spinel-vapour-mg",
        experiment.experiment_id,
        identity,
        Decimal("1e-5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="spinel-vapour",
    )
    return experiment, reference


def _score_sample_phase_vapour(reference, experiment, engine):
    calls: list[str] = []

    def predict(engine_arg, obs, **_kwargs):
        calls.append(obs.observation_id)
        produced = _predict(Decimal("2e-5"), obs.identity)
        return replace(produced, engine=engine_arg)

    residual, _candidate = compile_residual(
        reference,
        engine,
        context=_context(F.work(), experiment, reference),
        comparison_ids={reference.observation_id},
        predict=predict,
    )
    return residual, calls


_LIQUID_MODEL_SUBSOLIDUS_SAMPLE = "liquid_model_vs_subsolidus_sample"


def test_solid_sample_vapour_notice_preserves_numeric_score_and_headline() -> None:
    experiment, reference = _vapour_over_sample_form("solid")
    baseline_experiment = replace(
        experiment, sample=replace(experiment.sample, form=None)
    )

    residual, calls = _score_sample_phase_vapour(
        reference, experiment, Engine.INTERNAL_ANALYTICAL
    )
    baseline, baseline_calls = _score_sample_phase_vapour(
        reference, baseline_experiment, Engine.INTERNAL_ANALYTICAL
    )

    assert calls == baseline_calls == [reference.observation_id]
    assert residual.numeric is not None
    assert residual.numeric == baseline.numeric
    (notice,) = tuple(
        notice
        for notice in residual.notices
        if notice.reason == _LIQUID_MODEL_SUBSOLIDUS_SAMPLE
    )
    assert notice.kind is NoticeKind.ENGINE_MODEL_CAVEAT
    assert notice.affected_quantities == (Quantity.P_PARTIAL,)
    assert residual.status is baseline.status is ResidualStatus.NO_BAND
    assert residual.score_eligible is baseline.score_eligible
    assert score_mod.flagged_strata(residual.notices) == score_mod.flagged_strata(
        baseline.notices
    )
    headline_with_notice = score_mod._headline_payload_admits(
        residual_to_plain(residual), tier="measured"
    )
    headline_without_notice = score_mod._headline_payload_admits(
        residual_to_plain(baseline), tier="measured"
    )
    assert headline_without_notice is True
    assert headline_with_notice is headline_without_notice


@pytest.mark.parametrize(
    ("engine", "expected_notice"),
    (
        (Engine.VAPOROCK, True),
        (Engine.OPENIMCC, True),
        (Engine.INTERNAL_ANALYTICAL, True),
        (Engine.ALPHAMELTS, False),
    ),
)
def test_subsolidus_notice_is_scoped_to_single_liquid_engines(
    engine: Engine, expected_notice: bool
) -> None:
    experiment, reference = _vapour_over_sample_form("solid")
    residual, calls = _score_sample_phase_vapour(reference, experiment, engine)

    assert calls == [reference.observation_id]
    assert residual.numeric is not None
    assert any(
        notice.reason == _LIQUID_MODEL_SUBSOLIDUS_SAMPLE
        for notice in residual.notices
    ) is expected_notice


@pytest.mark.parametrize(
    ("quantity", "formula", "expected_rail"),
    (
        (Quantity.P_SAT, "Mg", Rail.VAPOUR),
        (Quantity.P_PARTIAL, "SiO", Rail.SIO_EVOLUTION),
    ),
)
def test_subsolidus_notice_covers_psat_and_sio_rails(
    quantity: Quantity, formula: str, expected_rail: Rail
) -> None:
    experiment, reference = _vapour_over_sample_form("solid")
    if quantity is Quantity.P_SAT:
        identity = F.psat_identity(formula, T_K=Decimal("2100"))
        # The partial-pressure fixture also carries printed fO2/total-P
        # point conditions. They do not apply to this pure-component P_SAT row.
        reference = replace(reference, identity=identity, point_conditions=None)
    else:
        identity = replace(
            reference.identity,
            species=replace(reference.identity.species, formula=formula),
        )
        reference = replace(reference, identity=identity)

    assert (
        validate_quantity_profile(reference.identity).kind is IdentityEqualKind.EQUAL
    )
    if quantity is Quantity.P_SAT:
        assert reference.point_conditions is None

    residual, calls = _score_sample_phase_vapour(
        reference, experiment, Engine.INTERNAL_ANALYTICAL
    )

    assert calls == [reference.observation_id]
    assert residual.rail is expected_rail
    assert residual.numeric is not None
    (notice,) = tuple(
        notice
        for notice in residual.notices
        if notice.reason == _LIQUID_MODEL_SUBSOLIDUS_SAMPLE
    )
    assert notice.affected_quantities == (quantity,)


def test_shilov_ceramic_row_state_gets_nonblocking_domain_notice() -> None:
    """Shilov's extract records the solid ceramic state on its Sr rows."""

    experiment, reference = _vapour_over_sample_form("oxide melt samples")
    experiment = replace(
        experiment,
        sample=replace(experiment.sample, form=None, characterization=None),
    )
    reference = replace(
        reference,
        observation_id="shilov_2026_table2_sr_sample1",
        source_id="shilov-2026-sro-la2o3-kems",
        provenance={"measured_condensed_form": "solid ceramic sample"},
    )

    residual, calls = _score_sample_phase_vapour(
        reference, experiment, Engine.INTERNAL_ANALYTICAL
    )

    assert calls == [reference.observation_id]
    assert residual.numeric is not None
    (notice,) = tuple(
        notice
        for notice in residual.notices
        if notice.reason == _LIQUID_MODEL_SUBSOLIDUS_SAMPLE
    )
    assert notice.kind is NoticeKind.ENGINE_MODEL_CAVEAT
    assert notice.affected_quantities == (Quantity.P_PARTIAL,)


def test_recorded_liquid_measurement_phase_overrides_solid_sample_description() -> None:
    experiment, reference = _vapour_over_sample_form("solid")
    reference = replace(
        reference,
        provenance={
            "measured_condensed_form": {
                "state": "liquid_melt",
                "basis": "explicit_author",
            }
        },
    )

    residual, calls = _score_sample_phase_vapour(
        reference, experiment, Engine.INTERNAL_ANALYTICAL
    )

    assert calls == [reference.observation_id]
    assert residual.numeric is not None
    assert not any(
        notice.reason == _LIQUID_MODEL_SUBSOLIDUS_SAMPLE
        for notice in residual.notices
    )


def test_recorded_liquid_row_state_overrides_solid_characterization() -> None:
    experiment, reference = _vapour_over_sample_form("oxide melt samples")
    experiment = replace(
        experiment,
        sample=replace(
            experiment.sample,
            form=None,
            characterization=F.located("solid"),
        ),
    )
    reference = replace(
        reference,
        provenance={
            "measured_condensed_form": {
                "state": "liquid_melt",
                "basis": "explicit_author",
            }
        },
    )

    residual, calls = _score_sample_phase_vapour(
        reference, experiment, Engine.INTERNAL_ANALYTICAL
    )

    assert calls == [reference.observation_id]
    assert residual.numeric is not None
    assert not any(
        notice.reason == _LIQUID_MODEL_SUBSOLIDUS_SAMPLE
        for notice in residual.notices
    )


@pytest.mark.parametrize(
    "recorded_state",
    (
        "not solid",
        "solid or liquid",
        "partially molten",
        "mostly solid at room temperature",
    ),
)
def test_free_prose_row_state_does_not_create_subsolidus_domain_notice(
    recorded_state: str,
) -> None:
    experiment, reference = _vapour_over_sample_form("solid")
    reference = replace(
        reference,
        provenance={
            "measured_condensed_form": {
                "state": recorded_state,
                "basis": "explicit_author",
            }
        },
    )

    residual, calls = _score_sample_phase_vapour(
        reference, experiment, Engine.INTERNAL_ANALYTICAL
    )

    assert calls == [reference.observation_id]
    assert residual.numeric is not None
    assert not any(
        notice.reason == _LIQUID_MODEL_SUBSOLIDUS_SAMPLE
        for notice in residual.notices
    )


def test_liquid_sample_vapour_has_no_subsolidus_domain_notice() -> None:
    experiment, reference = _vapour_over_sample_form("condensed_liquid")
    residual, calls = _score_sample_phase_vapour(
        reference, experiment, Engine.INTERNAL_ANALYTICAL
    )

    assert calls == [reference.observation_id]
    assert not any(
        notice.reason == _LIQUID_MODEL_SUBSOLIDUS_SAMPLE
        for notice in residual.notices
    )


def test_unknown_sample_phase_vapour_has_no_subsolidus_domain_notice() -> None:
    experiment, reference = _vapour_over_sample_form("oxide melt samples")
    experiment = replace(
        experiment,
        sample=replace(experiment.sample, form=None, characterization=None),
    )
    residual, calls = _score_sample_phase_vapour(
        reference, experiment, Engine.INTERNAL_ANALYTICAL
    )

    assert calls == [reference.observation_id]
    assert not any(
        notice.reason == _LIQUID_MODEL_SUBSOLIDUS_SAMPLE
        for notice in residual.notices
    )


@pytest.mark.parametrize(
    "phase_reason",
    (
        "phase_not_stated_in_source",
        "phase_not_stated_for_high_temperature_residuals",
    ),
)
def test_recorded_unknown_phase_is_visible_on_numeric_vapour_score(
    phase_reason: str,
) -> None:
    experiment, reference = _vapour_over_sample_form("condensed_liquid")
    reference = replace(
        reference,
        provenance={
            "measured_condensed_form": {
                "state": {
                    "tag": "unknown",
                    "reason": phase_reason,
                },
                "locator": {"published_page": 176},
            }
        },
    )
    baseline_reference = replace(reference, provenance=None)

    residual, calls = _score_sample_phase_vapour(
        reference, experiment, Engine.INTERNAL_ANALYTICAL
    )
    baseline, baseline_calls = _score_sample_phase_vapour(
        baseline_reference, experiment, Engine.INTERNAL_ANALYTICAL
    )

    assert calls == baseline_calls == [reference.observation_id]
    assert residual.numeric is not None
    assert residual.numeric == baseline.numeric
    assert residual.status is baseline.status
    assert residual.score_eligible is baseline.score_eligible
    (notice,) = tuple(
        notice
        for notice in residual.notices
        if notice.reason == score_mod.SAMPLE_PHASE_NOT_STATED
    )
    assert notice.kind is NoticeKind.ENGINE_MODEL_CAVEAT
    assert notice.affected_quantities == (Quantity.P_PARTIAL,)
    assert notice.origin == reference.observation_id
    assert score_mod.flagged_strata(residual.notices) == score_mod.flagged_strata(
        baseline.notices
    )


def test_yakovlev_located_unknown_phase_is_flagged_for_all_real_rows(
    tmp_path: Path,
) -> None:
    from tests.battery.test_migrate import _migrate_real_extract

    migrated = _migrate_real_extract(tmp_path, "kems-028-yakovlev-1984.yaml")
    phase_rows = []
    for observation in migrated.observations.values():
        phase_record = (observation.provenance or {}).get(
            "measured_condensed_form"
        )
        if (
            observation.source_id == "kems-028-yakovlev-1984"
            and observation.identity.species is not None
            and observation.identity.species.formula == "O2"
            and isinstance(phase_record, dict)
            and isinstance(phase_record.get("state"), dict)
            and phase_record["state"].get("reason")
            == "phase_not_stated_for_high_temperature_residuals"
        ):
            phase_rows.append(observation)

    assert len(phase_rows) == 11
    for observation in phase_rows:
        phase_record = (observation.provenance or {})["measured_condensed_form"]
        assert phase_record["locator"]["published_page"] == 946
        experiment = migrated.experiments[observation.experiment_id]
        notice = score_mod.liquid_model_subsolidus_sample_notice(
            observation.identity,
            engine=Engine.INTERNAL_ANALYTICAL,
            experiment=experiment,
            measured_condensed_form=phase_record,
            origin=observation.observation_id,
        )
        assert notice is not None
        assert notice.kind is NoticeKind.ENGINE_MODEL_CAVEAT
        assert notice.reason == score_mod.SAMPLE_PHASE_NOT_STATED
        assert notice.origin == observation.observation_id


@pytest.mark.parametrize(
    "phase_record",
    (
        None,
        {
            "state": {
                "tag": "unknown",
                "reason": "phase_not_stated_in_source",
            }
        },
        {
            "state": {
                "tag": "unknown",
                "reason": "phase_not_stated_in_source",
            },
            "locator": {},
        },
        {
            "state": {
                "tag": "unknown",
                "reason": "phase_not_printed_in_source",
            },
            "locator": {"published_page": 176},
        },
    ),
)
def test_phase_not_stated_caveat_requires_a_located_tagged_unknown(
    phase_record: dict[str, object] | None,
) -> None:
    experiment, reference = _vapour_over_sample_form("oxide melt samples")
    reference = replace(
        reference,
        provenance=(
            None
            if phase_record is None
            else {"measured_condensed_form": phase_record}
        ),
    )

    residual, calls = _score_sample_phase_vapour(
        reference, experiment, Engine.INTERNAL_ANALYTICAL
    )

    assert calls == [reference.observation_id]
    assert residual.numeric is not None
    assert residual.score_eligible is True
    assert not any(
        notice.reason == score_mod.SAMPLE_PHASE_NOT_STATED
        for notice in residual.notices
    )


def test_crystalline_sample_vapour_is_out_of_domain_for_a_liquid_engine() -> None:
    """Vapour over a typed crystal does not test a liquid-engine score."""

    from simulator.battery.migrate import phase_for_sample_form

    assert phase_for_sample_form("condensed_solid") is Phase.CR
    assert phase_for_sample_form("Condensed_Solid") is Phase.CR
    assert (
        phase_for_sample_form(
            "Sintered stoichiometric spinel sample and spinel solid-solution compositions"
        )
        is None
    )
    assert phase_for_sample_form("oxide melt samples") is None
    assert phase_for_sample_form(None) is None

    experiment, reference = _vapour_over_sample_form("condensed_solid")
    residual, calls = _score_sample_phase_vapour(
        reference, experiment, Engine.INTERNAL_ANALYTICAL
    )

    assert calls == []
    assert residual.rail is Rail.VAPOUR
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.score_eligible is False
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.UNSUPPORTED
    assert residual.refusal.detail["reason"] == _SAMPLE_PHASE_CRYSTALLINE_VS_LIQUID
    assert residual.refusal.detail["sample_phase"] == Phase.CR.value
    assert residual.refusal.detail["quantity"] == Quantity.P_PARTIAL.value
    assert _residual_engine_observable(residual_to_plain(residual)) is False

    direct = predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, reference, experiment=experiment
    )
    assert direct.value is None
    assert direct.refusal_reason is RefusalReason.UNSUPPORTED
    assert direct.refusal_detail["reason"] == _SAMPLE_PHASE_CRYSTALLINE_VS_LIQUID
    assert direct.execution.state is ExecutionState.NOT_PROBED
    assert direct.execution.call_evidence is None


@pytest.mark.parametrize("engine", sorted(SINGLE_LIQUID_ENGINES, key=lambda e: e.value))
@pytest.mark.parametrize("compound", ("MgAl2O4", "BaO"))
def test_crystalline_vapour_missing_fusion_detail_comes_from_reservoir(
    engine: Engine, compound: str
) -> None:
    experiment, reference = _vapour_over_sample_form("condensed_solid")
    reference = replace(
        reference,
        identity=replace(
            reference.identity,
            reservoir=State.of(Species(compound, Phase.CR)),
        ),
    )
    residual, calls = _score_sample_phase_vapour(reference, experiment, engine)

    assert calls == []
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.UNSUPPORTED
    assert residual.refusal.detail == {
        "reason": _SAMPLE_PHASE_CRYSTALLINE_VS_LIQUID,
        "sample_phase": "cr",
        "quantity": "p_partial",
        "fusion_data": {
            "status": "not_available_to_simulator",
            "compound": compound,
        },
    }
    direct = predict_with_engine(engine, reference, experiment=experiment)
    assert direct.refusal_detail == residual.refusal.detail
    assert direct.execution.state is ExecutionState.NOT_PROBED


def test_crystalline_vapour_with_existing_fusion_pair_is_unaffected() -> None:
    experiment, reference = _vapour_over_sample_form("condensed_solid")
    reference = replace(
        reference,
        identity=replace(
            reference.identity,
            reservoir=State.of(Species("MgO", Phase.CR)),
        ),
    )
    residual, calls = _score_sample_phase_vapour(
        reference, experiment, Engine.OPENIMCC
    )

    assert calls == []
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.detail == {
        "reason": _SAMPLE_PHASE_CRYSTALLINE_VS_LIQUID,
        "sample_phase": "cr",
        "quantity": "p_partial",
    }


@pytest.mark.parametrize("form", ("condensed_liquid", "oxide melt samples"))
def test_melt_or_untyped_sample_vapour_stays_scored(form: str) -> None:
    """A melt token and untyped prose stay on the liquid-engine path."""

    experiment, reference = _vapour_over_sample_form(form)
    residual, calls = _score_sample_phase_vapour(
        reference, experiment, Engine.INTERNAL_ANALYTICAL
    )

    assert calls == [reference.observation_id]
    assert residual.rail is Rail.VAPOUR
    assert residual.numeric is not None
    assert residual.status is not ResidualStatus.REFUSED
    assert residual.refusal is None or (
        residual.refusal.detail.get("reason") != _SAMPLE_PHASE_CRYSTALLINE_VS_LIQUID
    )


def test_non_liquid_engine_scores_vapour_over_a_crystalline_sample() -> None:
    """A non-liquid engine is not the liquid-engine domain refusal."""

    experiment, reference = _vapour_over_sample_form("condensed_solid")
    residual, calls = _score_sample_phase_vapour(
        reference, experiment, Engine.MAGEMIN
    )

    assert calls == [reference.observation_id]
    assert residual.rail is Rail.VAPOUR
    assert residual.numeric is not None
    assert residual.status is not ResidualStatus.REFUSED
    assert residual.refusal is None or (
        residual.refusal.detail.get("reason") != _SAMPLE_PHASE_CRYSTALLINE_VS_LIQUID
    )


def test_residue_composition_has_its_own_rail_and_typed_engine_refusal() -> None:
    from simulator.battery.enums import ProprietaryEngineRefusal
    from simulator.battery.score import (
        SCORE_ENGINE_SET,
        metric_operation,
        predict_with_engine,
        rail_for_quantity,
    )

    identity = replace(
        F.psat_identity("Gd"),
        quantity=Quantity.RESIDUE_COMPONENT_COMPOSITION,
    )
    observation = F.observation(
        "gd-residue-composition",
        "sossi-residue-composition",
        identity,
        Decimal("759.6"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="kems-012-sossi-2019",
    )

    assert rail_for_quantity(Quantity.RESIDUE_COMPONENT_COMPOSITION) is Rail.RESIDUE_COMPOSITION
    assert metric_operation(Quantity.RESIDUE_COMPONENT_COMPOSITION) is MetricOperation.ABSOLUTE
    for engine in SCORE_ENGINE_SET:
        prediction = predict_with_engine(engine, observation)
        assert prediction.execution.state is ExecutionState.UNSUPPORTED
        assert prediction.refusal_reason is RefusalReason.UNSUPPORTED
        assert prediction.refusal_detail["reason"] == "quantity_not_predicted"
        assert prediction.refusal_detail["quantity"] == "residue_component_composition"
    with pytest.raises(ProprietaryEngineRefusal):
        predict_with_engine(Engine.PROPRIETARY_REMOTE, observation)


def test_equilibrium_phase_composition_is_retained_but_not_predicted() -> None:
    from simulator.battery.enums import ProprietaryEngineRefusal
    from simulator.battery.score import SCORE_ENGINE_SET, predict_with_engine

    identity = replace(
        F.psat_identity("FeO(l)"),
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        subtype=State.of("O/Fe atom ratio"),
    )
    observation = F.observation(
        "fe-wustite-composition",
        "darken-gurry-1946-iron-oxygen-ii",
        identity,
        Decimal("1.096"),
        evidence=EvidenceClass.MEASURED_TABULATED,
        source_id="darken-gurry-1946-iron-oxygen-ii",
    )

    for engine in SCORE_ENGINE_SET:
        prediction = predict_with_engine(engine, observation)
        assert prediction.execution.state is ExecutionState.UNSUPPORTED
        assert prediction.refusal_reason is RefusalReason.UNSUPPORTED
        assert prediction.refusal_detail == {
            "reason": "quantity_not_predicted",
            "quantity": "equilibrium_phase_composition",
        }
    with pytest.raises(ProprietaryEngineRefusal):
        predict_with_engine(Engine.PROPRIETARY_REMOTE, observation)


def test_residue_metric_uses_dex_for_element_ppm_and_absolute_for_oxide() -> None:
    from simulator.battery.score import (
        metric_operation_for_identity,
        populate_numeric,
    )

    base = F.psat_identity("Mn")
    element = replace(
        base,
        quantity=Quantity.RESIDUE_COMPONENT_COMPOSITION,
        subtype=State.of("element_ppm_by_mass"),
    )
    oxide = replace(
        element,
        species=Species("FeO", Phase.L),
        subtype=State.of("oxide_wt_percent"),
    )

    assert metric_operation_for_identity(element) is MetricOperation.DEX
    assert metric_operation_for_identity(oxide) is MetricOperation.ABSOLUTE
    numeric, reason, _detail = populate_numeric(
        quantity=Quantity.RESIDUE_COMPONENT_COMPOSITION,
        candidate=Decimal("10"),
        reference=Decimal("5"),
        source_relation=SourceRelation.INDEPENDENT,
        operation_override=metric_operation_for_identity(element),
    )
    assert reason is None
    assert numeric is not None
    assert numeric.operation is MetricOperation.DEX
    assert numeric.value == Decimal("0.3010299956639812")


def test_hashimoto_scoring_projects_by_experiment_and_carries_residue_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from simulator.battery import residue, score

    context = load_score_context(sources=("kems-015-hashimoto-1983",))
    monkeypatch.setattr(
        score.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("residue scoring must not require git"),
    )
    references = sorted(
        (
            observation
            for observation in context.observations.values()
            if observation.source_id == "kems-015-hashimoto-1983"
            and "::hashimoto_1983_table3_residue_composition_series::"
            in observation.observation_id
            and quantity_token(observation.identity)
            is Quantity.RESIDUE_COMPONENT_COMPOSITION
            and observation.identity.species.formula == "FeO"
        ),
        key=lambda observation: observation.experiment_id,
    )
    assert len(references) == 24
    refused_experiment: str | None = None

    def fake_cohort(experiments, _catalog, *, engine, **_kwargs):
        rows = []
        for index, experiment in enumerate(experiments):
            experiment_id = experiment["experiment_id"]
            provenance = {
                "experiment_id": experiment_id,
                "engine": engine,
                "temperature_K": 1973.15,
                "duration_s": 48.0,
                "oxygen_model": f"own oxygen balance: {engine}",
                "runtime_catalog_omissions": (
                    {"channel": "Si2O2", "reason": "hashimoto_runtime_catalog_channel_missing"},
                ),
                "surface_pO2_balance_floor": (
                    {
                        "steps_at_floor": 2,
                        "first_step": 3,
                        "fraction_of_time_at_floor": 0.25,
                        "time_at_floor_s": 12.0,
                        "pO2_bar": 1.0e-30,
                    }
                    if index == 0
                    else {
                        "steps_at_floor": 0,
                        "first_step": None,
                        "fraction_of_time_at_floor": 0.0,
                        "time_at_floor_s": 0.0,
                        "pO2_bar": None,
                    }
                ),
                "integration": {
                    "steps": 256,
                    "refinement_status": "unconverged_at_cap",
                    "refinement_notices": ({"reason": "residue_time_refinement_unconverged"},),
                },
                "geometry_refusal_by_geometry": (
                    {"sphere_shrinking": {"reason": "injected_refusal"}}
                    if experiment_id == refused_experiment
                    else {"sphere_shrinking": None}
                ),
                "law_disclosures": [],
            }
            values = {"FeO": float(index + 10), "MgO": 20.0, "SiO2": 30.0, "CaO": 4.0, "Al2O3": 5.0}
            rows.extend(
                (
                    SimpleNamespace(
                        experiment_id=experiment_id,
                        alpha_arm="alpha_common_unity_sensitivity",
                        primary_geometry_policy_id="sphere_shrinking",
                        primary_oxide_wt_pct=values,
                        trajectory=(
                            residue.ResidueTrajectoryPoint(
                                elapsed_s=48.0,
                                temperature_K=1973.15,
                                residue_mol={
                                    "FeO": float(index + 10),
                                    "MgO": 20.0,
                                    "SiO2": 30.0,
                                    "CaO": 4.0,
                                    "Al2O3": 5.0,
                                },
                                evaporated_mol={},
                                buffer_oxygen_exchange_mol=0.0,
                            ),
                        ),
                        sensitivity_band_wt_pct={name: (value - 1.0, value + 1.0) for name, value in values.items()},
                        provenance=provenance,
                    ),
                    SimpleNamespace(
                        experiment_id=experiment_id,
                        alpha_arm="alpha_runtime_catalog",
                        primary_geometry_policy_id="sphere_shrinking",
                        primary_oxide_wt_pct={**values, "FeO": values["FeO"] + 100.0},
                        trajectory=(
                            residue.ResidueTrajectoryPoint(
                                elapsed_s=48.0,
                                temperature_K=1973.15,
                                residue_mol={
                                    "FeO": float(index + 10),
                                    "MgO": 20.0,
                                    "SiO2": 30.0,
                                    "CaO": 4.0,
                                    "Al2O3": 5.0,
                                },
                                evaporated_mol={},
                                buffer_oxygen_exchange_mol=0.0,
                            ),
                        ),
                        geometry_oxide_wt_pct={"sphere_shrinking": values},
                        sensitivity_band_wt_pct={name: (value - 2.0, value + 2.0) for name, value in values.items()},
                        provenance={
                            "engine": engine,
                            "alpha_arm": "alpha_runtime_catalog",
                            "law_disclosures": [],
                        },
                    ),
                )
            )
        return tuple(rows)

    monkeypatch.setattr(residue, "_predict_hashimoto_residue_cohort", fake_cohort)
    for engine in (Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL):
        refused_experiment = None
        cache = {}
        first, second = references[0], references[-1]
        first_prediction = score._hashimoto_residue_prediction(context, first, engine, cache)
        second_prediction = score._hashimoto_residue_prediction(context, second, engine, cache)
        assert first_prediction.execution.state is ExecutionState.PRODUCED, first_prediction.refusal_detail
        assert second_prediction.execution.state is ExecutionState.PRODUCED
        for prediction in (first_prediction, second_prediction):
            assert any(
                n.kind is NoticeKind.INPUT_OMITTED and "Si2O2" in n.reason
                for n in prediction.notices
            )
        assert first_prediction.version is None
        assert "code_revision" not in first_prediction.refusal_detail
        assert first_prediction.value != second_prediction.value
        assert first_prediction.refusal_detail["scored_trajectory_point"][
            "elapsed_s"
        ] == pytest.approx(48.0)
        assert first_prediction.refusal_detail["experiment_id"] == first.experiment_id
        assert first_prediction.refusal_detail["consumed_row"]["observation_id"] == first.observation_id
        assert first_prediction.refusal_detail["production_alpha_arm"]["alpha_arm"] == "alpha_runtime_catalog"
        assert any("feo_melt_redox_stack2_pending" in notice.reason for notice in first_prediction.notices)
        assert any("residue_time_refinement_unconverged" in notice.reason for notice in first_prediction.notices)
        floor_notice = next(
            notice
            for notice in first_prediction.notices
            if notice.reason == "surface_pO2_at_balance_floor"
        )
        assert floor_notice.kind is NoticeKind.FLOOR_INVERSION
        assert float(floor_notice.original) == 1.0e-30
        assert first_prediction.refusal_detail["surface_pO2_balance_floor"] == {
            "steps_at_floor": 2,
            "first_step": 3,
            "fraction_of_time_at_floor": 0.25,
            "time_at_floor_s": 12.0,
            "pO2_bar": 1.0e-30,
        }
        assert not any(
            notice.reason == "surface_pO2_at_balance_floor"
            for notice in second_prediction.notices
        )
        first_run_references = [
            observation
            for observation in context.observations.values()
            if observation.source_id == "kems-015-hashimoto-1983"
            and observation.experiment_id == first.experiment_id
            and "::hashimoto_1983_table3_residue_composition_series::"
            in observation.observation_id
            and quantity_token(observation.identity)
            is Quantity.RESIDUE_COMPONENT_COMPOSITION
        ]
        assert {row.identity.species.formula for row in first_run_references} == {
            "FeO",
            "MgO",
            "SiO2",
            "CaO",
            "Al2O3",
        }
        first_run_predictions = [
            score._hashimoto_residue_prediction(context, row, engine, cache)
            for row in first_run_references
        ]
        assert all(
            any(
                notice.reason == "surface_pO2_at_balance_floor"
                for notice in prediction.notices
            )
            for prediction in first_run_predictions
        )
        candidate = score.candidate_observation(first, first_prediction)
        assert candidate.identity.species.phase == first.identity.species.phase
        assert candidate.identity.exposure.value.area_m2 == first.identity.exposure.value.area_m2
        assert candidate.identity.exposure.value.area_m2.is_unknown
        assert identity_equal(candidate.identity, first.identity).kind is IdentityEqualKind.EQUAL
        wrong_phase_prediction = replace(
            first_prediction,
            identity=replace(
                first.identity,
                species=replace(first.identity.species, phase=State.of(Phase.GLASS)),
            ),
        )
        wrong_phase_candidate = score.candidate_observation(
            first, wrong_phase_prediction
        )
        assert (
            identity_equal(first.identity, wrong_phase_candidate.identity).kind
            is IdentityEqualKind.IDENTITY_MISMATCH
        )
        assert candidate.provenance["oxygen_model"] == f"own oxygen balance: {engine.value}"

        refused_experiment = first.experiment_id
        refusal = score._hashimoto_residue_prediction(context, first, engine, {})
        assert refusal.value is None
        assert refusal.refusal_reason is RefusalReason.UNSUPPORTED
        assert "injected_refusal" in refusal.refusal_detail["reason"]

    engine_diagnostic = {
        "kind": "floor_inversion",
        "species": "Mg",
        "reason": "melt_dissociation_pO2_floor_inverted_through_mass_action",
        "original": 0.125,
        "band": {"pO2_bar": [1.0e-12, 100.0]},
    }

    def fail_with_engine_floor_diagnostic(*_args, **_kwargs):
        raise residue.ResidueInventoryRefusal(
            "hashimoto_internal_analytical_channels_missing",
            json.dumps(
                {
                    "missing_channels": ["FeO"],
                    "engine_floor_inversion_diagnostics": [engine_diagnostic],
                }
            ),
        )

    monkeypatch.setattr(
        residue,
        "_predict_hashimoto_residue_cohort",
        fail_with_engine_floor_diagnostic,
    )
    diagnostic_refusal = score._hashimoto_residue_prediction(
        context, first, Engine.INTERNAL_ANALYTICAL, {}
    )
    assert diagnostic_refusal.refusal_reason is RefusalReason.UNSUPPORTED
    assert len(diagnostic_refusal.notices) == 1
    assert diagnostic_refusal.notices[0].kind is NoticeKind.FLOOR_INVERSION
    assert diagnostic_refusal.notices[0].origin == "engine:internal-analytical"


def test_hashimoto_test_selection_reuses_normalized_disclosure_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from simulator.battery import residue

    context = load_score_context(sources=("kems-015-hashimoto-1983",))
    reference = next(
        row
        for row in context.observations.values()
        if row.source_id == "kems-015-hashimoto-1983"
        and row.identity.species.formula == "FeO"
        and quantity_token(row.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
    )
    test_ids = frozenset({reference.experiment_id})
    calls: list[frozenset[str] | None] = []

    def fake_cohort(
        experiments,
        runtime_catalog,
        *,
        preform_dimensions_mm,
        engine="openimcc",
        selected_experiment_ids=None,
        _allow_partial_cohort_for_test=False,
    ):
        calls.append(selected_experiment_ids)
        experiment_id = experiments[0]["experiment_id"]
        values = {"FeO": 42.0}
        return tuple(
            SimpleNamespace(
                experiment_id=experiment_id,
                alpha_arm=alpha_arm,
                primary_geometry_policy_id="sphere_shrinking",
                primary_oxide_wt_pct=values,
                geometry_oxide_wt_pct={"sphere_shrinking": values},
                sensitivity_band_wt_pct={"FeO": (41.0, 43.0)},
                provenance={"law_disclosures": []},
            )
            for alpha_arm in (
                "alpha_common_unity_sensitivity",
                "alpha_runtime_catalog",
            )
        )

    monkeypatch.setattr(residue, "_predict_hashimoto_residue_cohort", fake_cohort)
    monkeypatch.setattr(
        score_mod.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("residue scoring must not require git"),
    )
    cache = {}
    cold = score_mod._hashimoto_residue_prediction(
        context,
        reference,
        Engine.OPENIMCC,
        cache,
        test_experiment_ids=test_ids,
    )
    key = score_mod._residue_prediction_cache_key(
        "kems-015-hashimoto-1983", Engine.OPENIMCC, test_ids
    )
    assert cold.execution.state is ExecutionState.PRODUCED, cold.refusal_detail
    cached_rows = cache[key]
    assert set(cached_rows) == {
        f"{reference.experiment_id}::alpha_common_unity_sensitivity",
        f"{reference.experiment_id}::alpha_runtime_catalog",
    }

    warm = score_mod._hashimoto_residue_prediction(
        context,
        reference,
        Engine.OPENIMCC,
        cache,
        test_experiment_ids=test_ids,
    )

    assert calls == [test_ids]
    assert cache[key] is cached_rows
    assert warm.execution.state is ExecutionState.PRODUCED, warm.refusal_detail
    assert warm == cold
    assert warm.law_disclosures == cold.law_disclosures == ()


@pytest.mark.parametrize(
    "reason",
    (
        "engine_timeout:openimcc:hashimoto_residue_cohort",
        "engine_transport_error:openimcc",
    ),
)
def test_hashimoto_worker_infrastructure_failures_are_not_cohort_cached(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    from simulator.battery import residue, score

    context = load_score_context(sources=("kems-015-hashimoto-1983",))
    reference = next(
        row
        for row in context.observations.values()
        if row.source_id == "kems-015-hashimoto-1983"
        and "::hashimoto_1983_table3_residue_composition_series::"
        in row.observation_id
        and quantity_token(row.identity)
        is Quantity.RESIDUE_COMPONENT_COMPOSITION
    )

    def fail_cohort(*_args, **_kwargs):
        raise residue.ResidueEngineNonconvergence(
            "openimcc", "worker infrastructure failure", reason=reason
        )

    monkeypatch.setattr(residue, "_predict_hashimoto_residue_cohort", fail_cohort)
    cache = {}
    prediction = score._hashimoto_residue_prediction(
        context, reference, Engine.OPENIMCC, cache
    )

    assert cache == {}
    assert prediction.value is None
    assert prediction.execution.state is ExecutionState.ATTEMPTED_UNAVAILABLE
    assert prediction.refusal_reason is RefusalReason.ATTEMPTED_UNAVAILABLE
    assert prediction.refusal_detail["reason"] == reason


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize(
    ("failure_kind", "expected_reason", "expected_state", "expected_refusal"),
    (
        (
            "timeout",
            "engine_timeout:openimcc:hashimoto_residue_cohort",
            "attempted_unavailable",
            "attempted_unavailable",
        ),
        (
            "transport",
            "engine_transport_error:openimcc",
            "attempted_unavailable",
            "attempted_unavailable",
        ),
        (
            "nonconvergence",
            "engine_nonconvergence",
            "not_probed",
            "unsupported",
        ),
    ),
)
def test_hashimoto_integrator_preserves_failure_reason_for_scorer(
    monkeypatch: pytest.MonkeyPatch,
    failure_kind: str,
    expected_reason: str,
    expected_state: str,
    expected_refusal: str,
) -> None:
    pytest.importorskip("openimcc")
    from simulator.battery import residue, score
    from simulator.battery.enums import Engine, Quantity
    from simulator.battery.score import load_score_context, quantity_token
    context = load_score_context(sources=("kems-015-hashimoto-1983",))
    reference = next(
        row
        for row in context.observations.values()
        if row.source_id == "kems-015-hashimoto-1983"
        and "::hashimoto_1983_table3_residue_composition_series::"
        in row.observation_id
        and quantity_token(row.identity)
        is Quantity.RESIDUE_COMPONENT_COMPOSITION
    )

    def fail_engine(*_args, **_kwargs):
        if failure_kind == "timeout":
            raise TimeoutError("forced Hashimoto call deadline")
        raise residue.ResidueEngineTransportError("forced worker transport failure")

    integration_calls = 0

    def fail_inventory(
        inventory,
        _channels,
        pressure_model,
        **_kwargs,
    ):
        if failure_kind == "nonconvergence":
            raise residue.ResidueEngineNonconvergence(
                "openimcc", "forced solver nonconvergence"
            )
        pressure_model(inventory, -9.0)
        raise AssertionError("injected engine failure unexpectedly returned")

    original_integrate_geometry = residue._hashimoto_integrate_geometry

    def track_integrate_geometry(*args, **kwargs):
        nonlocal integration_calls
        integration_calls += 1
        return original_integrate_geometry(*args, **kwargs)

    monkeypatch.setattr(residue, "_evaluate_openimcc_isolated", fail_engine)
    monkeypatch.setattr(residue, "integrate_residue_inventory", fail_inventory)
    monkeypatch.setattr(
        residue, "_hashimoto_integrate_geometry", track_integrate_geometry
    )
    cache = {}
    prediction = score._hashimoto_residue_prediction(
        context, reference, Engine.OPENIMCC, cache
    )

    assert integration_calls > 0, prediction.refusal_detail
    assert prediction.value is None
    assert prediction.refusal_detail["reason"] == expected_reason
    assert prediction.execution.state.value == expected_state
    assert prediction.refusal_reason.value == expected_refusal
    if failure_kind in {"timeout", "transport"}:
        cached_cohort = score._residue_prediction_cache_entry(
            cache, "kems-015-hashimoto-1983", Engine.OPENIMCC
        )
        assert cached_cohort is not None
        assert "__cohort_error__" not in cached_cohort


def test_residue_area_is_not_identity_but_per_area_rate_still_requires_it() -> None:
    context = load_score_context(sources=("kems-015-hashimoto-1983",))
    residue_identity = next(
        observation.identity
        for observation in context.observations.values()
        if observation.source_id == "kems-015-hashimoto-1983"
        and "::hashimoto_1983_table3_residue_composition_series::"
        in observation.observation_id
        and quantity_token(observation.identity)
        is Quantity.RESIDUE_COMPONENT_COMPOSITION
    )
    assert identity_equal(residue_identity, residue_identity).kind is IdentityEqualKind.EQUAL

    rate_identity = replace(
        F.psat_identity("FeO"),
        quantity=Quantity.EVAPORATION_RATE,
        exposure=State.of(
            Exposure(
                area_m2=State.unknown("area required by rate"),
                duration_s=State.of(Decimal("1")),
            )
        ),
        per=State.unknown("test rate basis"),
        composition=State.unknown("test starting composition"),
        fO2_Pa=State.unknown("test oxygen condition"),
        total_pressure_Pa=State.unknown("test total pressure"),
        sweep_gas=State.unknown("test sweep gas"),
        sample_mass_kg=State.unknown("test sample mass"),
    )
    rate_outcome = identity_equal(rate_identity, rate_identity)
    assert rate_outcome.kind is IdentityEqualKind.IDENTITY_UNKNOWN
    assert "exposure.area_m2" in rate_outcome.fields


def test_non_alkali_alpha_is_refused_with_no_rail() -> None:
    ident = replace(
        F.psat_identity("Zn"), quantity=Quantity.EVAPORATION_COEFFICIENT_ALPHA
    )
    exp = F.tabulation_experiment()
    ref = F.observation(
        "zn-alpha",
        exp.experiment_id,
        ident,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    residual, _ = _compile(ref, exp, _predict(Decimal("0.2"), ident))
    assert residual.rail is None
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.UNSUPPORTED
    assert residual.refusal.detail.get("reason") == "non_alkali_kinetic"
    assert "::none::" in residual.key
    assert "SiO_evolution" not in residual.key
    assert "::vapour::" not in residual.key








def test_candidate_census_splits_admitted_from_pending() -> None:
    from simulator.battery.score import candidate_rail_census, render_score_report

    exp = F.tabulation_experiment()
    sio = replace(F.psat_identity("SiO"), quantity=Quantity.P_PARTIAL)
    potassium = F.psat_identity("K")
    zinc = replace(
        F.psat_identity("Zn"), quantity=Quantity.EVAPORATION_COEFFICIENT_ALPHA
    )
    admitted = F.observation(
        "sio-p",
        exp.experiment_id,
        sio,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    pending = F.observation(
        "k-psat",
        exp.experiment_id,
        potassium,
        Decimal("2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        admission=AdmissionStatus.PENDING,
        source_id="work-1",
    )
    alpha = F.observation(
        "zn-alpha",
        exp.experiment_id,
        zinc,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        admission=AdmissionStatus.PENDING,
        source_id="work-1",
    )
    ctx = _context(F.work(), exp, admitted, pending, alpha)
    rails, off = candidate_rail_census(ctx)
    by_rail = {row["rail"]: row for row in rails}
    assert by_rail["SiO_evolution"]["candidates"] == 1
    assert by_rail["SiO_evolution"]["admitted"] == 1
    assert by_rail["SiO_evolution"]["pending"] == 0
    assert by_rail["SiO_evolution"]["points"] == 1
    assert by_rail["vapour"]["candidates"] == 1
    assert by_rail["vapour"]["admitted"] == 0
    assert by_rail["vapour"]["pending"] == 1
    assert by_rail["vapour"]["points"] == 1
    assert len(off) == 1
    assert off[0]["reason"] == "non_alkali_kinetic"
    assert off[0]["candidates"] == 1
    assert off[0]["pending"] == 1
    report = render_score_report(
        (),
        context=ctx,
        engines=(Engine.INTERNAL_ANALYTICAL,),
    )
    assert "## Live candidate census" in report
    assert "| SiO_evolution | 1 | 1 | 0 | 1 |" in report
    assert "| vapour | 1 | 0 | 1 | 1 |" in report
    assert "| `non_alkali_kinetic` | 1 | 0 | 1 | 1 |" in report
    assert "Admitted is split from pending" in report
    assert "score_eligible is 0" in report
    assert "Pins were not compared" in report


def test_predict_success_path_does_not_hardcode_lineage_complete_false() -> None:
    from simulator.battery import score as score_mod

    tree = ast.parse(inspect.getsource(score_mod._predict_with_engine))
    produced_with_value = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Name) or func.id != "EnginePrediction":
            continue
        kws = {k.arg: k.value for k in node.keywords if k.arg}
        if "value" not in kws:
            continue
        value_node = kws["value"]
        if isinstance(value_node, ast.Constant) and value_node.value is None:
            continue
        produced_with_value += 1
        flag = kws.get("lineage_complete")
        hardcoded_false = isinstance(flag, ast.Constant) and flag.value is False
        assert not hardcoded_false, "production success path hard-codes lineage_complete=False"
    assert produced_with_value >= 1


def test_mapped_coefficient_sources_decide_circularity() -> None:
    from simulator.battery.score import (
        ENGINE_COEFFICIENT_SOURCES,
        expand_coefficient_sources,
        lineage_complete_for,
    )

    w = F.work()
    exp = F.tabulation_experiment()
    ident = F.o2_identity()
    ref = F.observation(
        "o2-ref",
        exp.experiment_id,
        ident,
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="janaf-4th",
    )
    observations = {ref.observation_id: ref}
    experiments = {exp.experiment_id: exp}
    works = {w.work_id: w}
    vaporock_sources = expand_coefficient_sources(
        ENGINE_COEFFICIENT_SOURCES[Engine.VAPOROCK]
    )
    assert "janaf-4th" in vaporock_sources
    assert lineage_complete_for(
        vaporock_sources,
        works=works,
        observations=observations,
        experiments=experiments,
    ) is True
    same = resolve_source_relation(
        ref,
        vaporock_sources,
        True,
        works=works,
        observations=observations,
        experiments=experiments,
    )
    assert same is SourceRelation.SAME_INPUT

    independent_work = replace(F.work("kems-work"), source_ids=("kems-work",))
    independent_exp = F.tabulation_experiment(
        experiment_id="kems-exp", work_id="kems-work"
    )
    independent_ref = F.observation(
        "kems-ref",
        independent_exp.experiment_id,
        ident,
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="kems-work",
    )
    independent = resolve_source_relation(
        independent_ref,
        vaporock_sources,
        True,
        works={"kems-work": independent_work, w.work_id: w},
        observations={
            independent_ref.observation_id: independent_ref,
            ref.observation_id: ref,
        },
        experiments={
            independent_exp.experiment_id: independent_exp,
            exp.experiment_id: exp,
        },
    )
    assert independent is SourceRelation.INDEPENDENT


def test_static_lineage_memo_matches_the_prediction_source_relation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    experiment = F.kems_experiment()
    identity = replace(
        F.activity_identity(formula="NaO0.5"),
        quantity=Quantity.EVAPORATION_COEFFICIENT_ALPHA,
        species=Species("Na", Phase.L),
        subtype=State.of("langmuir_alpha"),
        per=State.of(PerBasis.DIMENSIONLESS),
        reference_state=State.not_applicable(
            "alpha row does not carry activity standard state"
        ),
        reservoir=State.of(Species("Na", Phase.G)),
        sweep_gas=State.of(
            SweepIdentity(
                species="N2",
                flow_sccm=State.of(Decimal("1")),
                partial_pressure_Pa=State.of(Decimal("1")),
            )
        ),
        exposure=State.of(
            Exposure(
                area_m2=State.of(Decimal("1")),
                duration_s=State.of(Decimal("1")),
            )
        ),
    )
    reference = F.observation(
        "static-lineage-source-mismatch",
        experiment.experiment_id,
        identity,
        Decimal("1e-6"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="kems-paper",
    )
    context = _context(F.work(), experiment, reference)
    default_sources = score_mod.ENGINE_COEFFICIENT_SOURCES[Engine.VAPOROCK]
    default_complete = score_mod.lineage_complete_for(
        default_sources,
        works=context.works,
        observations=context.observations,
        experiments=context.experiments,
    )
    assert default_complete
    assert resolve_source_relation(
        reference,
        score_mod.expand_coefficient_sources(default_sources),
        default_complete,
        works=context.works,
        observations=context.observations,
        experiments=context.experiments,
    ) is SourceRelation.SAME_INPUT

    def refusal_with_other_sources(engine, observation, **_kwargs):
        return EnginePrediction(
            engine=engine,
            channel=engine.value,
            execution=Execution(state=ExecutionState.UNSUPPORTED),
            coefficient_sources=("not-the-engine-default",),
            lineage_complete=False,
            refusal_reason=RefusalReason.UNSUPPORTED,
            refusal_detail={
                "reason": "quantity_not_predicted",
                "quantity": Quantity.EVAPORATION_COEFFICIENT_ALPHA.value,
            },
            identity=observation.identity,
        )

    monkeypatch.setattr(
        score_mod, "_score_predict_with_engine", refusal_with_other_sources
    )
    compiled_rows = _assert_score_store_matches_compile_jsonl(
        context,
        reference,
        engines=(Engine.VAPOROCK,),
    )

    assert (
        compiled_rows[Engine.VAPOROCK][0].source_relation
        is SourceRelation.UNKNOWN
    )


def _printed_unresolved_observation(
    observation_id: str,
    experiment_id: str,
    *,
    derived_from: tuple[str, ...],
):
    from simulator.battery.enums import RawInputStatus

    return F.observation(
        observation_id,
        experiment_id,
        F.o2_identity(),
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_REDUCED,
        source_id="lineage-source",
        derived_from=derived_from,
        derivation=Derivation(
            relation="printed reduction",
            inputs=(),
            parameters=(),
            output_unit="dimensionless",
            raw_inputs=Located(
                State.of(RawInputStatus.PRINTED_UNRESOLVED),
                locator=F.loc(),
            ),
        ),
    )


def test_printed_unresolved_work_alias_stays_incomplete() -> None:
    """b-979: a complete sibling or a table asset does not hide printed inputs."""

    from simulator.battery.score import lineage_complete_for
    from simulator.battery.validate import (
        AncestryFailure,
        _asset_ids,
        _inputs_for_work,
        _inputs_registered_under_work,
        _observation_lineage,
        _resolve_coefficient_sources,
        _table_ids,
        bound_work_inputs,
    )

    work = replace(
        F.work("lineage-work"),
        source_ids=("lineage-work", "lineage-source"),
    )
    pdf, table = work.source_files.files
    work = replace(
        work,
        source_files=replace(
            work.source_files,
            files=(
                replace(pdf, asset_id="lineage-pdf"),
                replace(table, asset_id="lineage-table"),
            ),
        ),
    )
    experiment = F.tabulation_experiment(
        experiment_id="lineage-exp", work_id=work.work_id
    )
    sibling = replace(
        F.observation(
            "sibling-a",
            experiment.experiment_id,
            F.o2_identity(),
            Decimal("0"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="lineage-source",
        ),
        read_from="lineage-pdf",
    )
    printed = replace(
        _printed_unresolved_observation(
            "row-b",
            experiment.experiment_id,
            derived_from=(sibling.observation_id,),
        ),
        read_from="lineage-pdf",
    )
    printed_alone = replace(
        _printed_unresolved_observation(
            "row-b-alone",
            experiment.experiment_id,
            derived_from=(),
        ),
        read_from="lineage-pdf",
    )
    ref_work = replace(F.work("ref-work"), source_ids=("ref-work",))
    ref_experiment = F.tabulation_experiment(
        experiment_id="ref-exp", work_id=ref_work.work_id
    )
    reference = F.observation(
        "ref-r",
        ref_experiment.experiment_id,
        F.o2_identity(),
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="ref-work",
    )
    aliases = (
        printed.observation_id,
        work.work_id,
        "lineage-source",
        "lineage-pdf",
    )
    shapes = {
        "sibling-and-table": (sibling, printed),
        "table-only": (printed_alone,),
    }
    for _name, rows in shapes.items():
        observations = {row.observation_id: row for row in rows}
        observations[reference.observation_id] = reference
        experiments = {
            experiment.experiment_id: experiment,
            ref_experiment.experiment_id: ref_experiment,
        }
        works = {work.work_id: work, ref_work.work_id: ref_work}
        table_ids = _table_ids(works)

        def assert_incomplete(alias: str) -> None:
            resolved = _resolve_coefficient_sources(
                (alias,), observations, works, experiments
            )
            assert resolved.failure is AncestryFailure.PRINTED_UNRESOLVED
            assert (
                lineage_complete_for(
                    (alias,),
                    works=works,
                    observations=observations,
                    experiments=experiments,
                )
                is False
            )
            assert (
                resolve_source_relation(
                    reference,
                    (alias,),
                    True,
                    works=works,
                    observations=observations,
                    experiments=experiments,
                )
                is SourceRelation.UNKNOWN
            )

        shape_aliases = (
            aliases
            if _name == "sibling-and-table"
            else (
                printed_alone.observation_id,
                work.work_id,
                "lineage-source",
                "lineage-pdf",
            )
        )
        assert (
            _inputs_for_work(work, observations, experiments, table_ids).failure
            is AncestryFailure.PRINTED_UNRESOLVED
        )
        assert (
            _inputs_registered_under_work(
                work, observations, experiments, table_ids
            ).failure
            is AncestryFailure.PRINTED_UNRESOLVED
        )
        for alias in shape_aliases:
            assert_incomplete(alias)
        with bound_work_inputs(works, observations, experiments):
            assert (
                _inputs_registered_under_work(
                    work, observations, experiments, table_ids
                ).failure
                is AncestryFailure.PRINTED_UNRESOLVED
            )
            for alias in shape_aliases:
                assert_incomplete(alias)
        if _name == "sibling-and-table":
            assert _observation_lineage(
                sibling.observation_id,
                observations,
                table_ids,
                asset_ids=_asset_ids(works),
            ).complete
            assert (
                _observation_lineage(
                    printed.observation_id,
                    observations,
                    table_ids,
                    asset_ids=_asset_ids(works),
                ).failure
                is AncestryFailure.PRINTED_UNRESOLVED
            )

    complete_observations = {
        sibling.observation_id: sibling,
        reference.observation_id: reference,
    }
    complete_experiments = {
        experiment.experiment_id: experiment,
        ref_experiment.experiment_id: ref_experiment,
    }
    complete_works = {work.work_id: work, ref_work.work_id: ref_work}
    assert lineage_complete_for(
        (work.work_id,),
        works=complete_works,
        observations=complete_observations,
        experiments=complete_experiments,
    ) is True
    assert (
        resolve_source_relation(
            reference,
            (work.work_id,),
            True,
            works=complete_works,
            observations=complete_observations,
            experiments=complete_experiments,
        )
        is SourceRelation.INDEPENDENT
    )


def _fe_ratio_identity() -> Identity:
    na = "fe redox ratio"
    return replace(
        F.activity_identity(
            formula="FeO",
            T_K=Decimal("1673"),
            fO2_Pa=Decimal("1e-5"),
            total_P=Decimal("100000"),
        ),
        quantity=Quantity.FE3_FE2_RATIO,
        per=State.not_applicable(na),
        reference_state=State.not_applicable(na),
    )


def _compile_redox(reference):
    experiment = F.tabulation_experiment()
    prediction = EnginePrediction(
        engine=Engine.INTERNAL_ANALYTICAL,
        channel="internal-analytical",
        execution=Execution(state=ExecutionState.PRODUCED, call_evidence="test:redox"),
        value=Decimal("0.4"),
        unit=QUANTITY_UNITS[Quantity.FE3_FE2_RATIO],
        authority=Authority.CERTIFIED,
        coefficient_sources=("nasa-cea-thermo",),
        lineage_complete=True,
        identity=reference.identity,
    )
    return compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference),
        prediction=prediction,
        comparison_ids={reference.observation_id},
        derived_band=DecisionBand(Decimal("1"), "dimensionless", "test-dex"),
    )


def test_printed_unresolved_redox_reference_stays_unknown() -> None:
    """b-979: the Fe redox attribution split does not promote an incomplete walk."""

    from simulator.battery.enums import RawInputStatus

    identity = _fe_ratio_identity()
    printed = F.observation(
        "redox-printed",
        "exp-1",
        identity,
        Decimal("0.4"),
        evidence=EvidenceClass.MEASURED_REDUCED,
        derived_from=(),
        derivation=Derivation(
            relation="printed redox reduction",
            inputs=(),
            parameters=(),
            output_unit="dimensionless",
            raw_inputs=Located(
                State.of(RawInputStatus.PRINTED_UNRESOLVED),
                locator=F.loc(),
            ),
        ),
    )
    residual, _candidate = _compile_redox(printed)
    assert residual.source_relation is SourceRelation.UNKNOWN
    assert residual.score_eligible is False
    assert "source_relation_independent_complete_ancestry" in residual.exclusions

    complete = F.observation(
        "redox-complete",
        "exp-1",
        identity,
        Decimal("0.4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    complete_residual, _candidate = _compile_redox(complete)
    assert complete_residual.source_relation is SourceRelation.INDEPENDENT

    calibration = replace(
        complete,
        observation_id="redox-calibration",
        evidence=replace(complete.evidence, attribution="K&C88+; K&C91"),
    )
    calibration_residual, _candidate = _compile_redox(calibration)
    assert calibration_residual.source_relation is SourceRelation.TRAINING


def test_complete_ancestry_outputs_are_pinned() -> None:
    """b-979: complete walks and their consumer decisions, before the owner change.

    A shared parent stays in both branches. A registered table stays a
    resolved coefficient. Located not_printed stays a successful walk.
    The redox split still labels a complete reference against a resolved
    table.
    """

    from simulator.battery.enums import RawInputStatus
    from simulator.battery.score import lineage_complete_for
    from simulator.battery.validate import (
        _asset_ids,
        _inputs_registered_under_work,
        _observation_lineage,
        _table_ids,
        bound_work_inputs,
    )

    work = replace(
        F.work("pin-work"),
        source_ids=("pin-work", "pin-source"),
    )
    pdf, table = work.source_files.files
    work = replace(
        work,
        source_files=replace(
            work.source_files,
            files=(
                replace(pdf, asset_id="pin-pdf"),
                replace(table, asset_id="pin-table"),
            ),
        ),
    )
    experiment = F.tabulation_experiment(
        experiment_id="pin-exp", work_id=work.work_id
    )
    parent = replace(
        F.observation(
            "pin-parent",
            experiment.experiment_id,
            F.o2_identity(),
            Decimal("0"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="pin-source",
        ),
        read_from="pin-pdf",
    )
    left = F.observation(
        "pin-left",
        experiment.experiment_id,
        F.o2_identity(),
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_REDUCED,
        source_id="pin-source",
        derived_from=(parent.observation_id,),
        derivation=Derivation(
            relation="shared parent",
            inputs=(parent.observation_id,),
            parameters=(),
            output_unit="dimensionless",
        ),
    )
    left = replace(left, read_from="pin-pdf")
    right = replace(left, observation_id="pin-right")
    unprinted = F.observation(
        "pin-unprinted",
        experiment.experiment_id,
        F.o2_identity(),
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_REDUCED,
        source_id="pin-source",
        derived_from=(),
        derivation=Derivation(
            relation="inputs not printed",
            inputs=(),
            parameters=(),
            output_unit="dimensionless",
            raw_inputs=Located(
                State.of(RawInputStatus.NOT_PRINTED),
                locator=F.loc(),
            ),
        ),
    )
    unprinted = replace(unprinted, read_from="pin-pdf")
    table_reader = replace(parent, observation_id="pin-reader", read_from="pin-table")
    ref_work = replace(F.work("pin-ref-work"), source_ids=("pin-ref-work",))
    ref_experiment = F.tabulation_experiment(
        experiment_id="pin-ref-exp", work_id=ref_work.work_id
    )
    reference = F.observation(
        "pin-ref",
        ref_experiment.experiment_id,
        F.o2_identity(),
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="pin-ref-work",
    )
    observations = {
        row.observation_id: row
        for row in (parent, left, right, unprinted, table_reader, reference)
    }
    experiments = {
        experiment.experiment_id: experiment,
        ref_experiment.experiment_id: ref_experiment,
    }
    works = {work.work_id: work, ref_work.work_id: ref_work}
    table_ids = _table_ids(works)
    corpus_assets = _asset_ids(works)

    def ids_of(row_id: str) -> set[str]:
        result = _observation_lineage(
            row_id, observations, table_ids, asset_ids=corpus_assets
        )
        assert result.complete and result.ids is not None
        return set(result.ids)

    assert ids_of(parent.observation_id) == {parent.observation_id}
    assert ids_of(left.observation_id) == {left.observation_id, parent.observation_id}
    assert ids_of(right.observation_id) == {right.observation_id, parent.observation_id}
    assert ids_of(unprinted.observation_id) == {unprinted.observation_id}
    assert ids_of(table_reader.observation_id) == {
        table_reader.observation_id,
        "pin-table",
    }

    expected_alias = {
        parent.observation_id,
        left.observation_id,
        right.observation_id,
        unprinted.observation_id,
        table_reader.observation_id,
        "pin-table",
    }

    def assert_alias_complete() -> None:
        for alias in (work.work_id, "pin-source", "pin-pdf"):
            expanded = _inputs_registered_under_work(
                work, observations, experiments, table_ids
            )
            assert expanded.complete and expanded.ids is not None
            assert set(expanded.ids) == expected_alias
            assert lineage_complete_for(
                (alias,),
                works=works,
                observations=observations,
                experiments=experiments,
            ) is True
            assert (
                resolve_source_relation(
                    reference,
                    (alias,),
                    True,
                    works=works,
                    observations=observations,
                    experiments=experiments,
                )
                is SourceRelation.INDEPENDENT
            )
        assert lineage_complete_for(
            ("pin-table",),
            works=works,
            observations=observations,
            experiments=experiments,
        ) is True
        assert (
            resolve_source_relation(
                table_reader,
                ("pin-table",),
                True,
                works=works,
                observations=observations,
                experiments=experiments,
            )
            is SourceRelation.SAME_INPUT
        )

    assert_alias_complete()
    with bound_work_inputs(works, observations, experiments):
        assert_alias_complete()

    identity = _fe_ratio_identity()
    complete = F.observation(
        "pin-redox",
        "exp-1",
        identity,
        Decimal("0.4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    assert _compile_redox(complete)[0].source_relation is SourceRelation.INDEPENDENT
    calibration = replace(
        complete,
        observation_id="pin-redox-calibration",
        evidence=replace(complete.evidence, attribution="K&C88+; K&C91"),
    )
    assert _compile_redox(calibration)[0].source_relation is SourceRelation.TRAINING


def _count_work_input_lookups(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[int], list[tuple[int, bool]]]:
    """Track work expansions and bound lookups without measuring wall time."""

    import simulator.battery.validate as validate

    original_inputs_for_work = validate._inputs_for_work
    original_registered_inputs = validate._inputs_registered_under_work
    work_expansions = [0]
    registered_lookup_walks: list[tuple[int, bool]] = []

    def count_work_expansions(*args, **kwargs):
        work_expansions[0] += 1
        return original_inputs_for_work(*args, **kwargs)

    def count_registered_lookup(*args, **kwargs):
        before = work_expansions[0]
        result = original_registered_inputs(*args, **kwargs)
        registered_lookup_walks.append(
            (work_expansions[0] - before, result.complete)
        )
        return result

    monkeypatch.setattr(validate, "_inputs_for_work", count_work_expansions)
    monkeypatch.setattr(
        validate, "_inputs_registered_under_work", count_registered_lookup
    )
    return work_expansions, registered_lookup_walks


def test_indexed_work_inputs_match_independent_per_work_resolution() -> None:
    """The once-built work index preserves each standalone ancestry result."""

    import simulator.battery.validate as validate

    first_work = F.work("indexed-work-a")
    second_work = F.work("indexed-work-b")
    first_experiment = F.tabulation_experiment(
        experiment_id="indexed-exp-a", work_id=first_work.work_id
    )
    second_experiment = F.tabulation_experiment(
        experiment_id="indexed-exp-b", work_id=second_work.work_id
    )
    first_observation = F.observation(
        "indexed-observation-a",
        first_experiment.experiment_id,
        F.o2_identity(),
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    second_observation = F.observation(
        "indexed-observation-b",
        second_experiment.experiment_id,
        F.o2_identity(),
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    works = {
        first_work.work_id: first_work,
        second_work.work_id: second_work,
    }
    observations = {
        first_observation.observation_id: first_observation,
        second_observation.observation_id: second_observation,
    }

    class CountingExperiments(dict):
        def __init__(self, values):
            super().__init__(values)
            self.lookups = 0

        def get(self, key, default=None):
            self.lookups += 1
            return super().get(key, default)

    experiments = CountingExperiments(
        {
            first_experiment.experiment_id: first_experiment,
            second_experiment.experiment_id: second_experiment,
        }
    )
    indexes = validate._build_validation_indexes(works, observations, experiments)

    expected = {
        work.work_id: validate._inputs_for_work(
            work,
            observations,
            experiments,
            indexes.table_ids,
            asset_ids=indexes.asset_ids,
        )
        for work in works.values()
    }

    experiments.lookups = 0
    indexed = validate._index_work_inputs(
        works, observations, experiments, indexes
    )
    assert indexed == expected
    # Work grouping and quoted-source lineage each resolve an experiment.
    assert experiments.lookups == 2 * len(observations)
    assert expected[first_work.work_id].ids == {
        first_observation.observation_id,
        "nasa-cea-thermo",
    }
    assert expected[second_work.work_id].ids == {
        second_observation.observation_id,
        "nasa-cea-thermo",
    }


def test_bound_lineage_cache_preserves_ancestry_and_residual_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One bound snapshot serves four resolutions and preserves residual bytes."""

    import simulator.battery.score as score_module
    from simulator.battery.records import Derivation
    from simulator.battery.validate import (
        _resolve_coefficient_sources,
        bound_work_inputs,
    )

    work = F.work("lineage-cache-work")
    experiment = F.tabulation_experiment(
        experiment_id="lineage-cache-exp", work_id=work.work_id
    )
    rows = [
        F.observation(
            "lineage-cache-0",
            experiment.experiment_id,
            F.o2_identity(),
            Decimal("0"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="janaf-4th",
        )
    ]
    for index in range(1, 4):
        parent = rows[-1]
        rows.append(
            F.observation(
                f"lineage-cache-{index}",
                experiment.experiment_id,
                F.o2_identity(),
                Decimal("0"),
                evidence=EvidenceClass.MEASURED_REDUCED,
                source_id="janaf-4th",
                derived_from=(parent.observation_id,),
                derivation=Derivation(
                    relation="reduced from the preceding printed row",
                    inputs=(parent.observation_id,),
                    parameters=(),
                    output_unit="kJ/mol",
                ),
            )
        )

    class CountingObservations(dict):
        def __init__(self, values):
            super().__init__(values)
            self.lineage_lookups = 0

        def get(self, key, default=None):
            self.lineage_lookups += 1
            return super().get(key, default)

    observations = CountingObservations(
        {row.observation_id: row for row in rows}
    )
    works = {work.work_id: work}
    experiments = {experiment.experiment_id: experiment}
    baseline = _resolve_coefficient_sources(
        (work.work_id,), observations, works, experiments
    )
    assert baseline.complete and baseline.ids is not None
    single_resolution_lookups = observations.lineage_lookups
    for _ in range(3):
        assert (
            _resolve_coefficient_sources(
                (work.work_id,), observations, works, experiments
            )
            == baseline
        )
    uncached_lookups = observations.lineage_lookups
    assert single_resolution_lookups > 0
    # Each unbound call builds its own validation index and walks the four-row
    # derivation chain. No index is shared between these calls, so all four
    # repeats pay one full resolution each.
    assert uncached_lookups == 4 * single_resolution_lookups

    observations.lineage_lookups = 0
    context = replace(
        _context(work, experiment, *rows),
        works=works,
        observations=observations,
        experiments=experiments,
    )
    reference = rows[-1]
    prediction = _predict(
        Decimal("0"), reference.identity, coefficient_sources=(work.work_id,)
    )
    residual_without_cache, candidate_without_cache = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        prediction=prediction,
        comparison_ids={reference.observation_id},
    )
    residual_line_without_cache = dumps_residual_line(
        residual_without_cache, candidate_without_cache
    )

    score_index_builds = [0]
    original_build_validation_indexes = score_module._build_validation_indexes

    def count_score_index_builds(*args, **kwargs):
        score_index_builds[0] += 1
        return original_build_validation_indexes(*args, **kwargs)

    monkeypatch.setattr(
        score_module, "_build_validation_indexes", count_score_index_builds
    )
    work_expansions, registered_lookup_walks = _count_work_input_lookups(monkeypatch)
    observations.lineage_lookups = 0
    with bound_work_inputs(works, observations, experiments):
        cached_results = [
            _resolve_coefficient_sources(
                (work.work_id,), observations, works, experiments
            )
            for _ in range(4)
        ]
        index_lookups = observations.lineage_lookups
        score_index_builds_before_compile = score_index_builds[0]
        assert work_expansions[0] == 1
        registered_lookup_walks.clear()
        residual_with_cache, candidate_with_cache = compile_residual(
            reference,
            Engine.INTERNAL_ANALYTICAL,
            context=context,
            prediction=prediction,
            comparison_ids={reference.observation_id},
        )
        score_index_builds_after_compile = score_index_builds[0]
        work_expansions_after_compile = work_expansions[0]

    assert cached_results == [baseline] * 4
    # Binding eagerly builds the same one-work snapshot index used by one
    # unbound resolution. Its source-lineage memo makes the next three calls
    # free, so the bound four-pack costs exactly one resolution.
    assert index_lookups == single_resolution_lookups
    assert work_expansions_after_compile == 1
    # The compiled residual reuses that already complete source lineage. It
    # does not repeat a registered-input walk or rebuild the scorer index.
    assert registered_lookup_walks == []
    assert score_index_builds_before_compile == 0
    assert score_index_builds_after_compile == 0
    assert residual_without_cache.source_relation is SourceRelation.SAME_INPUT
    assert residual_with_cache.source_relation is SourceRelation.SAME_INPUT
    assert dumps_residual_line(
        residual_with_cache, candidate_with_cache
    ) == residual_line_without_cache


def test_nasa9_comparisons_reuse_one_work_lineage_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The production NASA-9 helper binds the same maps passed to residuals."""

    import simulator.battery.compilation_tier as compilation_tier
    from simulator.battery.compilation_tier import (
        ThermoAttempt,
        _nasa9_fit_comparisons,
        _nasa9_fit_temperature_grid,
    )
    from simulator.battery.generators import compilation_thermo_fits
    from simulator.battery.records import Locator

    work = F.work("nasa9-cache-work")
    experiment = F.tabulation_experiment(
        experiment_id="nasa9-cache-exp", work_id=work.work_id
    )

    def cp_identity(temperature: Decimal) -> Identity:
        identity = F.oxide_identity(
            "MgO",
            Phase.CR,
            T_K=temperature,
            per=PerBasis.MOL_SPECIES,
            polymorph=Polymorph.PERICLASE.value,
            metal_formula="Mg",
        )
        return replace(
            identity,
            quantity=Quantity.CP,
            reaction=State.not_applicable("not a formation quantity"),
            formation_elements=State.not_applicable("not a formation quantity"),
        )

    rows = tuple(
        replace(
            F.observation(
                f"nasa9-cache-{index}",
                experiment.experiment_id,
                cp_identity(temperature),
                Decimal("1.25"),
                source_id="janaf-4th",
            ),
            locator=Locator(table="fixture-table", record="fixture-table"),
        )
        for index, temperature in enumerate((Decimal("1000"), Decimal("1100")))
    )

    class CountingObservations(dict):
        def __init__(self, values):
            super().__init__(values)
            self.lineage_lookups = 0

        def get(self, key, default=None):
            self.lineage_lookups += 1
            return super().get(key, default)

    observations = CountingObservations(
        {row.observation_id: row for row in rows}
    )
    works = {work.work_id: work}
    experiments = {experiment.experiment_id: experiment}
    context = replace(
        _context(work, experiment, *rows),
        works=works,
        observations=observations,
        experiments=experiments,
    )
    assert context.works is works
    assert context.observations is observations
    assert context.experiments is experiments

    record = {
        "status": "accepted",
        "record_id": "nasa9-cache-fit",
        "source_record_id": "fixture-table",
        "formula": "MgO",
        "phase": "cr:periclase",
        "validity": {"T_min_K": 900.0, "T_max_K": 1200.0},
        "residual_summary": {
            Quantity.CP.value: {
                "n": 2,
                "max_abs": 0.0,
                "gate_tolerance": 1.0,
            }
        },
        "formation_capable": False,
    }
    monkeypatch.setattr(
        compilation_thermo_fits,
        "sidecar_element_reference_curves",
        lambda _records: {},
    )
    monkeypatch.setattr(
        compilation_thermo_fits,
        "evaluate_sidecar_fit",
        lambda *_args, **_kwargs: (1.25, None),
    )
    monkeypatch.setattr(
        compilation_tier,
        "predict_thermo_attempt",
        lambda _engine, _observation, **_kwargs: ThermoAttempt(
            value=Decimal("1.25"),
            unit=QUANTITY_UNITS[Quantity.CP],
            authority=Authority.BRIDGE,
            notices=(),
            refusal_reason=None,
            refusal_detail={},
            call_evidence="nasa9-cache-test",
            coefficient_sources=(work.work_id,),
        ),
    )

    work_expansions, registered_lookup_walks = _count_work_input_lookups(monkeypatch)
    comparisons = _nasa9_fit_comparisons(
        context,
        engines=(Engine.THERMOENGINE,),
        invoke_pure_phase=False,
        fit_records=(record,),
    )

    assert len(comparisons) == len(
        _nasa9_fit_temperature_grid(Decimal("900"), Decimal("1200"))
    )
    assert all(
        item.residual.source_relation is SourceRelation.SAME_INPUT
        for item in comparisons
    )
    assert work_expansions[0] == 1
    # The first generated grid point resolves the work's registered inputs;
    # the snapshot memo serves the remaining points without another lookup.
    # Each reference still gets its own ancestry classification.
    assert len(registered_lookup_walks) == 1
    assert all(
        walks == 0 and complete for walks, complete in registered_lookup_walks
    )
    # Building that index reads each of the two fixture observations once;
    # both comparison lookups then hit its memoized lineages.
    assert observations.lineage_lookups == len(rows)


def _alias_fixture(prefix: str):
    work = replace(
        F.work(f"{prefix}-work"),
        source_ids=(f"{prefix}-work", f"{prefix}-source"),
    )
    pdf, table = work.source_files.files
    work = replace(
        work,
        source_files=replace(
            work.source_files,
            files=(
                replace(pdf, asset_id=f"{prefix}-pdf"),
                replace(table, asset_id=f"{prefix}-table"),
            ),
        ),
    )
    experiment = F.tabulation_experiment(
        experiment_id=f"{prefix}-exp", work_id=work.work_id
    )
    reference_work = replace(
        F.work(f"{prefix}-ref-work"), source_ids=(f"{prefix}-ref-work",)
    )
    reference_experiment = F.tabulation_experiment(
        experiment_id=f"{prefix}-ref-exp", work_id=reference_work.work_id
    )
    reference = F.observation(
        f"{prefix}-ref",
        reference_experiment.experiment_id,
        F.o2_identity(),
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=f"{prefix}-ref-work",
    )
    return work, experiment, reference_work, reference_experiment, reference


def _assert_alias_failure(work, experiment, rows, aliases, failure) -> None:
    from simulator.battery.score import lineage_complete_for
    from simulator.battery.validate import (
        _resolve_coefficient_sources,
        bound_work_inputs,
    )

    _prefix, _exp, reference_work, reference_experiment, reference = _alias_fixture(
        "holder"
    )
    del _prefix, _exp
    observations = {row.observation_id: row for row in rows}
    observations[reference.observation_id] = reference
    experiments = {
        experiment.experiment_id: experiment,
        reference_experiment.experiment_id: reference_experiment,
    }
    works = {work.work_id: work, reference_work.work_id: reference_work}

    def check() -> None:
        for alias in aliases:
            resolved = _resolve_coefficient_sources(
                (alias,), observations, works, experiments
            )
            assert resolved.failure is failure
            assert (
                lineage_complete_for(
                    (alias,),
                    works=works,
                    observations=observations,
                    experiments=experiments,
                )
                is False
            )
            assert (
                resolve_source_relation(
                    reference,
                    (alias,),
                    True,
                    works=works,
                    observations=observations,
                    experiments=experiments,
                )
                is SourceRelation.UNKNOWN
            )

    check()
    with bound_work_inputs(works, observations, experiments):
        check()


def test_unresolvable_derivation_input_is_incomplete() -> None:
    """b-979: a qualified pointer that is not in the store is not dropped."""

    from simulator.battery.validate import AncestryFailure, _observation_lineage, _table_ids

    work, experiment, reference_work, reference_experiment, reference = _alias_fixture(
        "missing-input"
    )
    parent = replace(
        F.observation(
            "missing-input-parent",
            experiment.experiment_id,
            F.o2_identity(),
            Decimal("0"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="missing-input-source",
        ),
        read_from="missing-input-pdf",
    )
    child = replace(
        F.observation(
            "missing-input-child",
            experiment.experiment_id,
            F.o2_identity(),
            Decimal("0"),
            evidence=EvidenceClass.MEASURED_REDUCED,
            source_id="missing-input-source",
            derived_from=(parent.observation_id,),
            derivation=Derivation(
                relation="qualified pointer",
                inputs=(parent.observation_id, "other::missing"),
                parameters=(),
                output_unit="dimensionless",
            ),
        ),
        read_from="missing-input-pdf",
    )
    observations = {parent.observation_id: parent, child.observation_id: child}
    table_ids = _table_ids({work.work_id: work})
    own_assets = {asset.asset_id for asset in work.source_files.files}
    assert _observation_lineage(
        parent.observation_id, observations, table_ids, asset_ids=own_assets
    ).complete
    assert (
        _observation_lineage(
            child.observation_id, observations, table_ids, asset_ids=own_assets
        ).failure
        is AncestryFailure.UNRESOLVABLE_INPUT
    )
    pdf_id = "missing-input-pdf"
    registered = replace(
        F.observation(
            "missing-input-registered-pdf",
            experiment.experiment_id,
            F.o2_identity(),
            Decimal("0"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="missing-input-source",
            derived_from=(),
            derivation=Derivation(
                relation="read from the source pdf",
                inputs=(pdf_id,),
                parameters=(),
                output_unit="dimensionless",
            ),
        ),
        read_from=pdf_id,
    )
    asset_ids = {asset.asset_id for asset in work.source_files.files}
    registered_ids = {registered.observation_id: registered}
    bare = _observation_lineage(
        registered.observation_id, registered_ids, table_ids
    )
    assert bare.failure is AncestryFailure.UNRESOLVABLE_INPUT
    registered_walk = _observation_lineage(
        registered.observation_id,
        registered_ids,
        table_ids,
        asset_ids=asset_ids,
    )
    assert registered_walk.complete
    assert registered_walk.ids == frozenset({registered.observation_id})
    registered_observations = {
        registered.observation_id: registered,
        reference.observation_id: reference,
    }
    assert (
        resolve_source_relation(
            registered,
            ("missing-input-table",),
            True,
            works={work.work_id: work, reference_work.work_id: reference_work},
            observations=registered_observations,
            experiments={
                experiment.experiment_id: experiment,
                reference_experiment.experiment_id: reference_experiment,
            },
        )
        is SourceRelation.INDEPENDENT
    )
    _assert_alias_failure(
        work,
        experiment,
        (parent, child),
        (
            child.observation_id,
            work.work_id,
            "missing-input-source",
            "missing-input-pdf",
        ),
        AncestryFailure.UNRESOLVABLE_INPUT,
    )


def test_cyclic_ancestry_is_incomplete() -> None:
    """b-979: an active cycle is incomplete. A shared parent stays complete."""

    from simulator.battery.validate import AncestryFailure, _observation_lineage, _table_ids

    work, experiment, *_rest = _alias_fixture("cycle")
    own_assets = {asset.asset_id for asset in work.source_files.files}
    left = replace(
        F.observation(
            "cycle-left",
            experiment.experiment_id,
            F.o2_identity(),
            Decimal("0"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="cycle-source",
        ),
        derived_from=("cycle-right",),
        read_from="cycle-pdf",
    )
    right = replace(left, observation_id="cycle-right", derived_from=("cycle-left",))
    observations = {left.observation_id: left, right.observation_id: right}
    table_ids = _table_ids({work.work_id: work})
    assert (
        _observation_lineage(
            left.observation_id, observations, table_ids, asset_ids=own_assets
        ).failure
        is AncestryFailure.CYCLE
    )
    assert (
        _observation_lineage(
            right.observation_id, observations, table_ids, asset_ids=own_assets
        ).failure
        is AncestryFailure.CYCLE
    )
    input_left = replace(
        F.observation(
            "input-cycle-left",
            experiment.experiment_id,
            F.o2_identity(),
            Decimal("0"),
            evidence=EvidenceClass.MEASURED_REDUCED,
            source_id="cycle-source",
            derived_from=(),
            derivation=Derivation(
                relation="input cycle",
                inputs=("input-cycle-right",),
                parameters=(),
                output_unit="dimensionless",
            ),
        ),
        read_from="cycle-pdf",
    )
    input_right = replace(
        input_left,
        observation_id="input-cycle-right",
        derivation=replace(input_left.derivation, inputs=("input-cycle-left",)),
    )
    input_observations = {
        input_left.observation_id: input_left,
        input_right.observation_id: input_right,
    }
    assert (
        _observation_lineage(
            input_left.observation_id,
            input_observations,
            table_ids,
            asset_ids=own_assets,
        ).failure
        is AncestryFailure.CYCLE
    )
    _assert_alias_failure(
        work,
        experiment,
        (left, right),
        (left.observation_id, work.work_id, "cycle-source", "cycle-pdf"),
        AncestryFailure.CYCLE,
    )
    parent = replace(
        F.observation(
            "dag-parent",
            experiment.experiment_id,
            F.o2_identity(),
            Decimal("0"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="cycle-source",
        ),
        read_from="cycle-pdf",
    )
    dag_left = replace(left, observation_id="dag-left", derived_from=("dag-parent",))
    dag_right = replace(right, observation_id="dag-right", derived_from=("dag-parent",))
    dag = {
        parent.observation_id: parent,
        dag_left.observation_id: dag_left,
        dag_right.observation_id: dag_right,
    }
    assert _observation_lineage(
        dag_left.observation_id, dag, table_ids, asset_ids=own_assets
    ).complete
    assert _observation_lineage(
        dag_right.observation_id, dag, table_ids, asset_ids=own_assets
    ).complete


def test_missing_experiment_map_alias_is_incomplete() -> None:
    """b-979: a missing experiment map does not certify the table assets alone."""

    from simulator.battery.score import lineage_complete_for
    from simulator.battery.validate import (
        AncestryFailure,
        _inputs_for_work,
        _inputs_registered_under_work,
        _observation_lineage,
        _resolve_coefficient_sources,
        _table_ids,
        bound_work_inputs,
    )

    work, experiment, *_rest = _alias_fixture("membership")
    printed = _printed_unresolved_observation(
        "membership-b",
        experiment.experiment_id,
        derived_from=(),
    )
    observations = {printed.observation_id: printed}
    works = {work.work_id: work}
    table_ids = _table_ids(works)
    assert (
        _observation_lineage(printed.observation_id, observations, table_ids).failure
        is AncestryFailure.PRINTED_UNRESOLVED
    )
    maps: tuple[Mapping[str, object] | None, ...] = (
        None,
        {},
        {"other-exp": experiment},
    )
    aliases = (work.work_id, "membership-source", "membership-pdf")
    for experiments in maps:
        assert (
            _inputs_for_work(work, observations, experiments, table_ids).failure
            is AncestryFailure.MISSING_EXPERIMENT_MAP
        )

        def check() -> None:
            assert (
                _inputs_registered_under_work(
                    work, observations, experiments, table_ids
                ).failure
                is AncestryFailure.MISSING_EXPERIMENT_MAP
            )
            for alias in aliases:
                assert (
                    _resolve_coefficient_sources(
                        (alias,), observations, works, experiments
                    ).failure
                    is AncestryFailure.MISSING_EXPERIMENT_MAP
                )
                assert (
                    lineage_complete_for(
                        (alias,),
                        works=works,
                        observations=observations,
                        experiments=experiments,
                    )
                    is False
                )

        check()
        with bound_work_inputs(works, observations, experiments):
            check()


def test_unknown_alias_is_incomplete() -> None:
    """b-979: an unmatched work, source, or PDF string is an unknown alias."""

    from simulator.battery.score import lineage_complete_for
    from simulator.battery.validate import (
        AncestryFailure,
        _resolve_coefficient_sources,
        bound_work_inputs,
    )

    work, experiment, reference_work, reference_experiment, reference = _alias_fixture(
        "unknown"
    )
    row = F.observation(
        "unknown-row",
        experiment.experiment_id,
        F.o2_identity(),
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="unknown-source",
    )
    observations = {row.observation_id: row, reference.observation_id: reference}
    experiments = {
        experiment.experiment_id: experiment,
        reference_experiment.experiment_id: reference_experiment,
    }
    works = {work.work_id: work, reference_work.work_id: reference_work}
    aliases = ("missing-work", "missing-source", "missing-pdf")

    def check() -> None:
        for alias in aliases:
            assert (
                _resolve_coefficient_sources(
                    (alias,), observations, works, experiments
                ).failure
                is AncestryFailure.UNKNOWN_ALIAS
            )
            assert (
                lineage_complete_for(
                    (alias,),
                    works=works,
                    observations=observations,
                    experiments=experiments,
                )
                is False
            )
            assert (
                resolve_source_relation(
                    reference,
                    (alias,),
                    True,
                    works=works,
                    observations=observations,
                    experiments=experiments,
                )
                is SourceRelation.UNKNOWN
            )

    check()
    with bound_work_inputs(works, observations, experiments):
        check()


def test_unresolved_read_from_is_incomplete() -> None:
    """b-979: an unresolved read_from is incomplete on the reference and as a coefficient."""

    from simulator.battery.validate import (
        AncestryFailure,
        _asset_ids,
        _observation_lineage,
        _table_ids,
    )

    work, experiment, *_rest = _alias_fixture("dangling-read")
    row = replace(
        F.observation(
            "dangling-read-row",
            experiment.experiment_id,
            F.o2_identity(),
            Decimal("0"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="dangling-read-source",
        ),
        read_from="missing::table",
    )
    works = {work.work_id: work}
    direct = _observation_lineage(
        row.observation_id,
        {row.observation_id: row},
        _table_ids(works),
        asset_ids=_asset_ids(works),
    )
    assert direct.failure is AncestryFailure.UNRESOLVABLE_INPUT
    _assert_alias_failure(
        work,
        experiment,
        (row,),
        (
            row.observation_id,
            work.work_id,
            "dangling-read-source",
            "dangling-read-pdf",
        ),
        AncestryFailure.UNRESOLVABLE_INPUT,
    )

    redox = replace(
        F.observation(
            "dangling-read-redox",
            "exp-1",
            _fe_ratio_identity(),
            Decimal("0.4"),
            evidence=EvidenceClass.MEASURED_DIRECT,
        ),
        read_from="missing::table",
    )
    redox_residual, redox_candidate = _compile_redox(redox)
    assert redox_residual.source_relation is SourceRelation.UNKNOWN
    assert redox_residual.score_eligible is False
    assert (
        "source_relation_independent_complete_ancestry" in redox_residual.exclusions
    )
    assert redox_candidate is not None and redox_candidate.engine is not None
    assert redox_candidate.engine.lineage_complete is True

    plain = replace(
        F.observation(
            "dangling-read-o2",
            "exp-1",
            F.o2_identity(),
            Decimal("0"),
            evidence=EvidenceClass.MEASURED_DIRECT,
        ),
        read_from="missing::table",
    )
    prediction = EnginePrediction(
        engine=Engine.INTERNAL_ANALYTICAL,
        channel="internal-analytical",
        execution=Execution(
            state=ExecutionState.PRODUCED, call_evidence="test:read-from"
        ),
        value=Decimal("0"),
        unit=QUANTITY_UNITS[Quantity.DELTA_FG],
        authority=Authority.CERTIFIED,
        coefficient_sources=("nasa-cea-thermo",),
        lineage_complete=True,
        identity=plain.identity,
    )
    plain_residual, plain_candidate = compile_residual(
        plain,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), F.tabulation_experiment(), plain),
        prediction=prediction,
        comparison_ids={plain.observation_id},
        derived_band=DecisionBand(
            Decimal("1"), QUANTITY_UNITS[Quantity.DELTA_FG], "test"
        ),
    )
    assert plain_residual.source_relation is SourceRelation.UNKNOWN
    assert plain_residual.score_eligible is False
    assert plain_candidate is not None and plain_candidate.engine is not None
    assert plain_candidate.engine.lineage_complete is True


def test_registered_read_from_stays_out_of_the_lineage() -> None:
    """b-979: a registered non-table read_from stays complete and out of the id set."""

    from simulator.battery.score import lineage_complete_for
    from simulator.battery.validate import (
        _asset_ids,
        _observation_lineage,
        _resolve_coefficient_sources,
        _table_ids,
        bound_work_inputs,
    )

    work = F.work("registered-read-work")
    experiment = F.tabulation_experiment(
        experiment_id="registered-read-exp", work_id=work.work_id
    )
    row = F.observation(
        "registered-read-row",
        experiment.experiment_id,
        F.o2_identity(),
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="janaf-4th",
    )
    assert row.read_from == "pdf-1"
    observations = {row.observation_id: row}
    experiments = {experiment.experiment_id: experiment}
    works = {work.work_id: work}
    table_ids = _table_ids(works)
    corpus = _asset_ids(works)
    member_ids = frozenset({row.observation_id, "nasa-cea-thermo"})

    def check() -> None:
        direct = _observation_lineage(
            row.observation_id, observations, table_ids, asset_ids=corpus
        )
        assert direct.complete and direct.ids == frozenset({row.observation_id})
        for alias in (work.work_id, "janaf-4th", "pdf-1"):
            expanded = _resolve_coefficient_sources(
                (alias,), observations, works, experiments
            )
            assert expanded.complete and expanded.ids == member_ids
            assert lineage_complete_for(
                (alias,),
                works=works,
                observations=observations,
                experiments=experiments,
            ) is True
        assert (
            resolve_source_relation(
                row,
                ("nasa-cea-thermo",),
                True,
                works=works,
                observations=observations,
                experiments=experiments,
            )
            is SourceRelation.INDEPENDENT
        )

    check()
    with bound_work_inputs(works, observations, experiments):
        check()


def test_cross_work_registered_asset_resolves_on_both_paths() -> None:
    """b-979: direct resolution and alias expansion accept the same cross-work asset."""

    from simulator.battery.validate import (
        AncestryFailure,
        _asset_ids,
        _observation_lineage,
        _resolve_coefficient_sources,
        _table_ids,
        bound_work_inputs,
    )

    wa, wa_experiment, *_rest_a = _alias_fixture("wa")
    wb, wb_experiment, *_rest_b = _alias_fixture("wb")
    parent = replace(
        F.observation(
            "wb-parent",
            wb_experiment.experiment_id,
            F.o2_identity(),
            Decimal("0"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="wb-source",
            derivation=Derivation(
                relation="source pdf",
                inputs=("wb-pdf",),
                parameters=(),
                output_unit="dimensionless",
            ),
        ),
        read_from="wb-pdf",
    )
    child = replace(
        F.observation(
            "wa-child",
            wa_experiment.experiment_id,
            F.o2_identity(),
            Decimal("0"),
            evidence=EvidenceClass.MEASURED_REDUCED,
            source_id="wa-source",
            derived_from=(parent.observation_id,),
            derivation=Derivation(
                relation="parent on the other work",
                inputs=(parent.observation_id,),
                parameters=(),
                output_unit="dimensionless",
            ),
        ),
        read_from="wa-pdf",
    )
    observations = {
        parent.observation_id: parent,
        child.observation_id: child,
    }
    experiments = {
        wa_experiment.experiment_id: wa_experiment,
        wb_experiment.experiment_id: wb_experiment,
    }
    works = {wa.work_id: wa, wb.work_id: wb}
    table_ids = _table_ids(works)
    corpus = _asset_ids(works)
    direct_ids = frozenset({child.observation_id, parent.observation_id})
    alias_ids = direct_ids | {"wa-table"}

    def check() -> None:
        direct = _observation_lineage(
            child.observation_id, observations, table_ids, asset_ids=corpus
        )
        assert direct.complete and direct.ids == direct_ids
        resolved = _resolve_coefficient_sources(
            (child.observation_id,), observations, works, experiments
        )
        assert resolved.complete and resolved.ids == direct_ids
        for alias in (wa.work_id, "wa-source", "wa-pdf"):
            expanded = _resolve_coefficient_sources(
                (alias,), observations, works, experiments
            )
            assert expanded.complete and expanded.ids == alias_ids
            assert "wb-pdf" not in expanded.ids

    check()
    with bound_work_inputs(works, observations, experiments):
        check()

    bad = replace(
        child,
        observation_id="wa-bad",
        derivation=replace(child.derivation, inputs=("not-a-real-asset",)),
    )
    bad_observations = {
        bad.observation_id: bad,
        parent.observation_id: parent,
    }
    assert (
        _observation_lineage(
            bad.observation_id, bad_observations, table_ids, asset_ids=corpus
        ).failure
        is AncestryFailure.UNRESOLVABLE_INPUT
    )
    assert (
        _resolve_coefficient_sources(
            (wa.work_id,), bad_observations, works, experiments
        ).failure
        is AncestryFailure.UNRESOLVABLE_INPUT
    )


def test_printed_unresolved_redox_coefficient_stays_unknown() -> None:
    """b-979: incomplete coefficient ancestry is not relabeled by Fe redox."""

    from simulator.battery.enums import RawInputStatus

    identity = _fe_ratio_identity()
    experiment = F.tabulation_experiment()
    work = F.work()
    printed = F.observation(
        "redox-coefficient",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_REDUCED,
        derived_from=(),
        derivation=Derivation(
            relation="printed redox inputs",
            inputs=(),
            parameters=(),
            output_unit="dimensionless",
            raw_inputs=Located(
                State.of(RawInputStatus.PRINTED_UNRESOLVED),
                locator=F.loc(),
            ),
        ),
    )
    reference = F.observation(
        "redox-reference",
        experiment.experiment_id,
        identity,
        Decimal("0.4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    calibration = replace(
        reference,
        observation_id="redox-reference-calibration",
        evidence=replace(reference.evidence, attribution="K&C88+; K&C91"),
    )
    aliases = (
        printed.observation_id,
        work.work_id,
        "janaf-4th",
        "pdf-1",
    )
    for row in (reference, calibration):
        for alias in aliases:
            prediction = EnginePrediction(
                engine=Engine.INTERNAL_ANALYTICAL,
                channel="internal-analytical",
                execution=Execution(
                    state=ExecutionState.PRODUCED, call_evidence="test:redox"
                ),
                value=Decimal("0.4"),
                unit=QUANTITY_UNITS[Quantity.FE3_FE2_RATIO],
                authority=Authority.CERTIFIED,
                coefficient_sources=(alias,),
                lineage_complete=True,
                identity=row.identity,
            )
            residual, candidate = compile_residual(
                row,
                Engine.INTERNAL_ANALYTICAL,
                context=_context(work, experiment, row, printed),
                prediction=prediction,
                comparison_ids={row.observation_id},
                derived_band=DecisionBand(
                    Decimal("1"), "dimensionless", "test-dex"
                ),
            )
            assert residual.source_relation is SourceRelation.UNKNOWN
            assert residual.score_eligible is False
            assert candidate is not None
            assert candidate.engine is not None
            assert candidate.engine.lineage_complete is False
    table_prediction = EnginePrediction(
        engine=Engine.INTERNAL_ANALYTICAL,
        channel="internal-analytical",
        execution=Execution(state=ExecutionState.PRODUCED, call_evidence="test:redox"),
        value=Decimal("0.4"),
        unit=QUANTITY_UNITS[Quantity.FE3_FE2_RATIO],
        authority=Authority.CERTIFIED,
        coefficient_sources=("nasa-cea-thermo",),
        lineage_complete=True,
        identity=reference.identity,
    )
    table_residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(work, experiment, reference, printed),
        prediction=table_prediction,
        comparison_ids={reference.observation_id},
        derived_band=DecisionBand(Decimal("1"), "dimensionless", "test-dex"),
    )
    assert table_residual.source_relation is SourceRelation.INDEPENDENT


def test_openimcc_candidate_alias_has_complete_lineage_mapping() -> None:
    from simulator.battery.score import (
        ENGINE_COEFFICIENT_SOURCES,
        expand_coefficient_sources,
        lineage_complete_for,
    )
    from simulator.battery.source_lineage import openimcc_pack_coefficient_sources

    candidate_sources = (
        *ENGINE_COEFFICIENT_SOURCES[Engine.OPENIMCC],
        *openimcc_pack_coefficient_sources("1.0.2"),
        "openimcc-pack-version:1.0.2",
        "openimcc-pack-digest:sha256:test",
        "openimcc-engine-binding:sha256:test",
        "openimcc-melt-binding:sha256:test",
        "openimcc-condensate-table:sha256:test",
        "openimcc-gas-table:sha256:test",
    )
    expanded = expand_coefficient_sources(candidate_sources)
    assert "openimcc-v1.0.2" in candidate_sources
    assert "sf04-magma-companion-workbook" in expanded
    assert lineage_complete_for(candidate_sources) is True
    current = openimcc_pack_coefficient_sources("1.0.6-d066-v4")
    assert "sf04-magma-companion-workbook" in expand_coefficient_sources(current)
    assert lineage_complete_for(current)
    d066_source = openimcc_pack_coefficient_sources("1.0.3-d066-v1")
    assert d066_source == ("openimcc-v1.0.3-d066-v1",)
    assert "sf04-magma-companion-workbook" in expand_coefficient_sources(
        d066_source
    )


@pytest.mark.parametrize(
    "candidate_sources",
    [
        pytest.param(
            ("openimcc-pack-version:1.0.2",),
            id="metadata-only",
        ),
        pytest.param(
            ("openimcc-condensate-table:sf04-magma-companion-workbook",),
            id="prefix-concealed",
        ),
        pytest.param(
            (
                "openimcc-pack-version:1.0.2",
                "openimcc-pack-digest:sha256:test",
                "openimcc-engine-binding:sha256:test",
                "openimcc-melt-binding:sha256:test",
                "openimcc-condensate-table:sha256:test",
                "openimcc-gas-table:sha256:test",
            ),
            id="empty-after-strip",
        ),
    ],
)
def test_openimcc_metadata_lineage_fails_closed(
    candidate_sources: tuple[str, ...],
) -> None:
    from simulator.battery.score import lineage_complete_for

    reference = F.observation(
        "metadata-lineage-reference",
        "metadata-lineage-exp",
        F.o2_identity(),
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    observations = {reference.observation_id: reference}
    experiments = {
        reference.experiment_id: F.tabulation_experiment(
            experiment_id=reference.experiment_id,
        )
    }
    assert lineage_complete_for(candidate_sources) is False
    assert (
        resolve_source_relation(
            reference,
            candidate_sources,
            True,
            works={},
            observations=observations,
            experiments=experiments,
        )
        is SourceRelation.UNKNOWN
    )


def _openimcc_lineage_validation_case(coefficient_sources: tuple[str, ...]):
    reference_work = F.work("reference-work")
    reference_experiment = F.tabulation_experiment(
        experiment_id="reference-exp", work_id=reference_work.work_id
    )
    identity = F.o2_identity()
    reference = F.observation(
        "lineage-reference",
        reference_experiment.experiment_id,
        identity,
        Decimal("0"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=reference_work.work_id,
    )
    source_work = replace(
        F.work("sf04-work"),
        source_ids=("sf04-work", "sf04-magma-companion-workbook"),
    )
    source_experiment = F.tabulation_experiment(
        experiment_id="sf04-exp", work_id=source_work.work_id
    )
    source_observation = F.observation(
        "sf04-input",
        source_experiment.experiment_id,
        identity,
        Decimal("0"),
        source_id=source_work.work_id,
    )
    candidate = F.observation(
        "engine:openimcc:lineage-reference",
        reference_experiment.experiment_id,
        identity,
        Decimal("0"),
        evidence=EvidenceClass.ENGINE_PREDICTION,
        source_id=reference.source_id or "reference-work",
        engine=EngineTrace(
            name=Engine.OPENIMCC,
            channel="openimcc",
            run_id="openimcc:test",
            coefficient_sources=coefficient_sources,
            lineage_complete=True,
        ),
        authority=Authority.CERTIFIED,
    )
    numeric = ResidualNumeric(
        operation=MetricOperation.ABSOLUTE,
        unit="kJ_per_declared_mol_basis",
        value=Decimal("0"),
        decision_band=DecisionBand(Decimal("1"), "kJ_per_declared_mol_basis", "test"),
    )
    residual = F.residual(
        "lineage-validation",
        reference.observation_id,
        candidate=candidate.observation_id,
        status=ResidualStatus.MATCH,
        rail=Rail.THERMOCHEMISTRY,
        score_eligible=True,
        numeric=numeric,
        source_relation=SourceRelation.INDEPENDENT,
        experiment_id=reference_experiment.experiment_id,
        quantity=Quantity.DELTA_FG,
    )
    return (
        residual,
        {
            reference.observation_id: reference,
            candidate.observation_id: candidate,
            source_observation.observation_id: source_observation,
        },
        {
            reference_experiment.experiment_id: reference_experiment,
            source_experiment.experiment_id: source_experiment,
        },
        {reference_work.work_id: reference_work, source_work.work_id: source_work},
    )


def test_openimcc_lineage_metadata_passes_residual_validation() -> None:
    residual, observations, experiments, works = _openimcc_lineage_validation_case(
        (
            "sf04-magma-companion-workbook",
            "openimcc-pack-version:1.0.2",
            "openimcc-pack-digest:sha256:test",
            "openimcc-engine-binding:sha256:test",
            "openimcc-melt-binding:sha256:test",
            "openimcc-condensate-table:sha256:test",
            "openimcc-gas-table:sha256:test",
        )
    )
    assert validate_residual(
        residual,
        observations,
        experiments,
        works,
    ) == []


def test_openimcc_metadata_only_lineage_fails_residual_validation() -> None:
    residual, observations, experiments, works = _openimcc_lineage_validation_case(
        (
            "openimcc-pack-version:1.0.2",
            "openimcc-pack-digest:sha256:test",
            "openimcc-engine-binding:sha256:test",
            "openimcc-melt-binding:sha256:test",
            "openimcc-condensate-table:sha256:test",
            "openimcc-gas-table:sha256:test",
        )
    )
    issues = validate_residual(residual, observations, experiments, works)
    assert any(
        issue.path == "residual.source_relation"
        and issue.reason is RefusalReason.LINEAGE_UNKNOWN
        for issue in issues
    )


def test_missing_live_result_is_coverage_failure() -> None:
    record = PinBandRecord(
        key="missing",
        expected_outcome="match",
        evidence="test",
        centre=Decimal("0"),
        metric_operation="dex",
        metric_unit="dimensionless",
        pin_band_value=Decimal("0.01"),
        pin_band_unit="dimensionless",
    )
    failures = pin_failures([], [record], observations={})
    assert failures == [
        {
            "reason": "no_live_residual_for_reference",
            "unattributed_unmatched_count": 1,
        }
    ]


def _pin_test_observations() -> dict[str, dict[str, str]]:
    return {
        "pin-ref": {
            "observation_id": "pin-ref",
            "source_id": "public-pin-fixture-source",
        },
        "pin-candidate": {
            "observation_id": "pin-candidate",
            "source_id": "public-pin-fixture-source",
            "experiment_id": "exp-1",
        },
    }


def _pin_test_record(channel: str) -> PinBandRecord:
    return PinBandRecord(
        key=f"pin-ref::delta_fG::thermochemistry::{channel}",
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="test",
        centre=Decimal("1"),
        metric_operation=MetricOperation.ABSOLUTE.value,
        metric_unit="kJ_per_declared_mol_basis",
        pin_band_value=Decimal("0.05"),
        pin_band_unit="kJ_per_declared_mol_basis",
    )


def _pin_test_residual(value: Decimal, *, rail: Rail = Rail.THERMOCHEMISTRY):
    return F.residual(
        key=f"pin-ref::delta_fG::{rail.value}::internal-analytical",
        reference="pin-ref",
        status=ResidualStatus.MATCH,
        rail=rail,
        numeric=ResidualNumeric(
            operation=MetricOperation.ABSOLUTE,
            unit="kJ_per_declared_mol_basis",
            value=value,
            decision_band=None,
        ),
    )


def test_pin_failures_matches_legacy_channel_by_identity() -> None:
    failures = pin_failures(
        [_pin_test_residual(Decimal("1.05"))],
        [_pin_test_record("ellingham")],
        observations=_pin_test_observations(),
    )

    assert failures == []


def test_pin_failures_report_definitional_exclusion_explicitly() -> None:
    residual = replace(
        _pin_test_residual(Decimal("1")),
        status=ResidualStatus.EXCLUDED,
        numeric=None,
        refusal=None,
        exclusion=ResidualExclusion(
            ResidualExclusionKind.DEFINITIONAL_IDENTITY,
            "element formation is a net-zero identity",
            "O2(g) -> O2(g)",
        ),
    )

    failures = pin_failures(
        [residual],
        [_pin_test_record("internal-analytical")],
        observations=_pin_test_observations(),
    )

    assert len(failures) == 1
    assert failures[0]["reason"] == "unexpected_definitional_exclusion"
    assert failures[0]["live"] == ResidualStatus.EXCLUDED.value


def test_pin_and_legacy_bucket_share_residual_status_tokens() -> None:
    from simulator.battery.enums import residual_status_token
    from simulator.battery.pins import _pin_live_comparison
    from simulator.battery.score import _legacy_bucket

    assert residual_status_token("typed-refusal") is ResidualStatus.REFUSED
    assert residual_status_token("typed_refusal") is ResidualStatus.REFUSED
    assert residual_status_token("unknown") is None
    assert _legacy_bucket({"status": "typed-refusal"}) == "refused"
    assert _legacy_bucket({"status": "failed-to-run"}) == "refused"
    assert _legacy_bucket({"status": "unknown"}) == "no_band"
    live = _pin_live_comparison(
        {
            "reference_id": "reference",
            "comparison_key": "janaf::record:T=1100::nasa_cea_9::delta_fG_kJ_mol",
            "quantity": "delta_fG",
            "comparison_channel": "nasa_cea_9",
            "status": "typed_refusal",
        }
    )
    assert live is not None and live.status is ResidualStatus.REFUSED


def test_pin_payloads_match_legacy_channel_by_identity() -> None:
    from simulator.battery.pins import _pin_failures_from_payloads

    comparisons: list[dict[str, str]] = []
    failures = _pin_failures_from_payloads(
        [
            {
                "key": "pin-ref::delta_fG::thermochemistry::internal-analytical",
                "reference": "pin-ref",
                "status": ResidualStatus.MATCH.value,
                "numeric": {"value": "1.01"},
                "source_relation": "derived",
                "execution": {"call_evidence": "fixture-call"},
            }
        ],
        [_pin_test_record("ellingham")],
        observations=_pin_test_observations(),
        comparisons=comparisons,
    )

    assert failures == []
    assert comparisons == [
        {
            "key": "pin-ref::delta_fG::thermochemistry::ellingham",
            "centre": "1",
            "pin_band": "0.05",
            "live": "1.01",
            "source": "internal-analytical",
            "source_relation": "derived",
            "call_evidence": "fixture-call",
        }
    ]


def test_pin_failures_deduplicate_identical_pin_keys() -> None:
    pin = _pin_test_record("internal-analytical")
    pin = replace(pin, aliases=(pin.key,), old_key=pin.key)

    failures = pin_failures(
        [_pin_test_residual(Decimal("1.01"))],
        [pin],
        observations=_pin_test_observations(),
    )

    assert failures == []


def test_compilation_pin_join_uses_sidecar_not_engine_residuals() -> None:
    comparisons: list[dict[str, str]] = []
    observations = _pin_test_observations()
    observations.update(
        {
            "pin-ref#t1100v1.03": {
                "observation_id": "pin-ref#t1100v1.03",
                "source_id": "public-pin-fixture-source",
            },
            "record": {
                "observation_id": "record",
                "source_id": "public-pin-fixture-source",
            },
        }
    )
    failures = pin_failures(
        [
            {
                "key": "pin-ref::delta_fG::thermochemistry::internal-analytical",
                "reference": "pin-ref",
                "status": ResidualStatus.MATCH.value,
                "numeric": {"value": "100"},
            }
        ],
        [_pin_test_record("nasa_cea_9")],
        observations=observations,
        compilation_comparisons=[
            {
                "reference_id": "pin-ref#t1100v1.03",
                "quantity": "delta_fG",
                "comparison_channel": "nasa_cea_9",
                "comparison_key": "janaf::record:T=1100::nasa_cea_9::delta_fG_kJ_mol",
                "status": ResidualStatus.MATCH.value,
                "value": "1.03",
                "band": "0.05",
            }
        ],
        comparisons=comparisons,
    )

    assert failures == []
    assert comparisons[0]["live"] == "1.03"
    assert comparisons[0]["source"] == "nasa_cea_9"
    assert comparisons[0]["within_pin_band"] == "true"


def test_pin_failures_reports_unmapped_channel() -> None:
    from simulator.battery.pins import _pin_failures_from_payloads

    failures = pin_failures(
        [_pin_test_residual(Decimal("1"))],
        [_pin_test_record("nasa_cea_vs_ellingham")],
        observations=_pin_test_observations(),
    )

    assert failures[0]["reason"] == "unmapped_pin_channel"
    assert failures[0]["channel"] == "nasa_cea_vs_ellingham"

    absent_unmapped_failures = pin_failures(
        [],
        [_pin_test_record("nasa_cea_vs_ellingham")],
        observations=_pin_test_observations(),
    )
    assert absent_unmapped_failures[0]["reason"] == "unmapped_pin_channel"

    exact_key_failures = _pin_failures_from_payloads(
        [
            {
                "key": "pin-ref::delta_fG::thermochemistry::nasa_cea_vs_ellingham",
                "reference": "pin-ref",
                "status": ResidualStatus.MATCH.value,
                "numeric": {"value": "1"},
            }
        ],
        [_pin_test_record("nasa_cea_vs_ellingham")],
        observations=_pin_test_observations(),
    )
    assert exact_key_failures[0]["reason"] == "unmapped_pin_channel"


def test_pin_failures_reports_ambiguous_matches() -> None:
    sidecar_rows = [
        {
            "reference_id": "pin-ref",
            "quantity": "delta_fG",
            "comparison_channel": "ellingham",
            "comparison_key": f"janaf::record-{index}:T=1100::ellingham::delta_fG_kJ_per_mol_O2",
            "status": ResidualStatus.MATCH.value,
            "value": "1",
            "band": "0.05",
        }
        for index in (1, 2)
    ]
    failures = pin_failures(
        [],
        [_pin_test_record("ellingham")],
        observations=_pin_test_observations(),
        compilation_comparisons=sidecar_rows,
    )

    assert failures[0]["reason"] == "ambiguous_compilation_comparison"
    assert len(failures[0]["candidate_keys"]) == 2


def test_pin_failures_rejects_outside_band_live_value() -> None:
    failures = pin_failures(
        [_pin_test_residual(Decimal("1.051"))],
        [_pin_test_record("ellingham")],
        observations=_pin_test_observations(),
    )

    assert failures[0]["reason"] == "outside_pin_band"
    assert failures[0]["source"] == "internal-analytical"


def test_pin_failure_heading_counts_detailed_and_unattributed_failures() -> None:
    from simulator.battery.score_report import _pin_failure_report_lines

    mixed = _pin_failure_report_lines(
        (
            {"key": "public-pin", "reason": "outside_pin_band"},
            {
                "reason": "unresolved_pin_failure",
                "unattributed_unmatched_count": 40,
            },
        )
    )
    unattributed = _pin_failure_report_lines(
        ({"reason": "unresolved_pin_failure", "unattributed_unmatched_count": 40},)
    )
    many_unattributed = _pin_failure_report_lines(
        ({"reason": "held_out_panel_pin", "unattributed_unmatched_count": 60},)
    )

    assert mixed[0].startswith("41 pin failures")
    assert any(
        line.endswith("40 unattributed | — | — | — |") for line in mixed
    )
    assert unattributed[0].startswith("40 pin failures")
    assert not any(line == "None." for line in unattributed)
    assert many_unattributed[0].startswith("60 pin failures")
    assert any("held_out_panel_pin: 60 unattributed" in line for line in many_unattributed)
    assert not any("10 more" in line for line in many_unattributed)


def _stamp(**overrides) -> dict:
    payload = {
        "kind": "battery_store_stamp",
        "revision": "aaa111ccc",
        "rows_in": 10,
        "observations": 20,
        "works": 2,
        "experiments": 3,
        "queue": 4,
        "hard_issues": 5,
    }
    payload.update(overrides)
    return payload


def test_store_stamp_mismatch_warns() -> None:
    from simulator.battery.score import store_stamp_mismatch_warning

    live = _stamp()
    recorded = _stamp(revision="bbb222ddd")
    warning = store_stamp_mismatch_warning(recorded, live)
    assert warning is not None
    assert "bbb222ddd" in warning
    assert "aaa111ccc" in warning


def test_store_stamp_match_is_silent() -> None:
    from simulator.battery.score import store_stamp_mismatch_warning

    live = _stamp()
    assert store_stamp_mismatch_warning(live, live) is None
    assert store_stamp_mismatch_warning(_stamp(), _stamp()) is None


def test_unstamped_residuals_warn() -> None:
    from simulator.battery.score import store_stamp_mismatch_warning

    live = _stamp()
    warning = store_stamp_mismatch_warning(None, live)
    assert warning is not None
    assert "no store revision" in warning
    assert "aaa111ccc" in warning


def test_emit_store_stamp_mismatch_is_reachable() -> None:
    from simulator.battery.score import emit_store_stamp_mismatch_warning

    live = _stamp()
    with pytest.warns(UserWarning, match="recorded store `bbb222ddd`"):
        warning = emit_store_stamp_mismatch_warning(_stamp(revision="bbb222ddd"), live)
    assert warning is not None
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert emit_store_stamp_mismatch_warning(live, live) is None
        assert caught == []


def test_write_residuals_stamps_derived_store_and_load_skips_it(tmp_path: Path) -> None:
    import json

    from simulator.battery.score import (
        STORE_STAMP_KIND,
        derive_store_stamp,
        load_residuals_jsonl,
        load_residuals_stamp,
        write_residuals_jsonl,
    )

    exp = F.tabulation_experiment()
    ident = F.o2_identity()
    residual, candidate = _compile(
        F.observation(
            "o2-ref",
            exp.experiment_id,
            ident,
            Decimal("0"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="work-1",
        ),
        exp,
        _predict(Decimal("0"), ident),
    )
    path = tmp_path / "residuals.jsonl"
    candidates = {}
    if candidate is not None:
        candidates[candidate.observation_id] = candidate
    write_residuals_jsonl((residual,), candidates, path)
    live = derive_store_stamp()
    stamp = load_residuals_stamp(path)
    assert stamp is not None
    assert stamp["kind"] == STORE_STAMP_KIND
    assert stamp["revision"] == live["revision"]
    assert stamp["observations"] == live["observations"]
    first = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert first["kind"] == STORE_STAMP_KIND
    rows = load_residuals_jsonl(path)
    assert len(rows) == 1
    assert rows[0]["key"] == residual.key
    assert "kind" not in rows[0] or rows[0].get("kind") != STORE_STAMP_KIND


def _streaming_score_fixture():
    from simulator.battery.records import Residual, ResidualRefusal
    from simulator.battery.score import rail_for_quantity

    work = F.work()
    experiment = F.tabulation_experiment(work_id=work.work_id)
    engine = Engine.INTERNAL_ANALYTICAL
    thermo_rail = rail_for_quantity(Quantity.DELTA_FG, species_formula="O2")
    unit = QUANTITY_UNITS[Quantity.DELTA_FG]
    observations = []
    origins: dict[str, str] = {}
    residuals: dict[str, Residual] = {}
    candidates: dict[str, object] = {}

    def add_residual(
        reference,
        *,
        rail,
        status,
        numeric=None,
        refusal=None,
        candidate_id=None,
        eligible=False,
    ):
        residual = Residual(
            key=f"fixture::{reference.observation_id}::{engine.value}",
            reference=reference.observation_id,
            execution=Execution(state=ExecutionState.NOT_PROBED),
            rail=rail,
            status=status,
            source_relation=SourceRelation.UNKNOWN,
            score_eligible=eligible,
            exclusions=(),
            notices=(),
            candidate=candidate_id,
            numeric=numeric,
            refusal=refusal,
        )
        residuals[reference.observation_id] = residual

    measured = F.observation(
        "fixture-measured-vapour",
        experiment.experiment_id,
        F.psat_identity("Na"),
        Decimal("0.5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=work.work_id,
    )
    candidate = F.observation(
        "fixture-vapour-candidate",
        experiment.experiment_id,
        F.psat_identity("Na"),
        Decimal("0.6"),
        evidence=EvidenceClass.MODEL_DERIVED,
        source_id=work.work_id,
    )
    observations.append(measured)
    measured_numeric = ResidualNumeric(
        MetricOperation.DEX,
        "dimensionless",
        Decimal("0.5"),
        DecisionBand(Decimal("1"), "dimensionless", "measured fixture band"),
    )
    add_residual(
        measured,
        rail=Rail.VAPOUR,
        status=ResidualStatus.MATCH,
        numeric=measured_numeric,
        candidate_id=candidate.observation_id,
        eligible=True,
    )
    candidates[candidate.observation_id] = candidate

    refusal_reference = F.observation(
        "fixture-measured-refusal",
        experiment.experiment_id,
        F.psat_identity("Mg"),
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=work.work_id,
    )
    observations.append(refusal_reference)
    add_residual(
        refusal_reference,
        rail=Rail.VAPOUR,
        status=ResidualStatus.REFUSED,
        refusal=ResidualRefusal(
            RefusalReason.UNSUPPORTED,
            {"reason": "fixture_unavailable"},
        ),
    )

    derived_values = ("0", "0", "0", "1", "1", "2", "2", "3", "4", "50")
    for index, raw_value in enumerate(derived_values):
        reference = F.observation(
            f"fixture-derived-{index:02d}",
            experiment.experiment_id,
            F.o2_identity(),
            Decimal(raw_value),
            evidence=EvidenceClass.COMPILATION_ASSESSED,
            admission=AdmissionStatus.PENDING,
            source_id="nist-janaf-4th",
        )
        observations.append(reference)
        origins[reference.observation_id] = (
            f"compilations-janaf/{reference.observation_id}.yaml"
        )
        add_residual(
            reference,
            rail=thermo_rail,
            status=ResidualStatus.NO_BAND,
            numeric=ResidualNumeric(
                MetricOperation.ABSOLUTE,
                unit,
                Decimal(raw_value),
                None,
            ),
        )

    no_band_reference = F.observation(
        "fixture-no-band",
        experiment.experiment_id,
        F.o2_identity(),
        Decimal("7"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        admission=AdmissionStatus.PENDING,
        source_id="other-compilation",
    )
    observations.append(no_band_reference)
    origins[no_band_reference.observation_id] = "compilations-other/no-band.yaml"
    add_residual(
        no_band_reference,
        rail=thermo_rail,
        status=ResidualStatus.NO_BAND,
        numeric=ResidualNumeric(
            MetricOperation.ABSOLUTE,
            unit,
            Decimal("7"),
            None,
        ),
    )

    printed_reference = F.observation(
        "fixture-printed",
        experiment.experiment_id,
        F.o2_identity(),
        Decimal("1"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        admission=AdmissionStatus.PENDING,
        source_id="nist-janaf-4th",
    )
    observations.append(printed_reference)
    origins[printed_reference.observation_id] = "compilations-janaf/printed.yaml"
    add_residual(
        printed_reference,
        rail=thermo_rail,
        status=ResidualStatus.MATCH,
        numeric=ResidualNumeric(
            MetricOperation.ABSOLUTE,
            unit,
            Decimal("1"),
            DecisionBand(
                Decimal("2"),
                unit,
                "printed_1sigma: source-printed uncertainty",
            ),
        ),
    )
    non_dex_dimensionless_reference = F.observation(
        "fixture-non-dex-dimensionless-band",
        experiment.experiment_id,
        F.o2_identity(),
        Decimal("3"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        admission=AdmissionStatus.PENDING,
        source_id="nist-janaf-4th",
    )
    observations.append(non_dex_dimensionless_reference)
    origins[non_dex_dimensionless_reference.observation_id] = (
        "compilations-janaf/fixture-log10-kf.yaml"
    )
    add_residual(
        non_dex_dimensionless_reference,
        rail=thermo_rail,
        status=ResidualStatus.MATCH,
        numeric=ResidualNumeric(
            MetricOperation.ABSOLUTE,
            "dimensionless",
            Decimal("3"),
            DecisionBand(
                Decimal("0.231"),
                "dimensionless",
                "printed_1sigma: source-printed uncertainty",
            ),
        ),
    )
    for reference_id, raw_value in (
        ("fixture-scaled-max-first", "0.240"),
        ("fixture-scaled-max-second", "-0.24"),
    ):
        reference = F.observation(
            reference_id,
            experiment.experiment_id,
            replace(F.o2_identity(), quantity=Quantity.S),
            Decimal(raw_value),
            evidence=EvidenceClass.COMPILATION_ASSESSED,
            admission=AdmissionStatus.PENDING,
            source_id="nist-janaf-4th",
        )
        observations.append(reference)
        origins[reference.observation_id] = "compilations-janaf/scale-check.yaml"
        add_residual(
            reference,
            rail=Rail.THERMOCHEMISTRY,
            status=ResidualStatus.NO_BAND,
            numeric=ResidualNumeric(
                MetricOperation.ABSOLUTE,
                "J_per_declared_mol_basis_per_K",
                Decimal(raw_value),
                None,
            ),
        )
    context = replace(_context(work, experiment, *observations), origins=origins)
    return context, engine, residuals, candidates


def test_streamed_scoring_is_byte_identical_to_legacy_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import simulator.battery.score as score_mod
    from simulator.battery.pins import _pin_failures_from_payloads

    context, engine, fixture_residuals, fixture_candidates = _streaming_score_fixture()
    monkeypatch.setattr(
        score_mod,
        "_compile_residual_with_lineage",
        lambda reference, engine, **_kwargs: (
            fixture_residuals[reference.observation_id],
            fixture_candidates.get(
                fixture_residuals[reference.observation_id].candidate or ""
            ),
        ),
    )
    engines = (engine,)
    legacy_residuals, candidates = score_mod.score_store(context, engines=engines)
    legacy_path = tmp_path / "legacy-residuals.jsonl"
    score_mod.write_residuals_jsonl(
        legacy_residuals,
        candidates,
        legacy_path,
        root=score_mod.REPO_ROOT,
    )
    streamed_path = tmp_path / "residuals.jsonl"
    written, metadata = score_mod._score_store_to_jsonl(
        context,
        streamed_path,
        root=score_mod.REPO_ROOT,
        engines=engines,
    )
    partial_path = tmp_path / "residuals.jsonl.partial"
    assert written == len(legacy_residuals)
    assert partial_path.read_bytes() == legacy_path.read_bytes()

    payloads = score_mod._ResidualJsonlRows(
        partial_path,
        metadata=metadata,
    )
    pin = PinBandRecord(
        key=next(r.key for r in legacy_residuals if r.reference == "fixture-measured-vapour"),
        expected_outcome=ResidualStatus.MATCH.value,
        evidence="fixture",
        centre=Decimal("0"),
        pin_band_value=Decimal("0.1"),
    )
    old_pin_failures = pin_failures(
        legacy_residuals, (pin,), observations=context.observations
    )
    assert old_pin_failures[0]["reason"] == "outside_pin_band"
    assert (
        _pin_failures_from_payloads(
            payloads, (pin,), observations=context.observations
        )
        == old_pin_failures
    )

    legacy_summary = tmp_path / "legacy-summary.json"
    streamed_summary = tmp_path / "streamed-summary.json"
    score_mod.write_headline_summary_json(
        legacy_residuals,
        legacy_summary,
        context=context,
        engines=engines,
        root=score_mod.REPO_ROOT,
    )
    stamp = score_mod.derive_store_stamp(score_mod.REPO_ROOT)
    assert metadata.aggregate is not None
    score_mod._write_headline_summary_from_accumulator_json(
        metadata.aggregate,
        streamed_summary,
        store_stamp=stamp,
    )
    assert streamed_summary.read_bytes() == legacy_summary.read_bytes()
    import json

    summary = json.loads(streamed_summary.read_text(encoding="utf-8"))
    compilation = next(
        row
        for row in summary["records"]
        if row["tier"] == "compilation"
        and row["rail"] == "thermochemistry"
        and row["engine"] == engine.value
    )
    assert compilation["band_width_dex"] is None
    scale_stratum = next(
        stratum
        for row in summary["records"]
        for stratum in row.get("decision_strata", [])
        if stratum["quantity"] == Quantity.S.value
    )
    # Internal Analytical does not emit S. Those two fixture rows used to
    # vanish. The empty route now reaches compile; this stub returns the
    # authored no-band rows.
    assert scale_stratum["n"] == 2
    assert scale_stratum["no_band_count"] == 2

    old_report = score_mod.render_score_report(
        legacy_residuals,
        context=context,
        engines=engines,
        pin_failures=old_pin_failures,
        root=score_mod.REPO_ROOT,
    )
    # Parity is the claim: the streamed render must equal the legacy render
    # byte for byte. The legacy render itself legitimately changes with every
    # store landing, so its absolute hash is not pinned here.
    streamed_report = score_mod._render_score_report_from_payloads_legacy(
        payloads,
        context=context,
        engines=engines,
        pin_failures=old_pin_failures,
        store_stamp=stamp,
        _aggregate=metadata.aggregate,
    )
    assert streamed_report.encode("utf-8") == old_report.encode("utf-8")
    assert "Fallback notices missing from/to" not in streamed_report
    assert "### Unrouted compilation engine pairs" in streamed_report

    rows = score_mod.load_residuals_jsonl(partial_path)
    assert any(
        row.get("rail") == Rail.VAPOUR.value
        and isinstance(row.get("numeric"), dict)
        and row["numeric"].get("decision_band")
        for row in rows
    )
    # Empty thermochemistry routes reach this stub. The authored printed
    # bands and no-band rows are in the ledger; they used to be dropped.
    printed = sorted(
        row["reference"]
        for row in rows
        if isinstance(row.get("numeric"), dict)
        and isinstance(row["numeric"].get("decision_band"), dict)
        and str(row["numeric"]["decision_band"].get("rule") or "").startswith(
            "printed_1sigma:"
        )
    )
    assert printed == [
        "fixture-non-dex-dimensionless-band",
        "fixture-printed",
    ]
    assert any(row.get("status") == ResidualStatus.NO_BAND.value for row in rows)
    assert any(row.get("status") == ResidualStatus.REFUSED.value for row in rows)


@pytest.mark.parametrize("workers", (1, 2))
def test_species_selection_count_printed_once_for_serial_and_worker_scoring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    workers: int,
) -> None:
    context, engine, fixture_residuals, fixture_candidates = _streaming_score_fixture()
    reference = context.observations["fixture-measured-vapour"]
    monkeypatch.setattr(
        score_mod,
        "comparison_candidates",
        lambda _context: (reference,),
    )
    monkeypatch.setattr(score_mod, "diagnostic_references", lambda _context: ())
    monkeypatch.setattr(
        score_mod, "_refusal_diagnostic_references", lambda _context: ()
    )
    monkeypatch.setattr(
        score_mod,
        "_compile_residual_with_lineage",
        lambda observation, _engine, **_kwargs: (
            fixture_residuals[observation.observation_id],
            fixture_candidates.get(
                fixture_residuals[observation.observation_id].candidate or ""
            ),
        ),
    )
    if workers > 1:
        from simulator.battery import score_run

        monkeypatch.setattr(score_run, "_SCORE_WORKER_SETUP", None)

        def run_inline(tasks, worker, *, initializer, initargs, **_kwargs):
            initializer(*initargs)
            return [worker(task) for task in tasks]

        monkeypatch.setattr(score_mod, "supervised_process_map", run_inline)

    score_mod._score_store_to_jsonl(
        context,
        tmp_path / f"species-count-{workers}.jsonl",
        root=score_mod.REPO_ROOT,
        engines=(engine,),
        species_formulas=("Na",),
        include_diagnostics=False,
        workers=workers,
    )

    line = "species references selected=1 formulas=Na"
    assert capsys.readouterr().out.splitlines().count(line) == 1


def test_compact_static_refusals_are_opt_in_and_preserve_numeric_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from simulator.battery.records import CandidateRequest, ResidualRefusal

    context, engine, fixture_residuals, fixture_candidates = _streaming_score_fixture()
    context = replace(
        context,
        observations={
            key: replace(
                observation,
                evidence=replace(
                    observation.evidence,
                    class_=State.of(EvidenceClass.MEASURED_DIRECT),
                ),
                admission=replace(
                    observation.admission,
                    status=AdmissionStatus.ADMITTED,
                ),
                source_id="fixture-score",
            )
            for key, observation in context.observations.items()
        },
        origins={},
    )
    static_id = "fixture-measured-refusal"
    static_row = fixture_residuals[static_id]
    fixture_residuals[static_id] = replace(
        static_row,
        notices=(Notice(
            kind=NoticeKind.FALLBACK,
            affected_quantities=(Quantity.P_SAT,),
            origin="fixture",
            reason="static refusal",
        ),),
        execution=Execution(state=ExecutionState.UNSUPPORTED),
        candidate_request=CandidateRequest(
            context.observations[static_id].experiment_id,
            Quantity.P_SAT,
            engine,
            engine.value,
        ),
        refusal=ResidualRefusal(
            RefusalReason.UNSUPPORTED,
            {"reason": "quantity_not_predicted", "quantity": Quantity.P_SAT.value},
        ),
    )
    phase_static_id = "fixture-derived-01"
    phase_static_row = fixture_residuals[phase_static_id]
    fixture_residuals[phase_static_id] = replace(
        phase_static_row,
        rail=Rail.MELT_ACTIVITY,
        status=ResidualStatus.REFUSED,
        numeric=None,
        execution=Execution(state=ExecutionState.UNSUPPORTED),
        candidate_request=CandidateRequest(
            context.observations[phase_static_id].experiment_id,
            Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
            engine,
            engine.value,
        ),
        refusal=ResidualRefusal(
            RefusalReason.ENGINE_DOES_NOT_REPORT_PHASE_COMPOSITION,
            {"reason": "engine_does_not_report_phase_composition"},
        ),
    )
    called_id = "fixture-derived-02"
    called_row = fixture_residuals[called_id]
    fixture_residuals[called_id] = replace(
        called_row,
        rail=Rail.MELT_ACTIVITY,
        status=ResidualStatus.REFUSED,
        numeric=None,
        execution=Execution(
            state=ExecutionState.PRODUCED,
            call_evidence="equilibrate_cell:fixture",
        ),
        candidate_request=CandidateRequest(
            context.observations[called_id].experiment_id,
            Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
            engine,
            engine.value,
        ),
        refusal=ResidualRefusal(
            RefusalReason.ENGINE_DOES_NOT_REPORT_PHASE_COMPOSITION,
            {"reason": "engine_does_not_report_phase_composition"},
        ),
    )
    dynamic_id = "fixture-derived-00"
    dynamic_row = fixture_residuals[dynamic_id]
    fixture_residuals[dynamic_id] = replace(
        dynamic_row,
        status=ResidualStatus.REFUSED,
        numeric=None,
        candidate_request=CandidateRequest(
            context.observations[dynamic_id].experiment_id,
            Quantity.DELTA_FG,
            engine,
            engine.value,
        ),
        refusal=ResidualRefusal(
            RefusalReason.METRIC_DOMAIN,
            {"reason": "input_missing"},
        ),
    )
    monkeypatch.setattr(
        score_mod,
        "_compile_residual_with_lineage",
        lambda reference, _engine, **_kwargs: (
            fixture_residuals[reference.observation_id],
            fixture_candidates.get(
                fixture_residuals[reference.observation_id].candidate or ""
            ),
        ),
    )

    default_path = tmp_path / "default.jsonl"
    default_written, _default_metadata = score_mod._score_store_to_jsonl(
        context, default_path, root=score_mod.REPO_ROOT, engines=(engine,)
    )
    default_partial = default_path.with_name(default_path.name + ".partial")
    default_rows = score_mod.load_residuals_jsonl(default_partial)
    assert default_written == len(fixture_residuals)
    assert score_mod.load_residuals_stamp(default_partial).get("static_refusals") is None
    assert any(row["reference"] == static_id for row in default_rows)

    compact_path = tmp_path / "compact.jsonl"
    compact_written, compact_metadata = score_mod._score_store_to_jsonl(
        context,
        compact_path,
        root=score_mod.REPO_ROOT,
        engines=(engine,),
        compact_static_refusals=True,
    )
    compact_partial = compact_path.with_name(compact_path.name + ".partial")
    compact_rows = score_mod.load_residuals_jsonl(compact_partial)
    expected_static = [
        {
            "engine": engine.value,
            "rail": Rail.MELT_ACTIVITY.value,
            "reason": "engine_does_not_report_phase_composition/engine_does_not_report_phase_composition",
            "count": 1,
        },
        {
            "engine": engine.value,
            "rail": Rail.VAPOUR.value,
            "reason": "unsupported/quantity_not_predicted",
            "count": 1,
        }
    ]
    assert compact_written == default_written - 2
    for metadata in (_default_metadata, compact_metadata):
        assert metadata.aggregate.incomplete_fallbacks["static refusal"] == 1
    assert compact_metadata.static_refusals == expected_static
    assert score_mod.load_residuals_stamp(compact_partial)["static_refusals"] == expected_static
    assert all(row["reference"] != static_id for row in compact_rows)
    assert all(row["reference"] != phase_static_id for row in compact_rows)
    assert any(row["reference"] == dynamic_id for row in compact_rows)
    assert any(row["reference"] == called_id for row in compact_rows)

    def numeric_lines(path: Path) -> list[bytes]:
        return [
            line
            for line in path.read_bytes().splitlines()
            if b'"numeric":{' in line
        ]

    assert numeric_lines(default_partial) == numeric_lines(compact_partial)
    summary = compact_metadata.aggregate.summary_payload(
        score_mod.load_residuals_stamp(compact_partial)
    )
    assert summary["schema_version"] == "v1.1"
    assert summary["static_refusals"] == expected_static


def test_static_thermo_refusal_matches_compile_on_all_score_engines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    experiment = F.tabulation_experiment()
    identity = replace(F.o2_identity(), quantity=Quantity.H_MINUS_H298)
    reference = F.observation(
        "fixture-static-thermo-refusal",
        experiment.experiment_id,
        identity,
        Decimal("1"),
        evidence=EvidenceClass.MODEL_DERIVED,
    )
    context = _context(F.work(), experiment, reference)
    monkeypatch.setattr(
        score_mod,
        "comparison_candidates",
        lambda _context: (reference,),
    )
    monkeypatch.setattr(score_mod, "diagnostic_references", lambda _context: ())
    monkeypatch.setattr(
        score_mod, "_refusal_diagnostic_references", lambda _context: ()
    )

    from simulator.battery.compilation_tier import _compilation_engines_for_pair

    routed_engines = _compilation_engines_for_pair(
        SCORE_ENGINE_SET, identity
    )
    compiled_rows = _assert_score_store_matches_compile_jsonl(
        context,
        reference,
        engines=routed_engines,
    )
    assert all(
        residual.status is ResidualStatus.REFUSED
        for residual, _candidate in compiled_rows.values()
    )


def test_streamed_unrailed_measured_tier_matches_legacy_zero_grid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import simulator.battery.score as score_mod

    context, engine, fixture_residuals, _fixture_candidates = _streaming_score_fixture()
    measured_ids = {"fixture-measured-vapour"}
    context = replace(
        context,
        observations={
            key: observation
            for key, observation in context.observations.items()
            if key not in measured_ids
        },
        origins={
            key: origin for key, origin in context.origins.items() if key not in measured_ids
        },
    )
    fixture_residuals = {
        key: residual
        for key, residual in fixture_residuals.items()
        if key not in measured_ids
    }
    fixture_residuals["fixture-measured-refusal"] = replace(
        fixture_residuals["fixture-measured-refusal"], rail=None
    )
    monkeypatch.setattr(
        score_mod,
        "_compile_residual_with_lineage",
        lambda reference, engine, **_kwargs: (
            fixture_residuals[reference.observation_id],
            None,
        ),
    )
    engines = (engine,)
    legacy_residuals, candidates = score_mod.score_store(context, engines=engines)
    path = tmp_path / "residuals.jsonl"
    _written, metadata = score_mod._score_store_to_jsonl(
        context,
        path,
        root=score_mod.REPO_ROOT,
        engines=engines,
    )
    stamp = score_mod.derive_store_stamp(score_mod.REPO_ROOT)
    legacy_report = score_mod.render_score_report(
        legacy_residuals,
        context=context,
        engines=engines,
        root=score_mod.REPO_ROOT,
    )
    assert metadata.aggregate is not None
    streamed_report = score_mod._render_score_report_from_payloads_legacy(
        score_mod._ResidualJsonlRows(path.with_name(path.name + ".partial"), metadata=metadata),
        context=context,
        engines=engines,
        store_stamp=stamp,
        _aggregate=metadata.aggregate,
    )
    assert streamed_report == legacy_report
    from simulator.battery.score import SCORE_ENGINE_SET

    measured_table = streamed_report.split("## Measured tier", 1)[1].split(
        "## Flagged strata", 1
    )[0]
    for rail in Rail:
        for report_engine in SCORE_ENGINE_SET:
            assert f"| {rail.value} | {report_engine.value} | — | 0 |" in measured_table


def test_streamed_measured_grid_omits_selected_engine_without_rail_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import simulator.battery.score as score_mod

    context, engine, fixture_residuals, fixture_candidates = _streaming_score_fixture()
    monkeypatch.setattr(
        score_mod,
        "_compile_residual_with_lineage",
        lambda reference, _engine, **_kwargs: (
            fixture_residuals[reference.observation_id],
            fixture_candidates.get(
                fixture_residuals[reference.observation_id].candidate or ""
            ),
        ),
    )
    engines = (engine, Engine.VAPOROCK)
    legacy_residuals, _candidates = score_mod.score_store(context, engines=(engine,))
    path = tmp_path / "residuals.jsonl"
    _written, metadata = score_mod._score_store_to_jsonl(
        context,
        path,
        root=score_mod.REPO_ROOT,
        engines=(engine,),
    )
    stamp = score_mod.derive_store_stamp(score_mod.REPO_ROOT)
    legacy_report = score_mod.render_score_report(
        legacy_residuals,
        context=context,
        engines=engines,
        root=score_mod.REPO_ROOT,
    )
    assert metadata.aggregate is not None
    streamed_report = score_mod._render_score_report_from_payloads_legacy(
        score_mod._ResidualJsonlRows(path.with_name(path.name + ".partial"), metadata=metadata),
        context=context,
        engines=engines,
        store_stamp=stamp,
        _aggregate=metadata.aggregate,
    )
    measured_table = streamed_report.split("## Measured tier", 1)[1].split(
        "## Flagged strata", 1
    )[0]
    assert f"| {Rail.VAPOUR.value} | {Engine.VAPOROCK.value} |" not in measured_table
    assert streamed_report == legacy_report


def test_streaming_interruption_preserves_previous_complete_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import simulator.battery.score as score_mod
    from simulator.battery.records import Residual

    work = F.work()
    experiment = F.tabulation_experiment(work_id=work.work_id)
    references = tuple(
        F.observation(
            f"fixture-partial-{index}",
            experiment.experiment_id,
            F.psat_identity("Na"),
            Decimal("1"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id=work.work_id,
        )
        for index in range(3)
    )
    context = _context(work, experiment, *references)
    emitted: list[str] = []
    calls = 0

    def interrupt_after_two(reference, engine, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise RuntimeError("injected scorer stop")
        residual = Residual(
            key=f"fixture::{reference.observation_id}::{engine.value}",
            reference=reference.observation_id,
            execution=Execution(state=ExecutionState.NOT_PROBED),
            rail=Rail.VAPOUR,
            status=ResidualStatus.NO_BAND,
            source_relation=SourceRelation.UNKNOWN,
            score_eligible=False,
            exclusions=(),
            notices=(),
        )
        emitted.append(residual.key)
        return residual, None

    monkeypatch.setattr(
        score_mod, "_compile_residual_with_lineage", interrupt_after_two
    )
    target = tmp_path / "residuals.jsonl"
    previous = b"previous complete result\n"
    target.write_bytes(previous)
    with pytest.raises(RuntimeError, match="injected scorer stop"):
        score_mod._score_store_to_jsonl(
            context,
            target,
            root=score_mod.REPO_ROOT,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            include_diagnostics=False,
        )
    partial = tmp_path / "residuals.jsonl.partial"
    assert partial.is_file()
    assert target.read_bytes() == previous
    rows = score_mod.load_residuals_jsonl(partial)
    assert [str(row["key"]) for row in rows] == emitted


@pytest.mark.parametrize("failure_stage", ("scoring", "summary", "report"))
def test_battery_failed_rerun_preserves_published_output_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
) -> None:
    import simulator.battery.score as score_mod
    from scripts import battery_score
    from simulator.battery.records import Residual

    work = F.work()
    experiment = F.tabulation_experiment(work_id=work.work_id)
    references = tuple(
        F.observation(
            f"fixture-preserved-{index}",
            experiment.experiment_id,
            F.psat_identity("Na"),
            Decimal("1"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id=work.work_id,
        )
        for index in range(3)
    )
    context = _context(work, experiment, *references)
    root = tmp_path / "rerun-root"
    battery_root = root / "data" / "battery"
    battery_root.mkdir(parents=True)
    (battery_root / "pins.yaml").touch()
    filters = battery_score._scoring_filter_record(
        engines=(Engine.INTERNAL_ANALYTICAL,),
        rail=None,
        work_id=None,
        limit=None,
        species_formulas=(),
    )
    battery = battery_score._scoring_output_directory(
        root, filters, subset=True
    )
    battery.mkdir(parents=True)
    paths = {
        "residuals": battery / "residuals.jsonl",
        "summary": battery / "score-summary.json",
        "report": battery / "score-report.md",
    }
    previous = {
        "residuals": b"previous residuals\n",
        "summary": b"previous summary\n",
        "report": b"previous report\n",
    }
    for name, path in paths.items():
        path.write_bytes(previous[name])

    stamp = score_mod.derive_store_stamp(score_mod.REPO_ROOT)
    monkeypatch.setattr(score_mod, "derive_store_stamp", lambda _root: stamp)
    monkeypatch.setattr(battery_score, "derive_store_stamp", lambda _root: stamp)
    monkeypatch.setattr(battery_score, "load_score_context", lambda _root: context)
    monkeypatch.setattr(battery_score, "emit_store_stamp_mismatch_warning", lambda *_: None)
    monkeypatch.setattr(battery_score, "load_legacy_score_rows", lambda _root: [])
    monkeypatch.setattr(
        battery_score,
        "load_pins",
        lambda _path: {"key_map": {}, "pin_band_records": []},
    )
    calls = 0

    def compile_stub(reference, engine, **_kwargs):
        nonlocal calls
        calls += 1
        if failure_stage == "scoring" and calls == 3:
            raise RuntimeError("injected scorer stop")
        return (
            Residual(
                key=f"fixture::{reference.observation_id}::{engine.value}",
                reference=reference.observation_id,
                execution=Execution(state=ExecutionState.NOT_PROBED),
                rail=Rail.VAPOUR,
                status=ResidualStatus.NO_BAND,
                source_relation=SourceRelation.UNKNOWN,
                score_eligible=False,
                exclusions=(),
                notices=(),
            ),
            None,
        )

    monkeypatch.setattr(score_mod, "_compile_residual_with_lineage", compile_stub)
    if failure_stage == "summary":
        original_write_summary = battery_score._write_headline_summary_from_accumulator_json

        def write_then_fail(aggregate, path, *, store_stamp, **summary_options):
            original_write_summary(
                aggregate,
                path,
                store_stamp=store_stamp,
                **summary_options,
            )
            raise RuntimeError("injected summary stop")

        monkeypatch.setattr(
            battery_score,
            "_write_headline_summary_from_accumulator_json",
            write_then_fail,
        )
    elif failure_stage == "report":
        original_write_text = Path.write_text

        def write_report_then_fail(path, data, *args, **kwargs):
            written = original_write_text(path, data, *args, **kwargs)
            if path.name.startswith("score-report.md"):
                raise RuntimeError("injected report stop")
            return written

        monkeypatch.setattr(Path, "write_text", write_report_then_fail)

    message = {
        "scoring": "injected scorer stop",
        "summary": "injected summary stop",
        "report": "injected report stop",
    }[failure_stage]
    with pytest.raises(RuntimeError, match=message):
        battery_score.main(
            ["--root", str(root), "--engines", Engine.INTERNAL_ANALYTICAL.value]
        )
    assert {name: path.read_bytes() for name, path in paths.items()} == previous


def test_battery_report_only_streams_residual_jsonl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import simulator.battery.score as score_mod
    from scripts import battery_score
    from simulator.battery.records import Residual, ResidualNumeric
    from simulator.battery.score import MetricOperation

    work = F.work()
    experiment = F.tabulation_experiment(work_id=work.work_id)
    reference = F.observation(
        "report-only-stream-row",
        experiment.experiment_id,
        F.psat_identity("Na"),
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=work.work_id,
    )
    fit_references = tuple(
        F.observation(
            f"nasa9-fit::record::cp::T={temperature}",
            experiment.experiment_id,
            reference.identity,
            Decimal("1"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id=work.work_id,
        )
        for temperature in (1200, 1300)
    )
    context = _context(work, experiment, reference, *fit_references)
    residual = Residual(
        key=f"fixture::{reference.observation_id}::{Engine.INTERNAL_ANALYTICAL.value}",
        reference=reference.observation_id,
        execution=Execution(state=ExecutionState.NOT_PROBED),
        rail=Rail.VAPOUR,
        status=ResidualStatus.MATCH,
        source_relation=SourceRelation.UNKNOWN,
        score_eligible=False,
        exclusions=(),
        notices=(),
        numeric=ResidualNumeric(
            MetricOperation.ABSOLUTE,
            "dimensionless",
            Decimal("1"),
            DecisionBand(Decimal("0.231"), "dimensionless", "fixture non-DEX band"),
        ),
    )
    root = tmp_path / "report-root"
    battery = root / "data" / "battery"
    battery.mkdir(parents=True)
    (battery / "pins.yaml").touch()
    residual_path = battery / "residuals.jsonl"
    score_mod.write_residuals_jsonl(
        (residual,),
        {},
        residual_path,
        root=score_mod.REPO_ROOT,
    )
    import json

    fit_comparison_path = battery / "compilation-comparisons.jsonl"
    fit_comparison_path.write_text(
        "\n".join(
            json.dumps(row)
            for row in (
                {
                    "reference_id": "nasa9-fit::record::cp::T=1200",
                    "quantity": "cp",
                    "comparison_channel": f"nasa9_fit:{Engine.INTERNAL_ANALYTICAL.value}",
                    "comparison_key": "nasa9-fit::record::cp::T=1200::internal-analytical",
                    "comparison_quantity": "cp",
                    "status": "match",
                    "value": "0.12",
                    "band": "0.5",
                    "refusal_reason": None,
                    "refusal_detail": {},
                },
                {
                    "reference_id": "nasa9-fit::record::cp::T=1300",
                    "quantity": "cp",
                    "comparison_channel": f"nasa9_fit:{Engine.INTERNAL_ANALYTICAL.value}",
                    "comparison_key": "nasa9-fit::record::cp::T=1300::internal-analytical",
                    "comparison_quantity": "cp",
                    "status": ResidualStatus.REFUSED.value,
                    "value": None,
                    "band": None,
                    "refusal_reason": RefusalReason.UNSUPPORTED.value,
                    "refusal_detail": {"reason": "fit-unavailable"},
                },
            )
        )
        + "\n",
        encoding="utf-8",
    )
    stamp = score_mod.derive_store_stamp(score_mod.REPO_ROOT)
    monkeypatch.setattr(battery_score, "load_score_context", lambda _root: context)
    monkeypatch.setattr(battery_score, "derive_store_stamp", lambda _root: stamp)
    monkeypatch.setattr(
        battery_score,
        "emit_store_stamp_mismatch_warning",
        lambda _recorded, _live: None,
    )
    monkeypatch.setattr(battery_score, "load_legacy_score_rows", lambda _root: [])
    monkeypatch.setattr(
        battery_score,
        "load_pins",
        lambda _path: {"key_map": {}, "pin_band_records": []},
    )

    def reject_full_load(_path):
        pytest.fail("report-only loaded the complete residual file")

    monkeypatch.setattr(score_mod, "load_residuals_jsonl", reject_full_load)
    assert (
        battery_score.main(
            [
                "--report-only",
                "--root",
                str(root),
                "--engines",
                Engine.INTERNAL_ANALYTICAL.value,
            ]
        )
        == 0
    )
    printed = capsys.readouterr().out
    assert "report-only residuals=1" in printed
    assert (battery / "score-report.md").is_file()
    assert (battery / "score-summary.json").is_file()
    report = (battery / "score-report.md").read_text(encoding="utf-8")
    assert "## NASA-9 fit comparison stratum" in report
    assert "| internal-analytical | cp | 2 | 1 | 0 | 1 |" in report
    assert "`unsupported`" in report and '"reason":"fit-unavailable"' in report
    summary = json.loads((battery / "score-summary.json").read_text(encoding="utf-8"))
    assert all("n_eligible_references" not in row for row in summary["records"])
    assert all(row["tier"] != "nasa9_fit" for row in summary["records"])
    measured_vapour = next(
        row
        for row in summary["records"]
        if row["tier"] == "measured" and row["rail"] == Rail.VAPOUR.value
    )
    assert measured_vapour["n"] == 1
    assert measured_vapour["band_width_dex"] is None


def test_battery_normal_report_includes_fit_comparison_stratum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    import simulator.battery.score as score_mod
    from scripts import battery_score

    work = F.work()
    experiment = F.tabulation_experiment(work_id=work.work_id)
    reference = F.observation(
        "normal-report-row",
        experiment.experiment_id,
        F.psat_identity("Na"),
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=work.work_id,
    )
    context = _context(work, experiment, reference)
    root = tmp_path / "normal-report-root"
    (root / "data" / "battery").mkdir(parents=True)
    filters = battery_score._scoring_filter_record(
        engines=(Engine.INTERNAL_ANALYTICAL,),
        rail=None,
        work_id=None,
        limit=1,
        species_formulas=(),
    )
    output_directory = battery_score._scoring_output_directory(
        root, filters, subset=True
    )
    stamp = score_mod.derive_store_stamp(score_mod.REPO_ROOT)
    monkeypatch.setattr(score_mod, "derive_store_stamp", lambda _root: stamp)
    monkeypatch.setattr(battery_score, "derive_store_stamp", lambda _root: stamp)
    monkeypatch.setattr(battery_score, "load_score_context", lambda _root: context)
    monkeypatch.setattr(battery_score, "emit_store_stamp_mismatch_warning", lambda *_: None)
    monkeypatch.setattr(battery_score, "load_legacy_score_rows", lambda _root: [])

    def write_fit_rows(
        _context,
        path,
        *,
        engines,
        invoke_pure_phase,
        work_id=None,
        rail=None,
        observation_filter=None,
    ):
        assert engines == (Engine.INTERNAL_ANALYTICAL,)
        assert invoke_pure_phase is True
        assert work_id is None
        assert rail is None
        assert observation_filter is None
        path.write_text(
            json.dumps(
                {
                    "reference_id": "nasa9-fit::record::cp::T=1200",
                    "quantity": "cp",
                    "comparison_channel": f"nasa9_fit:{Engine.INTERNAL_ANALYTICAL.value}",
                    "comparison_key": "nasa9-fit::record::cp::T=1200::internal-analytical",
                    "comparison_quantity": "cp",
                    "status": "match",
                    "value": "0.12",
                    "band": "0.5",
                    "refusal_reason": None,
                    "refusal_detail": {},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        return 1

    monkeypatch.setattr(
        battery_score, "_write_compilation_comparisons_jsonl", write_fit_rows
    )
    assert (
        battery_score.main(
            [
                "--root",
                str(root),
                "--engines",
                Engine.INTERNAL_ANALYTICAL.value,
                "--limit",
                "1",
            ]
        )
        == 0
    )
    report = (output_directory / "score-report.md").read_text(
        encoding="utf-8"
    )
    assert "## NASA-9 fit comparison stratum" in report
    assert "| internal-analytical | cp | 1 | 1 | 0 | 0 |" in report
    residual_rows = score_mod.load_residuals_jsonl(
        output_directory / "residuals.jsonl"
    )
    assert not any(
        "nasa9_fit" in str(row.get("source_relation")) for row in residual_rows
    )


def test_write_headline_summary_has_tier_and_null_data_scatter_slot(tmp_path: Path) -> None:
    import json

    from simulator.battery.score import write_headline_summary_json

    exp = F.tabulation_experiment()
    ident = F.psat_identity("Na")
    reference = F.observation(
        "summary-no-band",
        exp.experiment_id,
        ident,
        Decimal("0.1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    residual, _ = _compile(reference, exp, _predict(Decimal("0.2"), ident))
    ctx = _context(F.work(), exp, reference)
    path = tmp_path / "score-summary.json"
    write_headline_summary_json(
        (residual,),
        path,
        context=ctx,
        engines=(Engine.INTERNAL_ANALYTICAL,),
    )
    payload = json.loads(path.read_text(encoding="utf-8"))
    row = next(
        row
        for row in payload["records"]
        if row["tier"] == "measured" and row["rail"] == Rail.VAPOUR.value
    )
    assert row["n"] == 1
    assert row["n_no_band"] == 1
    assert row["rms_dex"] is not None
    assert row["data_scatter_ratio"] is None


def test_score_report_names_the_measured_store() -> None:
    from simulator.battery.score import derive_store_stamp, render_score_report

    exp = F.tabulation_experiment()
    ident = F.o2_identity()
    residual, _ = _compile(
        F.observation(
            "o2-ref",
            exp.experiment_id,
            ident,
            Decimal("0"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="work-1",
        ),
        exp,
        _predict(Decimal("0"), ident),
    )
    ctx = _context(F.work(), exp)
    report = render_score_report((residual,), context=ctx, engines=(Engine.INTERNAL_ANALYTICAL,))
    stamp = derive_store_stamp()
    assert f"This report measured store `{stamp['revision']}`" in report
    assert f"{stamp['rows_in']} rows in" in report
    assert f"{stamp['observations']} observations" in report
    assert f"{stamp['works']} works" in report
    assert f"{stamp['experiments']} experiments" in report
    assert f"queue {stamp['queue']}" in report
    assert f"{stamp['hard_issues']} hard issues" in report
    assert "RMS dex" in report
    assert "median abs dex" in report
    assert "n score eligible" in report
    assert "n inside band" in report
    assert "n no band" in report
    assert "Warning:" not in report


def test_score_report_from_payloads_surfaces_mismatch_warning() -> None:
    from simulator.battery.score import render_score_report_from_payloads

    live = _stamp()
    recorded = _stamp(revision="bbb222ddd")
    from simulator.battery.score import store_stamp_mismatch_warning

    warning = store_stamp_mismatch_warning(recorded, live)
    report = render_score_report_from_payloads(
        [],
        engines=(Engine.INTERNAL_ANALYTICAL,),
        hostname="test",
        store_stamp=recorded,
        mismatch_warning=warning,
        observations={},
    )
    assert "This report measured store `bbb222ddd`" in report
    assert "Warning:" in report
    assert "bbb222ddd" in report
    assert "aaa111ccc" in report
    silent = render_score_report_from_payloads(
        [],
        engines=(Engine.INTERNAL_ANALYTICAL,),
        hostname="test",
        store_stamp=live,
        mismatch_warning=None,
        observations={},
    )
    assert "This report measured store `aaa111ccc`" in silent
    assert "Warning:" not in silent


def test_payload_headline_skips_missing_rail() -> None:
    from simulator.battery.score import headline_payloads

    rows = headline_payloads(
        [{"key": "off-rail::none::internal-analytical", "status": "refused"}],
        (Engine.INTERNAL_ANALYTICAL,),
    )

    assert all(row["n_candidates"] == 0 for row in rows)


def test_unstamped_ledger_report_is_unknown_provenance() -> None:
    from simulator.battery.score import (
        render_score_report_from_payloads,
        store_stamp_mismatch_warning,
    )

    live = _stamp()
    warning = store_stamp_mismatch_warning(None, live)
    report = render_score_report_from_payloads(
        [],
        engines=(Engine.INTERNAL_ANALYTICAL,),
        hostname="test",
        store_stamp=None,
        mismatch_warning=warning,
        observations={},
    )
    assert "The measuring store for this ledger is unknown" in report
    assert "This report measured store" not in report
    assert "Warning:" in report
    assert "no store revision" in report
    assert "aaa111ccc" in report
    quiet = render_score_report_from_payloads(
        [],
        engines=(Engine.INTERNAL_ANALYTICAL,),
        hostname="test",
        store_stamp=None,
        mismatch_warning=None,
        observations={},
    )
    assert "The measuring store for this ledger is unknown" in quiet
    assert "This report measured store" not in quiet


def test_unknown_provenance_mismatch_is_as_loud_as_disagreement() -> None:
    from simulator.battery.score import (
        emit_store_stamp_mismatch_warning,
        store_stamp_mismatch_warning,
    )

    live = _stamp()
    unknown = store_stamp_mismatch_warning(None, live)
    disagreed = store_stamp_mismatch_warning(_stamp(revision="bbb222ddd"), live)
    assert unknown is not None
    assert disagreed is not None
    assert "no store revision" in unknown
    assert "aaa111ccc" in unknown
    assert "bbb222ddd" in disagreed
    assert store_stamp_mismatch_warning(live, live) is None
    with pytest.warns(UserWarning, match="no store revision"):
        emitted = emit_store_stamp_mismatch_warning(None, live)
    assert emitted == unknown
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert emit_store_stamp_mismatch_warning(live, live) is None
        assert caught == []


def test_stamp_existing_residuals_refuses_unregenerated_body(tmp_path: Path) -> None:
    from simulator.battery.score import (
        UnregeneratedLedgerStampError,
        stamp_existing_residuals_jsonl,
    )

    path = tmp_path / "residuals.jsonl"
    body = '{"key":"existing-row"}\n'
    path.write_text(body, encoding="utf-8")
    with pytest.raises(UnregeneratedLedgerStampError, match="not regenerated"):
        stamp_existing_residuals_jsonl(path, _stamp())
    assert path.read_text(encoding="utf-8") == body


def test_battery_score_script_does_not_take_a_hand_stamp() -> None:
    src = Path("scripts/battery_score.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    flags = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "add_argument":
            continue
        for arg in node.args:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                flags.append(arg.value)
    assert "--revision" not in flags
    assert "--store-revision" not in flags
    assert "--stamp" not in flags
    assert "recorded if recorded is not None else live" not in src
    assert "derive_store_stamp" in src
    from simulator.battery import score as score_mod

    tree = ast.parse(inspect.getsource(score_mod.write_residuals_jsonl))
    called = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "derive_store_stamp" in called


def test_imcc_complex_saturation_routes_only_own_prediction() -> None:
    from types import SimpleNamespace

    from simulator.battery.score import (
        cell_notices,
        flagged_stratum_rows,
        headline_rows,
    )

    experiment = F.kems_experiment()
    identity = F.activity_identity()
    reference = F.observation(
        "ts1985-complex-saturation",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    notice = cell_notices(
        Quantity.ACTIVITY,
        Engine.OPENIMCC,
        SimpleNamespace(
            notices=(
                {
                    "kind": "imcc_complex_saturation",
                    "flag": "species-coverage-edge:Na2O",
                    "reason": "species-coverage-edge:Na2O",
                    "acid_sink_ratio": 0.0,
                },
            )
        ),
    )
    context = _context(F.work(), experiment, reference, review="reviewed")
    saturated_prediction = replace(
        _predict(Decimal("0.3"), identity),
        engine=Engine.OPENIMCC,
        channel=Engine.OPENIMCC.value,
        unit="dimensionless",
        coefficient_sources=_openimcc_activity_sources(),
        notices=notice,
    )
    unaffected_prediction = replace(
        _predict(Decimal("0.3"), identity),
        engine=Engine.ALPHAMELTS,
        channel=Engine.ALPHAMELTS.value,
        unit="dimensionless",
    )
    saturated, _ = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=context,
        prediction=saturated_prediction,
    )
    unaffected, _ = compile_residual(
        reference,
        Engine.ALPHAMELTS,
        context=context,
        prediction=unaffected_prediction,
    )

    assert saturated.numeric is not None
    assert saturated.score_eligible is False
    assert "not_flagged_stratum" in saturated.exclusions
    assert any(
        item.kind is NoticeKind.IMCC_COMPLEX_SATURATION
        and item.reason == "species-coverage-edge:Na2O"
        for item in saturated.notices
    )
    assert unaffected.numeric is not None
    assert unaffected.score_eligible is True

    headline = headline_rows(
        (saturated, unaffected),
        context=context,
        engines=(Engine.OPENIMCC, Engine.ALPHAMELTS),
    )
    by_engine = {
        row["engine"]: row for row in headline if row["rail"] == saturated.rail.value
    }
    assert by_engine[Engine.OPENIMCC.value]["n"] == 0
    assert by_engine[Engine.ALPHAMELTS.value]["n"] == 1
    assert by_engine[Engine.ALPHAMELTS.value]["n_score_eligible"] == 1

    flagged = flagged_stratum_rows((saturated,), engines=(Engine.OPENIMCC,))
    assert [(row["stratum"], row["n"]) for row in flagged] == [
        ("imcc_complex_saturation", 1)
    ]
    payload = residual_to_plain(saturated)
    assert any(
        row["kind"] == "imcc_complex_saturation" for row in payload["notices"]
    )
    assert [(row["stratum"], row["n"]) for row in flagged_stratum_payloads(
        (payload,), (Engine.OPENIMCC,)
    )] == [("imcc_complex_saturation", 1)]


def test_non_allibert_typed_solid_activity_uses_fusion_conversion() -> None:
    from simulator.battery.score import fusion_comparison_reference

    temperature = Decimal("2000")
    composition = Composition(
        basis="printed_mole_fraction",
        components=(("CaO", Decimal("0.8")), ("Al2O3", Decimal("0.2"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="CaO",
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis="CaO",
            composition=composition,
        ),
        "lime",
    )
    reference = F.observation(
        "other-source-cao-solid-activity",
        experiment.experiment_id,
        identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="another-source",
    )

    converted = fusion_comparison_reference(reference)
    # Premise: JANAF electronic records Ca-027 (CaO(cr)) and Ca-028 (CaO(l)),
    # 2000 K formation-Gibbs rows, give -401.713 and -372.176 kJ/mol; neither
    # record has a printed page number. Algebra: ΔG_fus=G_l°-G_s°=+29.537
    # kJ/mol, so Δlog10(a)=-29.537*1000 J/kJ / (8.31441 J/(mol K)*2000 K*ln10)
    # = -0.7714171006707842 dex. Units cancel to a dimensionless shift; hence
    # a_l/a_s=10**shift=0.1692711323009035502632434871 (float.hex:
    # 0x1.5aaad2cb1d399p-3), below one because G_l°>G_s°.
    expected = Decimal("0.1692711323009035502632434871")
    assert float(converted.value.point).hex() == "0x1.5aaad2cb1d399p-3"
    assert abs(converted.value.point - expected) < Decimal("1e-27")
    assert converted.identity.reference_state.value.endmember.phase.value is Phase.L
    assert converted.source_id == "another-source"


def test_fusion_conversion_combines_printed_uncertainty_and_keeps_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery import score as score_module
    import simulator.reference_data.janaf as janaf_owner

    original_combine = getattr(
        score_module, "_combine_independent_standard_uncertainties", None
    )
    combine_calls = []
    combined_by_measurement = {}

    def capture_combine(measurement_sigma, conversion_sigma):
        combine_calls.append((measurement_sigma, conversion_sigma))
        if original_combine is None:
            return Decimal(0)
        combined = original_combine(measurement_sigma, conversion_sigma)
        combined_by_measurement[measurement_sigma] = combined
        return combined

    monkeypatch.setattr(
        score_module,
        "_combine_independent_standard_uncertainties",
        capture_combine,
        raising=False,
    )
    temperature = Decimal("2000")
    composition = Composition(
        basis="printed_mole_fraction",
        components=(("CaO", Decimal("0.8")), ("Al2O3", Decimal("0.2"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="CaO",
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis="CaO",
            composition=composition,
        ),
        "lime",
    )
    reference = replace(
        F.observation(
            "fusion-reference-with-printed-band",
            experiment.experiment_id,
            identity,
            Decimal("0.3"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="fusion-band-fixture",
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="±0.10 dex",
            locator=F.loc(page=4, table="2"),
        ),
    )
    resolve_energy = janaf_owner._janaf_fusion_energy_for_pair

    def resolve_with_printed_sigma(oxide, solid_table, liquid_table, temperature_K):
        energy = resolve_energy(
            oxide, solid_table, liquid_table, temperature_K
        )
        return replace(
            energy,
            sigma_delta_g_fus_kJ_per_mol=Decimal("1"),
            uncertainty_locator=(
                4,
                None,
                "10",
                "Printed fusion uncertainty fixture, JANAF Ca-027/Ca-028.",
            ),
        )

    monkeypatch.setattr(
        janaf_owner, "_janaf_fusion_energy_for_pair", resolve_with_printed_sigma
    )
    converted = score_module.fusion_comparison_reference(
        reference, engine=Engine.INTERNAL_ANALYTICAL
    )
    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        prediction=_predict(
            converted.value.point * Decimal("1.4125375446227544"),
            converted.identity,
        ),
    )

    assert residual.numeric is not None
    assert residual.numeric.decision_band is not None
    assert residual.status is ResidualStatus.MATCH
    band = residual.numeric.decision_band
    assert band.band_basis == "fusion_combined_row_printed"
    assert band.value > Decimal("0.10") * score_module.NORMAL_95_TICKET_MULTIPLIER
    # sigma_conv = 1 kJ/mol * 1000 J/kJ / (8.31441 J/(mol K) * 2000 K * ln(10));
    # sigma_total = sqrt(0.10^2 + sigma_conv^2) dex; ticket = 1.959963984540054 * sigma_total.
    assert band.value.quantize(Decimal("0.00001")) == Decimal("0.20257")
    # The two-sigma reading treats the same printed width as 0.05 dex.
    # With the same JANAF conversion sigma its ticket is 0.11056 dex.
    assert [measurement for measurement, _conversion in combine_calls] == [
        Decimal("0.10"),
        Decimal("0.05"),
    ]
    assert combine_calls[0][1] == combine_calls[1][1]
    assert (
        score_module.NORMAL_95_TICKET_MULTIPLIER
        * combined_by_measurement[Decimal("0.05")]
    ).quantize(Decimal("0.00001")) == Decimal("0.11056")
    assert any(
        notice.reason == "uncertainty_confidence_level_assumed_1sigma"
        and "two_sigma_reading_verdict=mismatch" in (notice.band or "")
        for notice in residual.notices
    )
    assert any(
        item.reason.startswith("reference_converted_via_fusion;")
        for item in residual.notices
    )


@pytest.mark.parametrize(
    (
        "formula",
        "temperature",
        "phase",
        "polymorph",
        "engine",
        "notice_prefix",
        "source_table",
        "printed",
        "expected_half_band",
        "offset_kind",
        "stable",
    ),
    (
        (
            "SiO2", "1500", Phase.CR, "quartz", Engine.INTERNAL_ANALYTICAL,
            "reference_converted_via_fusion;", "O-037", "0.8",
            "0.1960217902619813957286634318", "inside", True,
        ),
        (
            "MgO", "1873", Phase.CR, "periclase", Engine.INTERNAL_ANALYTICAL,
            "reference_converted_via_fusion;", "Mg-009", "16.7",
            "0.2668498181700078277814565555", "between", False,
        ),
        (
            "MgO", "1873", Phase.L, None, Engine.MAGEMIN,
            "MAGEMin native solid-reference conversion;", "Mg-009", "16.7",
            "0.2668498181700078277814565555", "inside", True,
        ),
    ),
)
def test_janaf_conversion_sigma_confidence_flag_reaches_scored_rows(
    formula: str,
    temperature: str,
    phase: Phase,
    polymorph: str | None,
    engine: Engine,
    notice_prefix: str,
    source_table: str,
    printed: str,
    expected_half_band: str,
    offset_kind: str,
    stable: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery import score as score_module

    temperature_K = Decimal(temperature)
    experiment = F.kems_experiment()
    identity = F.activity_identity(
        formula=formula,
        T_K=temperature_K,
        endmember_phase=phase,
        component_basis=formula,
    )
    if phase is Phase.CR:
        assert polymorph is not None
        identity = _with_activity_reference_polymorph(identity, polymorph)
    reference = replace(
        F.observation(
            f"{formula}-conversion-sigma-confidence-{temperature}-K",
            experiment.experiment_id,
            identity,
            Decimal("0.3"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="synthetic-conversion-sigma-confidence",
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim={
                "value": "0.10",
                "unit": "dex",
                "confidence_level": "one_sigma",
            },
            locator=F.loc(page=4, table="2"),
            value=Decimal("0.10"),
            basis="dex",
        ),
    )
    converted, conversion_uncertainty = (
        score_module._fusion_comparison_reference_with_verdict(
            reference, engine=engine
        )
    )
    assert conversion_uncertainty is not None
    assert len(conversion_uncertainty.confidence_flags) == 1
    owner_flag = conversion_uncertainty.confidence_flags[0]
    assert owner_flag.reason == "conversion_sigma_confidence_unstated"
    assert owner_flag.janaf_table_id == source_table
    assert owner_flag.printed_uncertainty_kJ_per_mol == Decimal(printed)
    assert owner_flag.reading == "1sigma_default"
    _rename_janaf_confidence_diagnostic(monkeypatch, owner_flag)

    measurement_sigma = Decimal("0.10")
    conversion_sigma = conversion_uncertainty.standard_uncertainty_dex
    assert conversion_sigma is not None
    combined_band_basis = "fusion_combined_row_printed"
    _, nominal_band = score_module._fusion_combined_activity_band(
        measurement_sigma,
        conversion_sigma,
        band_basis=combined_band_basis,
        rule="test nominal fusion band",
    )
    full_band = nominal_band.value
    half_band = Decimal(expected_half_band)
    # Captured from the pre-refactor owner output; this pin must survive the
    # shared nominal-band builder, and the scorer's sensitivity branch must
    # produce this same width.
    sensitivity_bands = []
    build_fusion_band = score_module._fusion_combined_activity_band

    def capture_sensitivity_band(
        measurement_sigma_dex: Decimal,
        conversion_sigma_dex: Decimal,
        *,
        band_basis: str,
        rule: str,
    ):
        result = build_fusion_band(
            measurement_sigma_dex,
            conversion_sigma_dex,
            band_basis=band_basis,
            rule=rule,
        )
        if "half_conversion_sigma_sensitivity" in rule:
            sensitivity_bands.append(result[1])
        return result

    monkeypatch.setattr(
        score_module, "_fusion_combined_activity_band", capture_sensitivity_band
    )
    if offset_kind == "between":
        assert half_band < full_band
        offset_dex = (full_band + half_band) / Decimal(2)
    else:
        offset_dex = Decimal(0)
    candidate_activity = converted.value.point * (Decimal(10) ** offset_dex)
    prediction = _predict(candidate_activity, converted.identity)
    if engine is Engine.MAGEMIN:
        prediction = replace(prediction, engine=engine, channel=engine.value)
    context = _context(F.work(), experiment, reference, review="reviewed")
    residual, _candidate = compile_residual(
        reference,
        engine,
        context=context,
        prediction=prediction,
    )
    assert len(sensitivity_bands) == 1
    half_sigma_band = sensitivity_bands[0]
    assert half_sigma_band.value == half_band

    assert residual.numeric is not None
    assert residual.numeric.decision_band is not None
    assert residual.status is ResidualStatus.MATCH
    assert residual.conversion_sigma_confidence_unstated is True
    assert residual.numeric.decision_band.value == full_band
    assert residual.numeric.decision_band.band_basis == combined_band_basis
    assert score_module.FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION in (
        score_module._residual_flagged_strata(residual)
    )
    assert score_module._measured_residuals([residual], context) == []
    payload = score_module.residual_to_plain(residual)
    assert score_module.FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION in (
        score_module._flagged_payload_strata(payload)
    )
    assert payload["conversion_sigma_confidence_unstated"] is True
    assert score_module._headline_payload_admits(payload, tier="measured") is False
    half_sigma_verdict = score_module.match_status(
        replace(residual.numeric, decision_band=half_sigma_band)
    )
    assert (half_sigma_verdict is residual.status) is stable
    conversion_notice = next(
        notice
        for notice in residual.notices
        if notice.reason.startswith(notice_prefix)
    )
    assert "interpretation=1sigma_default" in (conversion_notice.band or "")
    assert "reading=1sigma_default" not in (conversion_notice.band or "")
    expected_stability = str(stable)
    assert (
        f"conversion_sigma_confidence_unstated(table={source_table}; "
        f"printed=±{printed} kJ/mol; interpretation=1sigma_default; "
        f"verdict_stable_if_half_sigma={expected_stability})"
    ) in conversion_notice.band

    if engine is Engine.MAGEMIN:
        legacy_payload = dict(payload)
        legacy_payload.pop("conversion_sigma_confidence_unstated")
        assert (
            score_module.FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION
            not in score_module._flagged_payload_strata(legacy_payload)
        )


@pytest.mark.parametrize(
    ("formula", "temperature", "source_table"),
    (("MgO", "1873", "Mg-009"), ("SiO2", "1700", "O-037")),
)
def test_magemin_liquid_reference_conversion_sigma_stays_out_of_measured_tier(
    formula: str,
    temperature: str,
    source_table: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery import score as score_module

    temperature_K = Decimal(temperature)
    experiment = F.kems_experiment()
    identity = F.activity_identity(
        formula=formula,
        T_K=temperature_K,
        endmember_phase=Phase.L,
        component_basis=formula,
    )
    reference = replace(
        F.observation(
            f"{formula}-magemin-liquid-reference-sigma-{temperature}-K",
            experiment.experiment_id,
            identity,
            Decimal("0.3"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="synthetic-magemin-liquid-reference-sigma",
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim={
                "value": "0.10",
                "unit": "dex",
                "confidence_level": "one_sigma",
            },
            locator=F.loc(page=4, table="2"),
            value=Decimal("0.10"),
            basis="dex",
        ),
    )
    converted, conversion_uncertainty = (
        score_module._fusion_comparison_reference_with_verdict(
            reference, engine=Engine.MAGEMIN
        )
    )
    assert conversion_uncertainty is not None
    assert len(conversion_uncertainty.confidence_flags) == 1
    assert conversion_uncertainty.confidence_flags[0].janaf_table_id == source_table
    _rename_janaf_confidence_diagnostic(
        monkeypatch, conversion_uncertainty.confidence_flags[0]
    )

    prediction = replace(
        _predict(converted.value.point, converted.identity),
        engine=Engine.MAGEMIN,
        channel=Engine.MAGEMIN.value,
    )
    context = _context(F.work(), experiment, reference, review="reviewed")
    residual, _candidate = compile_residual(
        reference,
        Engine.MAGEMIN,
        context=context,
        prediction=prediction,
    )

    assert residual.numeric is not None
    assert residual.numeric.decision_band is not None
    assert residual.conversion_sigma_confidence_unstated is True
    assert score_module.FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION in (
        score_module._residual_flagged_strata(residual)
    )
    assert score_module._measured_residuals([residual], context) == []
    payload = score_module.residual_to_plain(residual)
    assert score_module.FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION in (
        score_module._flagged_payload_strata(payload)
    )
    assert payload["conversion_sigma_confidence_unstated"] is True
    assert score_module._headline_payload_admits(payload, tier="measured") is False
    assert any(
        "interpretation=1sigma_default" in (notice.band or "")
        for notice in residual.notices
    )


def test_defaulted_janaf_marker_is_shared_by_every_row_consumer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery import compilation_tier as compilation_tier_module
    from simulator.battery import score as score_module
    from simulator.battery.validity import GateOutcome
    import scripts.battery_hero_plot as hero_plot

    experiment = F.kems_experiment()
    identity = F.activity_identity(
        formula="MgO",
        T_K=Decimal("1873"),
        endmember_phase=Phase.L,
        component_basis="MgO",
    )
    reference = replace(
        F.observation(
            "magemin-liquid-reference-defaulted-janaf-row",
            experiment.experiment_id,
            identity,
            Decimal("0.3"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="synthetic-defaulted-janaf-row",
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim={
                "value": "0.10",
                "unit": "dex",
                "confidence_level": "one_sigma",
            },
            locator=F.loc(page=4, table="2"),
            value=Decimal("0.10"),
            basis="dex",
        ),
    )
    converted, conversion_uncertainty = (
        score_module._fusion_comparison_reference_with_verdict(
            reference, engine=Engine.MAGEMIN
        )
    )
    assert conversion_uncertainty is not None
    assert len(conversion_uncertainty.confidence_flags) == 1
    _rename_janaf_confidence_diagnostic(
        monkeypatch, conversion_uncertainty.confidence_flags[0]
    )
    prediction = replace(
        _predict(converted.value.point, converted.identity),
        engine=Engine.MAGEMIN,
        channel=Engine.MAGEMIN.value,
    )
    context = _context(F.work(), experiment, reference, review="reviewed")
    compilation_context = replace(
        context,
        origins={
            reference.observation_id: "compilations-janaf/synthetic-row.yaml"
        },
    )
    monkeypatch.setattr(
        score_module,
        "run_validity_gates",
        lambda *args, **kwargs: GateOutcome(True),
    )
    monkeypatch.setattr(
        score_module,
        "resolve_source_relation",
        lambda *args, **kwargs: SourceRelation.INDEPENDENT,
    )

    def compile_row():
        return compile_residual(
            reference,
            Engine.MAGEMIN,
            context=context,
            comparison_ids={reference.observation_id},
            prediction=prediction,
        )[0]

    residual = compile_row()
    assert residual.conversion_sigma_confidence_unstated is True
    assert not any(
        score_module._is_flagged_stratum_notice(notice)
        or score_module._is_fusion_conversion_notice(notice)
        for notice in residual.notices
    )
    assert residual.numeric is not None
    assert residual.status is ResidualStatus.MATCH

    sibling_compilation_notice = Notice(
        kind=NoticeKind.DERIVATION_USES_COMPILATION,
        affected_quantities=(Quantity.ACTIVITY,),
        reason="sibling_compilation_derivation: unrelated source lineage",
        origin="synthetic-sibling-compilation-notice",
        band="sibling compilation derivation",
    )
    residual = replace(
        residual, notices=(*residual.notices, sibling_compilation_notice)
    )
    current = {"residual": residual}

    def score_with_compiled_row(score_context, **kwargs):
        del kwargs
        row = current["residual"]
        return (
            [row],
            {},
            score_module._compilation_decision_strata([row], score_context),
        )

    monkeypatch.setattr(
        score_module, "_score_store_with_decisions", score_with_compiled_row
    )
    monkeypatch.setattr(
        compilation_tier_module, "_nasa9_fit_comparisons", lambda *args, **kwargs: ()
    )

    def assert_every_consumer_agrees(row: Residual) -> None:
        payload = score_module.residual_to_plain(row)
        payload_notices = payload["notices"]
        assert isinstance(payload_notices, list)
        conversion_notice = next(
            notice
            for notice in payload_notices
            if notice["reason"].startswith(
                "MAGEMin native solid-reference conversion;"
            )
        )
        sibling_notice = next(
            notice
            for notice in payload_notices
            if notice["reason"]
            == "sibling_compilation_derivation: unrelated source lineage"
        )
        assert score_module._flagged_payload_strata(
            payload, notice_subset=(conversion_notice,)
        ) == (score_module.FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION,)
        assert score_module._flagged_payload_strata(
            payload, notice_subset=(sibling_notice,)
        ) == ()
        assert score_module._compilation_residuals([row], compilation_context) == []
        live_compilation_headline = next(
            record
            for record in score_module.headline_rows(
                [row],
                context=compilation_context,
                tier="compilation",
                engines=(Engine.MAGEMIN,),
            )
            if record["rail"] == "melt_activity"
            and record["engine"] == Engine.MAGEMIN.value
        )
        assert live_compilation_headline["n"] == 0
        live_measured_headline = next(
            record
            for record in score_module.headline_rows(
                [row],
                context=context,
                tier="measured",
                engines=(Engine.MAGEMIN,),
            )
            if record["rail"] == "melt_activity"
            and record["engine"] == Engine.MAGEMIN.value
        )
        assert live_measured_headline["n"] == 0
        serialized_headlines = score_module.headline_payload_records(
            [payload],
            engines=(Engine.MAGEMIN,),
            observations=compilation_context.observations,
            origins=compilation_context.origins,
        )
        serialized_measured_headline = next(
            record
            for record in serialized_headlines
            if record["tier"] == "measured"
            and record["rail"] == "melt_activity"
            and record["engine"] == Engine.MAGEMIN.value
        )
        serialized_compilation_headline = next(
            record
            for record in serialized_headlines
            if record["tier"] == "compilation"
            and record["rail"] == "melt_activity"
            and record["engine"] == Engine.MAGEMIN.value
        )
        assert serialized_measured_headline["n"] == 0
        assert serialized_compilation_headline["n"] == 0
        assert serialized_compilation_headline["decision_strata"] == []

        live_table = compilation_tier_module.compilation_tier_lines(
            [row], compilation_context.observations, compilation_context.origins
        )
        payload_table = compilation_tier_module.compilation_tier_lines_from_payloads(
            [payload],
            compilation_context.observations,
            compilation_context.origins,
        )
        census = compilation_tier_module.compilation_tier_census(
            compilation_context,
            engines=(Engine.MAGEMIN,),
            audit_compile_residual=False,
        )
        census_row = next(
            item
            for item in census["rows"]
            if item["family"] == "compilations-janaf"
        )
        hero_diagnostics: dict[tuple[str, str], dict[str, object]] = {}
        hero_plot._record_hero_diagnostic(
            hero_diagnostics,
            payload,
            rail="melt_activity",
            engine=Engine.MAGEMIN.value,
            status=row.status,
            engine_observable=True,
        )
        hero_counts = hero_diagnostics[("melt_activity", Engine.MAGEMIN.value)][
            "open_predict_and_flag_notice_counts_by_kind"
        ]
        assert isinstance(hero_counts, Mapping)
        assert not row.score_eligible
        assert {
            "no_blocking_qualification",
            "not_flagged_stratum",
        } <= set(row.exclusions)
        assert not any(
            line.startswith("| compilations-janaf |") for line in live_table
        )
        assert not any(
            line.startswith("| compilations-janaf |") for line in payload_table
        )
        assert score_module._compilation_decision_strata(
            [row], compilation_context
        ) == []
        assert census_row["median_abs_residual"] is None
        assert census_row["decision_strata"] == []
        has_residual_flagged_stratum = bool(
            score_module._residual_flagged_strata(row)
        )
        assert has_residual_flagged_stratum is True
        assert (
            score_module._has_flagged_decision_notice(row)
            is has_residual_flagged_stratum
        )
        assert (
            hero_counts.get(NoticeKind.DERIVATION_USES_COMPILATION.value) == 1
        )

    assert_every_consumer_agrees(residual)

    def assert_serialized_measured_headline_excludes_marker(row: Residual) -> None:
        payload = score_module.residual_to_plain(row)
        measured_headline = next(
            record
            for record in score_module.headline_payload_records(
                [payload], engines=(Engine.MAGEMIN,)
            )
            if record["tier"] == "measured"
            and record["rail"] == "melt_activity"
            and record["engine"] == Engine.MAGEMIN.value
        )
        assert measured_headline["n"] == 0

    # No observations or origins are supplied: measured admission must reject
    # this otherwise eligible payload because of its typed confidence marker.
    assert_serialized_measured_headline_excludes_marker(residual)
    with monkeypatch.context() as mutation:
        headline_payload_admits = score_module._headline_payload_admits

        def measured_headline_ignoring_marker(row, *, tier):
            if tier == "measured":
                row = dict(row)
                row.pop("conversion_sigma_confidence_unstated", None)
            return headline_payload_admits(row, tier=tier)

        mutation.setattr(
            score_module,
            "_headline_payload_admits",
            measured_headline_ignoring_marker,
        )
        with pytest.raises(AssertionError):
            assert_serialized_measured_headline_excludes_marker(residual)

    # Mutation probe: reverting the live compilation filter to notice-only
    # classification admits this marked row and breaks the production headline.
    with monkeypatch.context() as mutation:
        compile_residuals = score_module._compilation_residuals

        def notice_only_compilation_residuals(residuals, score_context):
            with monkeypatch.context() as notice_only:
                notice_only.setattr(
                    score_module,
                    "_residual_flagged_strata",
                    lambda current: score_module.flagged_strata(current.notices),
                )
                return compile_residuals(residuals, score_context)

        mutation.setattr(
            score_module,
            "_compilation_residuals",
            notice_only_compilation_residuals,
        )
        with pytest.raises(AssertionError):
            assert_every_consumer_agrees(residual)


def test_fusion_conversion_without_printed_janaf_sigma_has_typed_no_band() -> None:
    from simulator.battery.score import fusion_comparison_reference

    temperature = Decimal("2000")
    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="CaO",
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis="CaO",
        ),
        "lime",
    )
    reference = replace(
        F.observation(
            "fusion-reference-without-janaf-sigma",
            experiment.experiment_id,
            identity,
            Decimal("0.3"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="fusion-no-sigma-fixture",
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="±0.10 standard deviation of log10(a) as printed",
            locator=F.loc(page=4, table="2"),
        ),
    )
    converted = fusion_comparison_reference(
        reference, engine=Engine.INTERNAL_ANALYTICAL
    )
    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        prediction=_predict(converted.value.point, converted.identity),
    )

    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.numeric.decision_band is None
    assert residual.refusal is not None
    assert residual.refusal.detail["reason"] == "conversion_uncertainty_unprinted"
    assert any(
        item.reason.startswith("reference_converted_via_fusion;")
        for item in residual.notices
    )


def test_sio2_quartz_printed_fusion_band_reaches_scored_conversion() -> None:
    from simulator.battery import score as score_module

    temperature = Decimal("1500")
    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        ),
        "quartz",
    )
    reference = replace(
        F.observation(
            "quartz-fusion-band-score-conversion",
            experiment.experiment_id,
            identity,
            Decimal("0.3"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="synthetic-quartz-fusion-band",
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="±0.10 dex",
            locator=F.loc(page=4, table="2"),
            value=Decimal("0.10"),
            basis="dex",
        ),
    )

    converted = score_module.fusion_comparison_reference(
        reference, engine=Engine.INTERNAL_ANALYTICAL
    )
    conversion_notice = next(
        notice
        for notice in converted.notices
        if notice.reason.startswith("reference_converted_via_fusion;")
    )
    # O-037 p. 37 (folio 1753) gives σ(dH_fus)=0.8 kJ/mol. The owner derives
    # σ(dS_fus)=0.471698... J/(mol K) and σ(dG_fus,1500 K)=0.0924528... kJ/mol.
    assert "dS_fus_sigma=0.4716981132075471698113207547 J/(mol K)" in (
        conversion_notice.band
    )
    assert "dG_fus_sigma=0.09245283018867924528301886792 kJ/mol" in (
        conversion_notice.band
    )

    residual, _candidate = score_module.compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        prediction=_predict(converted.value.point, converted.identity),
    )

    assert residual.numeric is not None
    assert residual.numeric.decision_band is not None
    assert residual.numeric.decision_band.band_basis == "fusion_combined_row_printed"
    assert (
        residual.numeric.decision_band.value
        > score_module.NORMAL_95_TICKET_MULTIPLIER * Decimal("0.10")
    )


@pytest.mark.parametrize(
    ("formula", "polymorph", "expected_offset", "tables"),
    (
        ("Al2O3", "corundum", Decimal("0.455"), ("Al-096", "Al-100")),
        ("CaO", "lime", Decimal("0.842"), ("Ca-027", "Ca-028")),
        (
            "SiO2",
            "cristobalite_high",
            Decimal("0.008"),
            ("O-035", "O-038"),
        ),
    ),
)
def test_solid_activity_fusion_conversion_reports_positive_offset(
    formula: str,
    polymorph: str,
    expected_offset: Decimal,
    tables: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.enums import Polymorph
    from simulator.battery.generators.janaf import janaf_fusion_energy
    from simulator.battery.score import fusion_comparison_reference

    temperature = Decimal("1933")
    experiment = F.kems_experiment()
    identity = F.activity_identity(
        formula=formula,
        T_K=temperature,
        endmember_phase=Phase.CR,
        component_basis=formula,
    )
    reference_state = identity.reference_state
    assert reference_state is not None and reference_state.is_value
    assert reference_state.value is not None
    endmember = replace(
        reference_state.value.endmember,
        polymorph=State.of(Polymorph(polymorph)),
    )
    identity = replace(
        identity,
        reference_state=State.of(
            replace(reference_state.value, endmember=endmember)
        ),
    )
    reference = F.observation(
        f"{formula}-solid-activity-at-1933K",
        experiment.experiment_id,
        identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-solid-reference-anchor",
    )

    converted = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    notice = next(
        item
        for item in converted.notices
        if item.reason.startswith("reference_converted_via_fusion;")
    )
    offset = Decimal(notice.reason.partition("offset_dex=+")[2].split(";")[0])
    fusion = janaf_fusion_energy(formula, temperature)
    # Existing row-derived offset pins: Al-096/Al-100, Ca-027/Ca-028, and
    # O-035/O-038 respectively. Tolerance reflects their printed precision.
    assert abs(offset - expected_offset) <= Decimal("0.002")
    assert offset > 0
    assert fusion.crystal_table == tables[0]
    assert fusion.liquid_table == tables[1]
    assert f"tables={tables[0]}/{tables[1]}" in notice.band
    assert f"T={temperature} K" in notice.reason
    assert "reference-state conversion (not model error)" in notice.reason
    assert converted.identity.reference_state.value.endmember.phase.value is Phase.L
    if formula == "SiO2":
        # O-038 prints high-cristobalite -> liquid at 1996 +/- 5 K, so its
        # accepted band is [1991, 2001] K. The owner crossing is inside it.
        assert "accepted_Tm_band=[1991,2001] K" in notice.band
        assert f"JANAF fusion crossing {fusion.melting_temperature_K} K" in (
            notice.band
        )
        assert "band_relation=inside" in notice.band
        assert (
            "mismatch_interpretation=JANAF table crossing is within the printed "
            "accepted melting-point band" in notice.band
        )
        assert "JANAF_from_accepted_Tm_band=" not in notice.band

        import simulator.reference_data.janaf as janaf_owner

        real_pair_resolver = janaf_owner._janaf_fusion_energy_for_pair

        def crossing_one_kelvin_above_band(oxide, solid_table, liquid_table, at_K):
            result = real_pair_resolver(oxide, solid_table, liquid_table, at_K)
            if (solid_table, liquid_table) == ("O-035", "O-038"):
                # 2002 K is one K above the O-038-derived upper edge, 2001 K.
                return replace(result, melting_temperature_K=Decimal("2002"))
            return result

        monkeypatch.setattr(
            janaf_owner,
            "_janaf_fusion_energy_for_pair",
            crossing_one_kelvin_above_band,
        )
        outside_band = fusion_comparison_reference(
            reference, engine=Engine.OPENIMCC
        )
        outside_notice = next(
            item
            for item in outside_band.notices
            if item.reason.startswith("reference_converted_via_fusion;")
        )
        assert "JANAF fusion crossing 2002 K" in outside_notice.band
        assert "accepted_Tm_band=[1991,2001] K" in outside_notice.band
        assert "JANAF_from_accepted_Tm_band=1 K" in outside_notice.band
        assert "mismatch_interpretation=table/accepted melting-point mismatch" in (
            outside_notice.band
        )


def test_periclase_fusion_conversion_uses_restored_janaf_rows() -> None:
    from simulator.battery.score import fusion_comparison_reference

    temperature = Decimal("1873")

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="MgO",
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis="MgO",
        ),
        "periclase",
    )
    reference = F.observation(
        "mgo-periclase-solid-activity-at-1873K",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-mgo-solid-reference-anchor",
    )
    converted = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    assert converted.value.point != reference.value.point
    assert converted.identity.reference_state.value.endmember.phase.value is Phase.L
    assert any(
        notice.reason.startswith("reference_converted_via_fusion;")
        for notice in converted.notices
    )


def test_guo_periclase_measurement_uses_thermoengine_fusion_reference_owner() -> None:
    from simulator.battery.score import fusion_comparison_reference

    context = _migrated_extract_context("guo-2021-mgo-activity-cmas-slag.yaml")
    reference = next(
        observation
        for observation in context.observations.values()
        if observation.source_id == "guo-2021-mgo-activity-cmas-slag"
        and observation.value.point == Decimal("0.6376")
        and observation.identity.reference_state.is_value
        and observation.identity.reference_state.value.endmember.polymorph.value
        == "periclase"
    )
    converted = fusion_comparison_reference(
        reference, engine=Engine.THERMOENGINE
    )
    assert converted.value.point != reference.value.point
    assert abs(converted.value.point - Decimal("0.1024623")) < Decimal("0.00001")
    assert converted.identity.reference_state.value.endmember.phase.value is Phase.L
    assert any(
        notice.reason.startswith("reference_converted_via_fusion;")
        for notice in converted.notices
    )


def test_periclase_solid_activity_fusion_conversion_uses_janaf_nodes() -> None:
    """At 1873 K, Mg-008 and Mg-009 give the expected periclase-to-liquid shift.

    Linear interpolation uses 73/100 of each table's 1800-to-1900 K span:
    G_s° = -360.851 + 0.73*(-340.395 + 360.851) = -345.91812 kJ/mol;
    G_l° = -330.816 + 0.73*(-312.503 + 330.816) = -317.44751 kJ/mol.
    ΔG_fus = G_l° - G_s° = +28.47061 kJ/mol, so
    Δlog10(a) = 28.47061*1000/(8.31441*1873*ln(10)) = +0.793984 dex.
    """
    from simulator.battery.generators.janaf import janaf_fusion_energy
    from simulator.battery.score import fusion_comparison_reference

    temperature = Decimal("1873")
    fusion = janaf_fusion_energy("MgO", temperature)
    assert fusion.crystal_table == "Mg-008"
    assert fusion.liquid_table == "Mg-009"
    assert fusion.delta_g_fus_kJ_per_mol > 0
    # Round 9 restored the 3200 K node in both tables, moving the crossing.
    assert abs(
        fusion.melting_temperature_K - Decimal("3104.968203")
    ) < Decimal("0.00001")
    at_melting = janaf_fusion_energy("MgO", fusion.melting_temperature_K)
    assert abs(at_melting.delta_g_fus_kJ_per_mol) < Decimal("1e-20")

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="MgO",
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis="MgO",
        ),
        "periclase",
    )
    reference = F.observation(
        "mgo-periclase-solid-activity-at-1873K",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-mgo-solid-reference-anchor",
    )
    converted = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    notice = next(
        item
        for item in converted.notices
        if item.reason.startswith("reference_converted_via_fusion;")
    )
    offset = Decimal(notice.reason.partition("offset_dex=+")[2].split(";")[0])
    assert abs(offset - Decimal("0.793984")) <= Decimal("0.002")
    assert converted.identity.reference_state.value.endmember.phase.value is Phase.L

    wrong_polymorph = replace(
        reference,
        identity=_with_activity_reference_polymorph(identity, "spinel"),
    )
    refused = fusion_comparison_reference(
        wrong_polymorph, engine=Engine.OPENIMCC
    )
    assert refused.value.point == reference.value.point
    assert refused.identity.reference_state.value.endmember.phase.value is Phase.CR
    assert not any(
        notice.reason.startswith("reference_converted_via_fusion;")
        for notice in refused.notices
    )


@pytest.mark.parametrize(
    ("source_phase", "engine", "notice_prefix", "converted_phase"),
    (
        (
            Phase.L,
            Engine.MAGEMIN,
            "MAGEMin native solid-reference conversion;",
            Phase.CR,
        ),
        (
            Phase.CR,
            Engine.OPENIMCC,
            "reference_converted_via_fusion;",
            Phase.L,
        ),
    ),
)
def test_cao_mgo_printed_fusion_uncertainty_reaches_conversion_scores(
    source_phase: Phase,
    engine: Engine,
    notice_prefix: str,
    converted_phase: Phase,
) -> None:
    from simulator.battery import score as score_module

    temperature = Decimal("1873")
    experiment = F.kems_experiment()
    identity = F.activity_identity(
        formula="MgO",
        T_K=temperature,
        endmember_phase=source_phase,
        component_basis="MgO",
    )
    if source_phase is Phase.CR:
        identity = _with_activity_reference_polymorph(identity, "periclase")
    reference = replace(
        F.observation(
            f"mgo-{engine.value}-fusion-conversion-with-printed-band",
            experiment.experiment_id,
            identity,
            Decimal("0.3"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="synthetic-mgo-liquid-reference",
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="±0.10 dex",
            locator=F.loc(page=4, table="2"),
            value=Decimal("0.10"),
            basis="dex",
        ),
    )

    converted, conversion_uncertainty = (
        score_module._fusion_comparison_reference_with_verdict(
            reference, engine=engine
        )
    )
    conversion_notice = next(
        notice
        for notice in converted.notices
        if notice.reason.startswith(notice_prefix)
    )
    assert conversion_notice.band is not None
    assert "accepted_Tm_band=[3075,3135] K" in conversion_notice.band
    assert "dH_fus_sigma=16.7 kJ/mol" in conversion_notice.band
    assert "dS_fus_sigma=5.378421900161030595813204509 J/(mol K)" in (
        conversion_notice.band
    )
    assert "tables=Mg-008/Mg-009" in conversion_notice.band
    assert conversion_uncertainty is not None
    assert conversion_uncertainty.standard_uncertainty_dex == Decimal(
        "0.1847909387739342243336083175"
    )
    assert conversion_uncertainty.components[0].table_pair == (
        "Mg-008",
        "Mg-009",
    )
    assert (
        converted.identity.reference_state.value.endmember.phase.value
        is converted_phase
    )

    prediction = replace(
        _predict(
            converted.value.point * Decimal("1.4125375446227544"),
            converted.identity,
            coefficient_sources=(
                _openimcc_activity_sources() if engine is Engine.OPENIMCC
                else ("nasa-cea-thermo",)
            ),
        ),
        engine=engine,
        channel=engine.value,
    )
    residual, _candidate = score_module.compile_residual(
        reference,
        engine,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        prediction=prediction,
    )
    assert residual.numeric is not None
    assert residual.numeric.decision_band is not None
    assert residual.numeric.decision_band.band_basis == "fusion_combined_row_printed"
    assert residual.numeric.decision_band.value == Decimal(
        "0.4118149307742996443558627197"
    )


@pytest.mark.parametrize(
    (
        "formula",
        "phase",
        "polymorph",
        "engine",
        "expected_pair",
        "expected_band",
        "expected_relation",
        "notice_prefix",
        "temperature",
        "unset_polymorph",
    ),
    (
        pytest.param(
            "CaO",
            Phase.CR,
            "lime",
            Engine.OPENIMCC,
            ("Ca-027", "Ca-028"),
            "accepted_Tm_band=[3199.99,3200.01] K",
            "inside",
            "reference_converted_via_fusion;",
            Decimal("2000"),
            False,
            id="cao-shared-conversion",
        ),
        pytest.param(
            "MgO",
            Phase.CR,
            "periclase",
            Engine.OPENIMCC,
            ("Mg-008", "Mg-009"),
            "accepted_Tm_band=[3104.99,3105.01] K",
            "below",
            "reference_converted_via_fusion;",
            Decimal("2000"),
            False,
            id="mgo-shared-conversion",
        ),
        pytest.param(
            "CaO",
            Phase.CR,
            None,
            Engine.OPENIMCC,
            ("Ca-027", "Ca-028"),
            "accepted_Tm_band=[3199.99,3200.01] K",
            "inside",
            "reference_converted_via_fusion;",
            Decimal("2000"),
            False,
            id="cao-inferred-solid-conversion",
        ),
        pytest.param(
            "MgO",
            Phase.CR,
            None,
            Engine.OPENIMCC,
            ("Mg-008", "Mg-009"),
            "accepted_Tm_band=[3104.99,3105.01] K",
            "below",
            "reference_converted_via_fusion;",
            Decimal("2000"),
            False,
            id="mgo-inferred-solid-conversion",
        ),
        pytest.param(
            "MgO",
            Phase.L,
            None,
            Engine.MAGEMIN,
            ("Mg-008", "Mg-009"),
            "accepted_Tm_band=[3104.99,3105.01] K",
            "below",
            "MAGEMin native solid-reference conversion;",
            Decimal("2000"),
            False,
            id="mgo-magemin-early-return",
        ),
        pytest.param(
            "CaO",
            Phase.CR,
            None,
            Engine.OPENIMCC,
            ("Ca-027", "Ca-028"),
            "accepted_Tm_band=[3199.99,3200.01] K",
            "inside",
            "reference_converted_via_fusion;",
            Decimal("2000"),
            True,
            id="cao-unset-polymorph",
        ),
        pytest.param(
            "MgO",
            Phase.CR,
            None,
            Engine.OPENIMCC,
            ("Mg-008", "Mg-009"),
            "accepted_Tm_band=[3104.99,3105.01] K",
            "below",
            "reference_converted_via_fusion;",
            Decimal("2000"),
            True,
            id="mgo-unset-polymorph",
        ),
        pytest.param(
            "CaO",
            Phase.CR,
            "lime",
            Engine.OPENIMCC,
            ("Ca-027", "Ca-028"),
            "accepted_Tm_band=[3199.99,3200.01] K",
            "inside",
            "solid reference recorded at T=",
            Decimal("3300"),
            False,
            id="cao-above-crossing-return",
        ),
        pytest.param(
            "MgO",
            Phase.CR,
            "periclase",
            Engine.OPENIMCC,
            ("Mg-008", "Mg-009"),
            "accepted_Tm_band=[3104.99,3105.01] K",
            "below",
            "solid reference recorded at T=",
            Decimal("3300"),
            False,
            id="mgo-above-crossing-return",
        ),
        pytest.param(
            "CaO",
            Phase.CR,
            None,
            Engine.OPENIMCC,
            ("Ca-027", "Ca-028"),
            "accepted_Tm_band=[3199.99,3200.01] K",
            "inside",
            "printed_solid_reference_above_melting",
            Decimal("3300"),
            False,
            id="cao-omitted-polymorph-above-crossing",
        ),
        pytest.param(
            "MgO",
            Phase.CR,
            None,
            Engine.OPENIMCC,
            ("Mg-008", "Mg-009"),
            "accepted_Tm_band=[3104.99,3105.01] K",
            "below",
            "printed_solid_reference_above_melting",
            Decimal("3300"),
            False,
            id="mgo-omitted-polymorph-above-crossing",
        ),
    ),
)
def test_cao_mgo_band_mutation_reaches_conversion_consumers(
    monkeypatch: pytest.MonkeyPatch,
    formula: str,
    phase: Phase,
    polymorph: str | None,
    engine: Engine,
    expected_pair: tuple[str, str],
    expected_band: str,
    expected_relation: str,
    notice_prefix: str,
    temperature: Decimal,
    unset_polymorph: bool,
    owner_half_width: Decimal | None = Decimal("0.01"),
    assertion_target: str = "all",
    delivered_verdicts: list[object] | None = None,
) -> None:
    """Each CaO/MgO route renders a band mutated on its selected owner verdict.

    The in-process mutation narrows the selected pair's accepted-T half-width
    to 0.01 K. A consumer using a stale/unbanded verdict fails the literal
    notice assertions below.
    """

    from simulator.battery import score as score_module
    from simulator.battery.compilation_tier import predict_thermo_attempt
    import simulator.reference_data.janaf as janaf_owner

    above_crossing_notice = notice_prefix in (
        "solid reference recorded at T=",
        score_module.REFERENCE_POLYMORPH_ABOVE_MELTING_REASON,
    )

    experiment = F.kems_experiment()
    identity = F.activity_identity(
        formula=formula,
        T_K=temperature,
        endmember_phase=phase,
        component_basis=formula,
    )
    if phase is Phase.CR:
        identity = (
            _without_activity_reference_polymorph(identity)
            if unset_polymorph
            else _with_activity_reference_polymorph(identity, polymorph)
        )
    reference = F.observation(
        f"{formula}-owner-band-mutation-{engine.value}",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-cao-mgo-owner-band-mutation",
    )

    original_resolver = janaf_owner._janaf_fusion_energy_for_pair
    resolved_pairs: list[tuple[str, str]] = []

    def narrow_selected_band(oxide, solid_table, liquid_table, at_K):
        fusion = original_resolver(oxide, solid_table, liquid_table, at_K)
        pair = (solid_table, liquid_table)
        if pair == expected_pair:
            resolved_pairs.append(pair)
            verdict = replace(
                fusion,
                accepted_melting_temperature_uncertainty_K=owner_half_width,
            )
            if delivered_verdicts is not None:
                delivered_verdicts.append(verdict)
            return verdict
        return fusion

    monkeypatch.setattr(
        janaf_owner, "_janaf_fusion_energy_for_pair", narrow_selected_band
    )
    converted = score_module.fusion_comparison_reference(reference, engine=engine)
    notice = next(
        item for item in converted.notices if item.reason.startswith(notice_prefix)
    )

    assert expected_pair in resolved_pairs
    if delivered_verdicts is not None:
        assert delivered_verdicts, "mutation did not deliver an owner verdict"
        assert all(
            getattr(verdict, "accepted_band_K", object()) is None
            for verdict in delivered_verdicts
        ), "delivered owner verdict retained the original accepted band"
    if assertion_target in ("all", "score"):
        assert notice.band is not None
        assert expected_band in notice.band, "score notice missed selected fusion band"
        assert f"band_relation={expected_relation};" in notice.band
        assert "mismatch_interpretation=" in notice.band
        if above_crossing_notice:
            assert "liquid_status=natural" in notice.band
    if (
        assertion_target in ("all", "inference")
        and phase is Phase.CR
        and polymorph is None
        and not unset_polymorph
        and not above_crossing_notice
    ):
        inference_notice = next(
            item
            for item in converted.notices
            if item.reason.startswith(
                f"{score_module.REFERENCE_POLYMORPH_INFERRED_REASON}:"
            )
        )
        assert inference_notice.band is not None
        assert expected_band in inference_notice.band, (
            "inference notice missed selected fusion band"
        )
        assert f"band_relation={expected_relation};" in inference_notice.band

    if assertion_target in ("all", "compiler") and not above_crossing_notice:
        entropy_identity = F.oxide_identity(
            formula,
            Phase.CR,
            T_K=temperature,
            per=PerBasis.MOL_SPECIES,
            polymorph=("lime" if formula == "CaO" else "periclase"),
        )
        entropy_identity = replace(
            entropy_identity,
            quantity=Quantity.ENTROPY_OF_FUSION,
            per=State.not_applicable("not a fusion basis"),
            standard_pressure_Pa=State.not_applicable(
                "not a pressure-dependent property"
            ),
            reaction=State.not_applicable("not a formation quantity"),
            formation_elements=State.not_applicable("not a formation quantity"),
            subtype=State.of("solid_to_liquid"),
        )
        entropy_observation = F.observation(
            f"{formula}-owner-band-mutation-entropy",
            F.tabulation_experiment().experiment_id,
            entropy_identity,
            Decimal("24"),
            evidence=EvidenceClass.MEASURED_DIRECT,
        )
        if delivered_verdicts is not None:
            delivered_verdicts.clear()
        tier_attempt = predict_thermo_attempt(
            Engine.INTERNAL_ANALYTICAL, entropy_observation
        )
        if assertion_target == "compiler" and delivered_verdicts is not None:
            assert delivered_verdicts, (
                "compiler invocation did not deliver an owner verdict"
            )
            assert all(
                getattr(verdict, "accepted_band_K", object()) is None
                for verdict in delivered_verdicts
            ), "compiler received an owner verdict with its original accepted band"
        tier_notice = next(
            item
            for item in tier_attempt.notices
            if item.reason == "janaf_fusion_transition_off_equilibrium"
        )
        assert expected_band in tier_notice.band, (
            "compiler tier missed selected fusion band"
        )
        assert f"band_relation={expected_relation};" in tier_notice.band


@pytest.mark.parametrize(
    "temperature", (Decimal("1823"), Decimal("1873"))
)
def test_unnamed_cao_reference_phase_infers_the_only_janaf_solid(
    temperature: Decimal,
) -> None:
    """CaO has one JANAF crystal below its melting point, so the omission is sized 'not sized'."""

    import json

    from simulator.battery.generators.janaf import _janaf_stable_crystal_set
    from simulator.battery.score import (
        REFERENCE_POLYMORPH_INFERRED_REASON,
        fusion_comparison_reference,
    )

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="CaO",
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis="CaO",
        ),
        None,
    )
    reference = F.observation(
        f"cao-unknown-polymorph-at-{temperature}K",
        experiment.experiment_id,
        identity,
        Decimal("0.25"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-unknown-cao-polymorph",
    )
    assert reference.admission.status is AdmissionStatus.ADMITTED
    stable = _janaf_stable_crystal_set("CaO", temperature)

    converted = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    notice = next(
        item
        for item in converted.notices
        if item.reason.startswith(f"{REFERENCE_POLYMORPH_INFERRED_REASON}:")
    )
    detail = json.loads(notice.reason.split(":", 1)[1])

    assert stable.alternatives == ()
    assert detail == {
        "comparison_phase": None,
        "comparison_table_id": None,
        "phase": stable.selected.polymorph.value,
        "sizing_dex": "not sized",
        "table_id": stable.selected.table_id,
    }
    assert converted.identity.reference_state.value.endmember.phase.value is Phase.L
    assert converted.value.point != reference.value.point
    assert reference.identity.reference_state.value.endmember.polymorph.is_unknown


def test_stated_silica_polymorph_is_not_reinferred() -> None:
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=Decimal("1600"),
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        ),
        "quartz",
    )
    reference = F.observation(
        "silica-stated-quartz-reference",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-stated-silica-polymorph",
    )

    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)

    assert comparison.value.point != reference.value.point
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.L
    assert any(
        notice.reason.startswith("reference_converted_via_fusion;")
        and "tables=O-037/O-038" in (notice.band or "")
        for notice in comparison.notices
    )


@pytest.mark.parametrize("engine", (Engine.OPENIMCC, Engine.MAGEMIN))
def test_solid_reference_without_temperature_remains_a_missing_input_refusal(
    engine: Engine,
) -> None:
    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=Decimal("1823"),
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        ),
        None,
    )
    identity = replace(identity, temperature_K=State.unknown("source omits T"))
    reference = F.observation(
        "silica-solid-reference-without-temperature",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-missing-solid-reference-temperature",
    )

    residual, _candidate = compile_residual(
        reference,
        engine,
        context=_context(F.work(), experiment, reference, review="reviewed"),
    )

    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_INCOMPLETE
    assert residual.refusal.detail["reason"] == (
        "solid_liquid_reference_conversion_missing_input"
    )
    assert residual.refusal.detail["missing_input"] == (
        "activity observation temperature_K"
    )
    assert residual.refusal.detail["notice"] == (
        "fusion conversion missing input: activity observation has no temperature_K"
    )


def test_kume_2000_silica_unnamed_phase_infers_the_stable_crystal() -> None:
    from simulator.battery.generators.janaf import _janaf_stable_crystal_set
    from simulator.battery.score import (
        REFERENCE_POLYMORPH_INFERRED_REASON,
        fusion_comparison_reference,
        temperature_of,
    )

    context = load_score_context(sources=("kume-2000-cao-activities",))
    reference = context.observations[
        "kume-2000-cao-activities::kume_2000_table1_sample_1_sio2_activity"
    ]
    temperature = temperature_of(reference.identity)
    assert temperature is not None
    stable = _janaf_stable_crystal_set("SiO2", temperature)

    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)

    assert comparison.value.point != reference.value.point
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.L
    notice = next(
        item
        for item in comparison.notices
        if item.reason.startswith(f"{REFERENCE_POLYMORPH_INFERRED_REASON}:")
    )
    detail = json.loads(notice.reason.split(":", 1)[1])
    nearest = min(
        stable.alternatives,
        key=lambda item: abs(item.gibbs_kJ_per_mol - stable.selected.gibbs_kJ_per_mol),
    )
    assert detail["phase"] == stable.selected.polymorph.value
    assert detail["table_id"] == stable.selected.table_id
    assert detail["comparison_phase"] == nearest.polymorph.value
    assert detail["comparison_table_id"] == nearest.table_id
    assert detail["janaf_tridymite"] == "absent"
    assert reference.identity.reference_state.value.endmember.polymorph.is_unknown


def test_unnamed_source_phase_scores_with_the_inferred_polymorph_flag() -> None:
    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=Decimal("1823"),
            endmember_phase=Phase.CR,
            component_basis="SiO2",
            composition=Composition(
                basis="ordered_complete_mole_inventory",
                components=(
                    ("SiO2", Decimal("0.5")),
                    ("CaO", Decimal("0.5")),
                ),
                amount_basis=AmountBasis.MOLE_FRACTION,
            ),
        ),
        None,
    )
    reference = F.observation(
        "silica-inferred-polymorph-residual",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-valid-method-solid-reference",
    )
    context = _context(F.work(), experiment, reference, review="reviewed")
    from simulator.battery.score import (
        REFERENCE_POLYMORPH_INFERRED_REASON,
        fusion_comparison_reference,
    )

    converted = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    residual, candidate = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=context,
        prediction=_predict(converted.value.point, converted.identity),
    )

    # Prediction is the converted liquid point, so the residual is zero.
    # The row is still NO_BAND: the inference flag is a flagged stratum and
    # the JANAF fusion sigma is unprinted.
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.score_eligible is False
    assert "not_flagged_stratum" in residual.exclusions
    assert residual.numeric is not None
    assert residual.numeric.decision_band is None
    assert residual.numeric.value == Decimal("0")
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.DECISION_RULE_MISSING
    assert residual.refusal.detail["reason"] == "conversion_uncertainty_unprinted"
    assert candidate is not None
    assert any(
        notice.reason.startswith(f"{REFERENCE_POLYMORPH_INFERRED_REASON}:")
        for notice in residual.notices
    )
    assert reference.identity.reference_state.value.endmember.polymorph.is_unknown

    quartz_identity = _with_activity_reference_polymorph(identity, "quartz")
    mismatched, _candidate = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=context,
        prediction=_predict(Decimal("0.3"), quartz_identity),
    )
    assert mismatched.status is ResidualStatus.REFUSED
    assert mismatched.refusal is not None
    assert mismatched.refusal.reason in {
        RefusalReason.IDENTITY_UNKNOWN,
        RefusalReason.IDENTITY_MISMATCH,
    }


@pytest.mark.parametrize(
    ("formula", "temperature_K", "crossing_K"),
    (
        ("Al2O3", Decimal("2400"), Decimal("2326.528497409326424870466321")),
        ("Al2O3", Decimal("2500"), Decimal("2289.031679617453676031081889")),
        ("SiO2", Decimal("2000"), Decimal("1994.469026548672566371681416")),
    ),
)
def test_unnamed_reference_phase_above_crossing_is_not_selected_from_temperature(
    formula: str,
    temperature_K: Decimal,
    crossing_K: Decimal,
) -> None:
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula=formula,
            T_K=temperature_K,
            endmember_phase=Phase.CR,
            component_basis=formula,
            composition=Composition(
                basis="ordered_complete_mole_inventory",
                components=(("SiO2", Decimal("0.5")), ("Al2O3", Decimal("0.5"))),
                amount_basis=AmountBasis.MOLE_FRACTION,
            ),
        ),
        None,
    )
    reference = F.observation(
        f"inferred-{formula}-activity-at-{temperature_K}-K",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-inferred-solid-reference",
    )

    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)

    assert temperature_K > crossing_K
    assert comparison.value.point == reference.value.point
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.CR
    assert any(
        notice.reason == "printed_solid_reference_above_melting"
        for notice in comparison.notices
    )


def test_unnamed_silica_reference_phase_selects_the_stable_janaf_table() -> None:
    import json

    from simulator.battery.generators.janaf import _janaf_stable_crystal_set
    from simulator.battery.score import (
        REFERENCE_POLYMORPH_INFERRED_REASON,
        fusion_comparison_reference,
    )

    temperature = Decimal("1823")
    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        ),
        None,
    )
    reference = F.observation(
        "silica-unknown-polymorph-with-multiple-solid-tables",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-ambiguous-solid-reference",
    )
    stable = _janaf_stable_crystal_set("SiO2", temperature)

    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    detail = json.loads(
        next(
            item.reason
            for item in comparison.notices
            if item.reason.startswith(f"{REFERENCE_POLYMORPH_INFERRED_REASON}:")
        ).split(":", 1)[1]
    )
    assert detail["phase"] == stable.selected.polymorph.value
    assert detail["table_id"] == stable.selected.table_id
    assert comparison.value.point != reference.value.point
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.L


def test_kang_silica_unnamed_reference_phase_infers_the_stable_crystal() -> None:
    from simulator.battery.generators.janaf import _janaf_stable_crystal_set
    from simulator.battery.score import (
        REFERENCE_POLYMORPH_INFERRED_REASON,
        fusion_comparison_reference,
        temperature_of,
    )

    source = "kang-2007-sio2-activity-cas-low-silica"
    context = load_score_context(sources=(source,))
    rows = [
        observation
        for observation in context.observations.values()
        if observation.source_id == source
        and isinstance(observation.identity, Identity)
        and quantity_token(observation.identity) is Quantity.ACTIVITY
    ]
    assert len(rows) == 22

    for reference in rows:
        temperature = temperature_of(reference.identity)
        assert temperature is not None
        stable = _janaf_stable_crystal_set(
            reference.identity.reference_state.value.endmember.formula,
            temperature,
        )
        comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
        assert comparison.identity.reference_state.value.endmember.phase.value is Phase.L
        assert any(
            notice.reason.startswith(
                f"{REFERENCE_POLYMORPH_INFERRED_REASON}:"
            )
            and stable.selected.polymorph.value in notice.reason
            and stable.selected.table_id in notice.reason
            for notice in comparison.notices
        )
        assert reference.identity.reference_state.value.endmember.polymorph.is_unknown


def _quartz_silica_activity_observation():
    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=Decimal("1823"),
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        ),
        "quartz",
    )
    reference = F.observation(
        "silica-unknown-polymorph-activity-golden",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-ambiguous-solid-reference",
    )
    return experiment, reference


def _corrupt_o037_janaf_source_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    from copy import deepcopy

    from simulator.battery.generators import janaf

    original_loader = janaf.load_table_document

    def corrupt_o037_hash(path):
        document = original_loader(path)
        if path.name != "O-037.yaml":
            return document
        corrupted = deepcopy(document)
        corrupted["extraction"]["source_sha256"] = "0" * 64
        return corrupted

    monkeypatch.setattr(janaf, "load_table_document", corrupt_o037_hash)
    monkeypatch.setattr("simulator.reference_data.janaf.load_table_document", corrupt_o037_hash)
    janaf._fusion_table_points.cache_clear()
    janaf._janaf_pure_solid_table_temperature_range.cache_clear()


def test_corrupt_o037_activity_candidate_hash_refuses_compile_residual(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _corrupt_o037_janaf_source_hash(monkeypatch)
    experiment, reference = _quartz_silica_activity_observation()

    residual, _candidate = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=_context(F.work(), experiment, reference, review="reviewed"),
    )

    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_INCOMPLETE
    notice = residual.refusal.detail["notice"]
    assert "O-037" in notice
    assert "JANAF cache hash does not match source sidecar" in notice


def test_corrupt_o037_activity_candidate_is_counted_by_score_store_census(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.score import refusal_census

    _corrupt_o037_janaf_source_hash(monkeypatch)
    experiment, reference = _quartz_silica_activity_observation()
    context = _context(F.work(), experiment, reference, review="reviewed")

    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        include_diagnostics=True,
    )

    assert len(residuals) == 1
    residual = residuals[0]
    assert residual.reference == reference.observation_id
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal is not None
    assert "O-037" in residual.refusal.detail["notice"]
    assert refusal_census(residuals) == {
        "identity_incomplete:solid_liquid_reference_conversion_missing_input": 1
    }


def test_unnamed_alumina_reference_phase_infers_the_stable_crystal() -> None:
    import json

    from simulator.battery.generators.janaf import _janaf_stable_crystal_set
    from simulator.battery.score import (
        REFERENCE_POLYMORPH_INFERRED_REASON,
        fusion_comparison_reference,
    )

    temperature = Decimal("1800")
    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="Al2O3",
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis="Al2O3",
        ),
        None,
    )
    reference = F.observation(
        "alumina-unknown-polymorph-activity",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-ambiguous-solid-reference",
    )
    stable = _janaf_stable_crystal_set("Al2O3", temperature)

    comparison = fusion_comparison_reference(reference)
    detail = json.loads(
        next(
            item.reason
            for item in comparison.notices
            if item.reason.startswith(f"{REFERENCE_POLYMORPH_INFERRED_REASON}:")
        ).split(":", 1)[1]
    )
    assert detail["phase"] == stable.selected.polymorph.value
    assert detail["table_id"] == stable.selected.table_id
    assert comparison.value.point != reference.value.point
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.L


def test_unnamed_silica_reference_with_row_band_still_infers_the_stable_crystal() -> None:
    from simulator.battery.score import (
        REFERENCE_POLYMORPH_INFERRED_REASON,
        fusion_comparison_reference,
    )

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=Decimal("1823"),
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        ),
        None,
    )
    reference = F.observation(
        "silica-inference-bound-exceeds-row-band",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-solid-reference-with-band",
    )
    reference = replace(
        reference,
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="0.01 dex",
            value=Decimal("0.01"),
            basis="log10_dex",
        ),
    )

    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    assert comparison.value.point != reference.value.point
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.L
    assert any(
        item.reason.startswith(f"{REFERENCE_POLYMORPH_INFERRED_REASON}:")
        for item in comparison.notices
    )


def test_unnamed_cao_reference_phase_converts_on_the_only_janaf_solid() -> None:
    import json

    from simulator.battery.score import (
        REFERENCE_POLYMORPH_INFERRED_REASON,
        fusion_comparison_reference,
    )

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="CaO",
            T_K=Decimal("1873"),
            endmember_phase=Phase.CR,
            component_basis="CaO",
        ),
        None,
    )
    reference = F.observation(
        "single-table-cao-reference",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-cao-reference",
    )
    benchmark = F.observation(
        "single-table-cao-reference-benchmark",
        experiment.experiment_id,
        _without_activity_reference_polymorph(identity),
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-cao-reference",
    )

    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    benchmark_comparison = fusion_comparison_reference(
        benchmark, engine=Engine.OPENIMCC
    )
    detail = json.loads(
        next(
            notice.reason
            for notice in comparison.notices
            if notice.reason.startswith(f"{REFERENCE_POLYMORPH_INFERRED_REASON}:")
        ).split(":", 1)[1]
    )

    assert detail["sizing_dex"] == "not sized"
    assert comparison.value.point == benchmark_comparison.value.point
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.L


@pytest.mark.parametrize(
    ("temperature", "expected_shift_dex"),
    (
        (Decimal("1823"), Decimal("-0.96857")),
        (Decimal("1873"), Decimal("-0.90911")),
    ),
)
def test_unknown_cao_polymorph_converts_via_unique_janaf_solid_table(
    temperature: Decimal,
    expected_shift_dex: Decimal,
) -> None:
    """The sole eligible CaO(cr) JANAF table fixes the unnamed solid reference.

    For the same chemical potential, mu = G° + RT ln(a) gives
    log10(a_l/a_s) = -DeltaG_fus/(RT ln(10)). JANAF's DeltaG_fus is in
    kJ/mol, so convert by 1000 and use R = 8.314462618 J/(mol K). The
    interpolated JANAF values are 33.80370 kJ/mol at 1823 K and 32.59870
    kJ/mol at 1873 K, giving shifts -0.96857 and -0.90911 dex. As a
    sanity check, DeltaH_fus(1 - T/Tm), with Tm = 3200 K, gives 34.208 and
    32.966 kJ/mol at those temperatures, close to the JANAF interpolations.

    b150r applied this shift to an omitted polymorph. c1ec62344 (d-165)
    leaves that record on the printed number, and dropped the
    "source polymorph is unknown" clause from the conversion notice.
    800194114 keeps the same shift for a polymorph axis that was never set.
    """
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = _without_activity_reference_polymorph(
        F.activity_identity(
            formula="CaO",
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis="CaO",
        )
    )
    reference = F.observation(
        f"cao-unknown-polymorph-at-{temperature}K",
        experiment.experiment_id,
        identity,
        Decimal("0.25"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-unknown-cao-polymorph",
    )
    assert reference.admission.status is AdmissionStatus.ADMITTED

    converted = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)

    assert converted.identity.reference_state.value.endmember.phase.value is Phase.L
    assert converted.value.point != reference.value.point
    assert abs(
        (converted.value.point / reference.value.point).log10() - expected_shift_dex
    ) < Decimal("0.0005")
    notice = next(
        item
        for item in converted.notices
        if item.kind is NoticeKind.DERIVATION_USES_COMPILATION
    )
    assert "reference_converted_via_fusion" in notice.reason
    assert "source polymorph is unknown" not in notice.reason


@pytest.mark.parametrize(
    (
        "formula",
        "temperature_K",
        "default_solid_table",
        "selected_solid_table",
        "liquid_table",
    ),
    (
        (
            "Al2O3",
            Decimal("2400"),
            "Al-096",
            "Al-096",
            "Al-100",
        ),
        (
            "Al2O3",
            Decimal("2500"),
            "Al-096",
            "Al-098",
            "Al-100",
        ),
        (
            "SiO2",
            Decimal("2000"),
            "O-035",
            "O-035",
            "O-038",
        ),
    ),
)
def test_inferred_solid_activity_above_crossing_is_converted_with_selected_pair(
    formula: str,
    temperature_K: Decimal,
    default_solid_table: str,
    selected_solid_table: str,
    liquid_table: str,
) -> None:
    """Above the crossing the printed activity stays, on the selected pair.

    b150r converted these unnamed solids numerically (activities
    0.3583233854709349838426386125, 0.4337601535097755115490675312 and
    0.3004513633937164890006667638, with engine residuals of those
    converted values). c1ec62344 stopped that shift: liquid is the natural
    reference above the JANAF crossing, so the activity pin is the printed
    0.3. The selected pair is unchanged and is now on the domain notice.
    """
    from simulator.battery.generators.janaf import janaf_fusion_energy
    from simulator.reference_data.janaf import _janaf_fusion_energy_for_pair
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = _without_activity_reference_polymorph(
        F.activity_identity(
            formula=formula,
            T_K=temperature_K,
            endmember_phase=Phase.CR,
            component_basis=formula,
        )
    )
    reference = F.observation(
        f"inferred-{formula}-activity-at-{temperature_K}-K",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-inferred-solid-reference",
    )

    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    domain_notice = next(
        notice
        for notice in comparison.notices
        if notice.kind is NoticeKind.OUT_OF_GAMMA_DOMAIN
    )

    assert temperature_K > janaf_fusion_energy(formula, temperature_K).crossing_K
    assert janaf_fusion_energy(formula, temperature_K).crystal_table == (
        default_solid_table
    )
    assert comparison.value.point == reference.value.point
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.L
    selected_fusion = _janaf_fusion_energy_for_pair(
        formula, selected_solid_table, liquid_table, temperature_K
    )
    expected_reason = (
        f"solid reference recorded at T={temperature_K} K; "
        "no numeric reference-state conversion applied"
    )
    expected_band = selected_fusion.band_diagnostic
    assert domain_notice.reason == expected_reason
    assert domain_notice.band == expected_band
    assert not any(
        notice.reason.startswith("reference_converted_via_fusion;")
        for notice in comparison.notices
    )


def test_above_crossing_notice_includes_selected_pair_melting_band() -> None:
    from simulator.battery.score import fusion_comparison_reference

    temperature = Decimal("1995")
    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        ),
        "cristobalite_high",
    )
    reference = F.observation(
        "explicit-high-cristobalite-above-crossing",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-high-cristobalite-reference",
    )

    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    domain_notice = next(
        notice
        for notice in comparison.notices
        if notice.kind is NoticeKind.OUT_OF_GAMMA_DOMAIN
    )

    assert comparison.value.point == reference.value.point
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.L
    assert domain_notice.reason == (
        "solid reference recorded at T=1995 K; no numeric reference-state "
        "conversion applied"
    )
    assert domain_notice.band == (
        "JANAF fusion crossing 1994.469026548672566371681416 K; "
        "JANAF_minus_accepted_Tm=-1.530973451327433628318584 K; "
        "accepted_Tm_band=[1991,2001] K; band_relation=inside; "
        "liquid_status=natural; liquid_standard_certification=outside; "
        "certified_band_K=[1996,4500.0]; "
        "mismatch_interpretation=JANAF table crossing is within the printed "
        "accepted melting-point band; tables=O-035/O-038"
    )


def test_sio2_fusion_band_and_crossing_reach_every_notice_return_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.generators.janaf import (
        JANAFFusionPolymorphUnavailable,
        _FUSION_TABLES,
        _janaf_stable_crystal_set,
        janaf_fusion_energy,
        janaf_solid_stability_transitions,
    )
    from simulator.battery.score import (
        REFERENCE_POLYMORPH_NEAR_TRANSITION_REASON,
        REFERENCE_POLYMORPH_INFERRED_REASON,
        REFERENCE_SOLID_INFERRED_REASON,
        fusion_comparison_reference,
    )
    from simulator.reference_data.janaf import (
        _janaf_fusion_energy_for_pair,
    )

    experiment = F.kems_experiment()

    # JANAF O-038 prints high-cristobalite 1996 +/- 5 K, deriving [1991,2001]
    # K; O-037 p. 37 / folio 1753 prints quartz 1696 +/- 50 K, deriving
    # [1646,1746] K. Each notice must surface the selected pair's owner verdict.

    def make_reference(
        observation_id: str,
        temperature: Decimal,
        polymorph: str | None,
        *,
        phase: Phase = Phase.CR,
        composition: Composition | None = None,
    ):
        identity = _with_activity_reference_polymorph(
            F.activity_identity(
                formula="SiO2",
                T_K=temperature,
                endmember_phase=phase,
                component_basis="SiO2",
                composition=composition,
            ),
            polymorph,
        )
        return F.observation(
            observation_id,
            experiment.experiment_id,
            identity,
            Decimal("0.3"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="synthetic-silica-fusion-band",
        )

    def assert_pair_band(notice, fusion) -> None:
        content = f"{notice.reason}; {notice.band or ''}"
        accepted_band = fusion.accepted_band_K
        assert accepted_band is not None
        low, high = accepted_band
        assert str(fusion.crossing_K) in content
        assert f"accepted_Tm_band=[{low},{high}] K" in content
        assert f"band_relation={fusion.band_relation}" in content
        assert f"liquid_status={fusion.liquid_status}" in content
        assert f"tables={fusion.table_pair[0]}/{fusion.table_pair[1]}" in content

    # Regular conversion result, the explicit high-cristobalite natural-liquid
    # early return, and the omitted-polymorph refusal are distinct return paths.
    regular_temperature = Decimal("1900")
    regular_reference = make_reference(
        "silica-regular-conversion-band-path",
        regular_temperature,
        "cristobalite_high",
    )
    regular_result = fusion_comparison_reference(
        regular_reference, engine=Engine.OPENIMCC
    )
    regular_notice = next(
        notice
        for notice in regular_result.notices
        if notice.reason.startswith("reference_converted_via_fusion;")
    )
    assert_pair_band(
        regular_notice,
        janaf_fusion_energy("SiO2", regular_temperature),
    )
    assert "band_relation=inside" in regular_notice.band

    natural_temperature = Decimal("1995")
    natural_reference = make_reference(
        "silica-natural-liquid-band-path",
        natural_temperature,
        "cristobalite_high",
    )
    natural_result = fusion_comparison_reference(
        natural_reference, engine=Engine.OPENIMCC
    )
    natural_notice = next(
        notice
        for notice in natural_result.notices
        if notice.kind is NoticeKind.OUT_OF_GAMMA_DOMAIN
    )
    assert_pair_band(
        natural_notice,
        janaf_fusion_energy("SiO2", natural_temperature),
    )
    assert "band_relation=inside" in natural_notice.band

    omitted_temperature = Decimal("2000")
    omitted_composition = Composition(
        basis="ordered_complete_mole_inventory",
        components=(("SiO2", Decimal("0.5")), ("Al2O3", Decimal("0.5"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    omitted_reference = make_reference(
        "silica-omitted-polymorph-band-path",
        omitted_temperature,
        None,
        composition=omitted_composition,
    )
    omitted_result = fusion_comparison_reference(
        omitted_reference, engine=Engine.OPENIMCC
    )
    omitted_notice = next(
        notice
        for notice in omitted_result.notices
        if notice.reason == "printed_solid_reference_above_melting"
    )
    assert_pair_band(
        omitted_notice,
        janaf_fusion_energy("SiO2", omitted_temperature),
    )

    near_transition = janaf_solid_stability_transitions("SiO2")[0]
    near_temperature = near_transition.temperature_K
    near_reference = make_reference(
        "silica-near-transition-band-path",
        near_temperature,
        None,
        composition=omitted_composition,
    )
    near_result = fusion_comparison_reference(
        near_reference, engine=Engine.OPENIMCC
    )
    near_notice = next(
        notice
        for notice in near_result.notices
        if notice.reason == REFERENCE_POLYMORPH_NEAR_TRANSITION_REASON
    )
    assert_pair_band(
        near_notice,
        janaf_fusion_energy("SiO2", near_temperature),
    )

    def missing_transitions(_formula: str):
        raise JANAFFusionPolymorphUnavailable("synthetic transition gap")

    from simulator.battery.generators import janaf as janaf_generator

    missing_transition_temperature = Decimal("1500")
    missing_transition_reference = replace(
        omitted_reference,
        identity=replace(
            omitted_reference.identity,
            temperature_K=State.of(missing_transition_temperature),
        ),
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            janaf_generator,
            "janaf_solid_stability_transitions",
            missing_transitions,
        )
        missing_transition_result = fusion_comparison_reference(
            missing_transition_reference, engine=Engine.OPENIMCC
        )
    missing_transition_notice = next(
        notice
        for notice in missing_transition_result.notices
        if notice.reason.startswith("fusion conversion missing input for SiO2:")
    )
    selected_missing_transition_solid = _janaf_stable_crystal_set(
        "SiO2", missing_transition_temperature
    ).selected
    missing_transition_fusion = _janaf_fusion_energy_for_pair(
        "SiO2",
        selected_missing_transition_solid.table_id,
        _FUSION_TABLES["SiO2"][1],
        missing_transition_temperature,
    )
    assert_pair_band(missing_transition_notice, missing_transition_fusion)

    # An unnamed stable solid returns an inferred-polymorph notice. If its
    # omission reason also says the solid itself was secondary evidence, the
    # second notice must carry the same selected-pair crossing and band.
    inferred_temperature = Decimal("1500")
    inferred_reference = make_reference(
        "silica-inferred-polymorph-band-path",
        inferred_temperature,
        None,
        composition=omitted_composition,
    )
    inferred_state = inferred_reference.identity.reference_state.value
    inferred_identity = replace(
        inferred_reference.identity,
        reference_state=State.of(
            replace(
                inferred_state,
                endmember=replace(
                    inferred_state.endmember,
                    polymorph=State.unknown(
                        "secondary evidence says the solid itself was inferred"
                    ),
                ),
            )
        ),
    )
    inferred_reference = replace(inferred_reference, identity=inferred_identity)
    inferred_result = fusion_comparison_reference(
        inferred_reference, engine=Engine.OPENIMCC
    )
    inferred_notices = [
        notice
        for notice in inferred_result.notices
        if notice.reason.startswith(f"{REFERENCE_POLYMORPH_INFERRED_REASON}:")
        or notice.reason == REFERENCE_SOLID_INFERRED_REASON
    ]
    assert len(inferred_notices) == 2
    selected_solid = _janaf_stable_crystal_set(
        "SiO2", inferred_temperature
    ).selected
    _default_solid_table, inferred_liquid_table = _FUSION_TABLES["SiO2"]
    inferred_fusion = _janaf_fusion_energy_for_pair(
        "SiO2",
        selected_solid.table_id,
        inferred_liquid_table,
        inferred_temperature,
    )
    assert inferred_fusion.accepted_band_K is not None
    inferred_band_low, inferred_band_high = inferred_fusion.accepted_band_K
    for inferred_notice in inferred_notices:
        content = f"{inferred_notice.reason}; {inferred_notice.band or ''}"
        assert str(inferred_fusion.crossing_K) in content
        assert (
            f"accepted_Tm_band=[{inferred_band_low},{inferred_band_high}] K"
            in content
        )
        assert f"band_relation={inferred_fusion.band_relation}" in content
        assert f"liquid_status={inferred_fusion.liquid_status}" in content
        assert (
            "tables="
            f"{inferred_fusion.crystal_table}/"
            f"{inferred_fusion.liquid_table}"
        ) in content

    # A MAGEMin liquid reference is first moved onto quartz, then back to the
    # liquid-standard pair; its notice uses the quartz-II [1646,1746] K band.
    quartz_temperature = Decimal("1700")
    magemin_input = make_reference(
        "silica-magemin-to-liquid-band-path",
        quartz_temperature,
        None,
        phase=Phase.L,
    )
    magemin_basis = fusion_comparison_reference(
        magemin_input, engine=Engine.MAGEMIN
    )
    magemin_notice = next(
        notice
        for notice in magemin_basis.notices
        if notice.reason.startswith("MAGEMin native solid-reference conversion;")
    )
    quartz_fusion = _janaf_fusion_energy_for_pair(
        "SiO2", "O-037", "O-038", quartz_temperature
    )
    # O-037/O-038 rows give dG_fus=+0.409 kJ/mol at 1600 K
    # (-626.146 - -626.555) and -0.018 kJ/mol at 1700 K
    # (-609.059 - -609.041). Linear interpolation gives the full crossing;
    # subtract O-038's printed 1696.000 K "II <--> LIQUID" marker for offset.
    import simulator.reference_data.janaf as janaf_owner

    quartz_solid_rows, _ = janaf_owner._fusion_table_points("O-037")
    quartz_liquid_rows, _ = janaf_owner._fusion_table_points("O-038")
    quartz_solid_g = dict(quartz_solid_rows)
    quartz_liquid_g = dict(quartz_liquid_rows)
    d_g_1600 = quartz_liquid_g[Decimal("1600")] - quartz_solid_g[Decimal("1600")]
    d_g_1700 = quartz_liquid_g[Decimal("1700")] - quartz_solid_g[Decimal("1700")]
    row_derived_crossing = (
        Decimal("1600")
        + d_g_1600 * Decimal("100") / (d_g_1600 - d_g_1700)
    )
    row_derived_offset = row_derived_crossing - Decimal("1696")
    assert quartz_fusion.crossing_K == row_derived_crossing
    assert quartz_fusion.accepted_melting_temperature_K == Decimal("1696")
    assert quartz_fusion.offset_from_nominal_K == row_derived_offset
    assert_pair_band(magemin_notice, quartz_fusion)
    magemin_content = f"{magemin_notice.reason}; {magemin_notice.band or ''}"
    assert f"JANAF_minus_accepted_Tm={row_derived_offset} K" in magemin_content
    assert quartz_fusion.uncertainty_diagnostic in magemin_content
    liquid_basis = fusion_comparison_reference(
        magemin_basis, engine=Engine.OPENIMCC
    )
    quartz_notice = next(
        notice
        for notice in liquid_basis.notices
        if notice.kind is NoticeKind.OUT_OF_GAMMA_DOMAIN
    )
    assert_pair_band(quartz_notice, quartz_fusion)
    quartz_content = f"{quartz_notice.reason}; {quartz_notice.band or ''}"
    assert f"JANAF_minus_accepted_Tm={row_derived_offset} K" in quartz_content


def test_natural_liquid_notice_uses_the_owner_verdict_for_mismatch_wording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.reference_data.janaf as janaf_owner
    from simulator.battery.score import fusion_comparison_reference

    temperature = Decimal("2003")
    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        ),
        "cristobalite_high",
    )
    reference = F.observation(
        "silica-natural-liquid-outside-tm-band",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-silica-outside-band",
    )
    original_resolver = janaf_owner._janaf_fusion_energy_for_pair

    def crossing_above_band(oxide, solid_table, liquid_table, at_K):
        fusion = original_resolver(oxide, solid_table, liquid_table, at_K)
        if (solid_table, liquid_table) == ("O-035", "O-038"):
            return replace(fusion, melting_temperature_K=Decimal("2002"))
        return fusion

    monkeypatch.setattr(
        janaf_owner, "_janaf_fusion_energy_for_pair", crossing_above_band
    )
    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    notice = next(
        item
        for item in comparison.notices
        if item.kind is NoticeKind.OUT_OF_GAMMA_DOMAIN
    )

    assert "JANAF_from_accepted_Tm_band=1 K" in notice.band
    assert "natural-liquid reference" in notice.band
    assert "liquid_status=natural" in notice.band
    assert "liquid_status=metastable" not in notice.band


def test_fusion_verdict_mutation_reaches_every_shared_consumer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.generators.janaf as janaf_generator
    import simulator.reference_data.janaf as janaf_owner
    from simulator.battery.compilation_tier import predict_thermo_attempt
    from simulator.battery.score import (
        compile_residual,
        fusion_comparison_reference,
    )
    from simulator.mre_ladder import mre_decomposition_voltage_reference

    temperature = Decimal("1500")
    experiment = F.kems_experiment()
    uncertainty = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        verbatim="±0.10 dex",
        locator=F.loc(page=4, table="2"),
        value=Decimal("0.10"),
        basis="dex",
    )

    def make_reference(observation_id: str, phase: Phase, polymorph: str | None):
        identity = _with_activity_reference_polymorph(
            F.activity_identity(
                formula="SiO2",
                T_K=temperature,
                endmember_phase=phase,
                component_basis="SiO2",
            ),
            polymorph,
        )
        return replace(
            F.observation(
                observation_id,
                experiment.experiment_id,
                identity,
                Decimal("0.3"),
                evidence=EvidenceClass.MEASURED_DIRECT,
                source_id="synthetic-fusion-verdict-mutation",
            ),
            uncertainty=uncertainty,
        )

    regular_reference = make_reference(
        "fusion-verdict-regular", Phase.CR, "quartz"
    )
    magemin_reference = make_reference(
        "fusion-verdict-magemin", Phase.L, None
    )
    context = _context(
        F.work(), experiment, magemin_reference, review="reviewed"
    )
    entropy_identity = F.oxide_identity(
        "SiO2",
        Phase.CR,
        T_K=temperature,
        per=PerBasis.MOL_SPECIES,
        polymorph=Polymorph.QUARTZ.value,
    )
    entropy_identity = replace(
        entropy_identity,
        quantity=Quantity.ENTROPY_OF_FUSION,
        per=State.not_applicable("not a fusion basis"),
        standard_pressure_Pa=State.not_applicable(
            "not a pressure-dependent property"
        ),
        reaction=State.not_applicable("not a formation quantity"),
        formation_elements=State.not_applicable("not a formation quantity"),
        subtype=State.of("solid_to_liquid"),
    )
    entropy_observation = F.observation(
        "fusion-verdict-compilation-tier",
        F.tabulation_experiment().experiment_id,
        entropy_identity,
        Decimal("24"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )

    def outputs():
        regular = fusion_comparison_reference(
            regular_reference, engine=Engine.OPENIMCC
        )
        regular_notice = next(
            notice
            for notice in regular.notices
            if notice.reason.startswith("reference_converted_via_fusion;")
        )
        magemin = fusion_comparison_reference(
            magemin_reference, engine=Engine.MAGEMIN
        )
        magemin_notice = next(
            notice
            for notice in magemin.notices
            if notice.reason.startswith(
                "MAGEMin native solid-reference conversion;"
            )
        )
        prediction = replace(
            _predict(magemin.value.point, magemin.identity),
            engine=Engine.MAGEMIN,
            channel="magemin",
        )
        residual, _candidate = compile_residual(
            magemin_reference,
            Engine.MAGEMIN,
            context=context,
            prediction=prediction,
        )
        entropy_result = janaf_generator._janaf_fusion_entropy_with_crossing_reason(
            "SiO2", temperature, Polymorph.QUARTZ
        )
        tier_attempt = predict_thermo_attempt(
            Engine.INTERNAL_ANALYTICAL, entropy_observation
        )
        tier_notice = next(
            notice
            for notice in tier_attempt.notices
            if notice.reason == "janaf_fusion_transition_off_equilibrium"
        )
        mre = mre_decomposition_voltage_reference(
            "SiO2", temperature_K=1473.15
        )
        assert mre is not None
        return (
            regular_notice,
            magemin_notice,
            residual,
            entropy_result,
            tier_notice,
            mre,
        )

    baseline = outputs()
    original_pair_resolver = janaf_owner._janaf_fusion_energy_for_pair

    def wider_band_and_sigma(oxide, solid_table, liquid_table, at_K):
        verdict = original_pair_resolver(
            oxide, solid_table, liquid_table, at_K
        )
        if (solid_table, liquid_table) == ("O-037", "O-038"):
            return replace(
                verdict,
                accepted_melting_temperature_uncertainty_K=Decimal("100"),
                sigma_delta_g_fus_kJ_per_mol=Decimal("2"),
            )
        return verdict

    monkeypatch.setattr(
        janaf_owner, "_janaf_fusion_energy_for_pair", wider_band_and_sigma
    )
    changed = outputs()

    changed_band = "accepted_Tm_band=[1596,1796] K"
    assert changed_band in changed[0].band
    assert changed_band in changed[1].band
    assert "dG_fus_sigma=2 kJ/mol" in changed[0].band
    assert "dG_fus_sigma=2 kJ/mol" in changed[1].band
    assert baseline[0].band != changed[0].band
    assert baseline[1].band != changed[1].band

    assert baseline[2].numeric is not None
    assert baseline[2].numeric.decision_band is not None
    assert changed[2].numeric is not None
    assert changed[2].numeric.decision_band is not None
    assert (
        changed[2].numeric.decision_band.value
        > baseline[2].numeric.decision_band.value
    )

    baseline_entropy_verdict = baseline[3][1]
    changed_entropy_verdict = changed[3][1]
    assert baseline_entropy_verdict is not None
    assert changed_entropy_verdict is not None
    assert baseline_entropy_verdict.band_diagnostic != (
        changed_entropy_verdict.band_diagnostic
    )
    assert changed_band in changed[4].band
    assert "dG_fus_sigma=2 kJ/mol" in changed[4].band
    assert changed_band in changed[5].status
    assert "dG_fus_sigma=2 kJ/mol" in changed[5].status
    for diagnostic in (
        changed[1].band,
        changed[4].band,
        changed[5].status,
    ):
        assert "liquid_status=metastable" in diagnostic
        assert "liquid_standard_certification=outside" in diagnostic
        assert "certified_band_K=[1696,4500.0]" in diagnostic
        assert "mismatch_interpretation=" in diagnostic


def test_unknown_polymorph_with_multiple_solid_tables_uses_lowest_janaf_gibbs() -> None:
    import json

    from simulator.battery.generators.janaf import (
        _fusion_table_points,
        _interpolate_formation_gibbs,
    )
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = _without_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=Decimal("1823"),
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        )
    )
    reference = F.observation(
        "silica-unknown-polymorph-with-multiple-solid-tables",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-ambiguous-solid-reference",
    )

    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    inference = next(
        item
        for item in comparison.notices
        if item.reason.startswith("reference_polymorph_inferred_from_stability: ")
    )
    detail = json.loads(inference.reason.split(": ", 1)[1])
    table_gibbs = {}
    for table_id in ("O-035", "O-037"):
        points, _sha = _fusion_table_points(table_id)
        table_gibbs[table_id] = _interpolate_formation_gibbs(
            points, Decimal("1823")
        )

    assert detail["chosen_table"] == min(table_gibbs, key=table_gibbs.get)
    assert detail["chosen_polymorph"] == "cristobalite_high"
    assert detail["alternatives"] == [{"polymorph": "quartz", "table": "O-037"}]
    assert detail["maximum_alternative"] == {
        "polymorph": "quartz",
        "table": "O-037",
    }
    assert Decimal(detail["bound_dex"]) == Decimal("0.03871558648583859430554675770")
    assert detail["bound_exceeds_row_band"] is None
    assert comparison.value.point != reference.value.point
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.L


def test_unknown_polymorph_activity_conversion_has_numeric_golden_pin() -> None:
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = _without_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=Decimal("1823"),
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        )
    )
    reference = F.observation(
        "silica-unknown-polymorph-activity-golden",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-ambiguous-solid-reference",
    )

    comparison = fusion_comparison_reference(reference)

    assert comparison.value.point == Decimal("0.2859156906189812475869526078")
    assert float(comparison.value.point).hex() == "0x1.24c715327cb38p-2"


def test_unknown_alumina_activity_notice_lists_all_dictionary_crystals() -> None:
    import json

    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = _without_activity_reference_polymorph(
        F.activity_identity(
            formula="Al2O3",
            T_K=Decimal("1800"),
            endmember_phase=Phase.CR,
            component_basis="Al2O3",
        )
    )
    reference = F.observation(
        "alumina-unknown-polymorph-activity",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-ambiguous-solid-reference",
    )

    comparison = fusion_comparison_reference(reference)
    notice = next(
        item
        for item in comparison.notices
        if item.reason.startswith("reference_polymorph_inferred_from_stability: ")
    )
    detail = json.loads(notice.reason.split(": ", 1)[1])

    assert detail["chosen_table"] == "Al-096"
    assert {item["table"] for item in detail["alternatives"]} == {
        "Al-097",
        "Al-098",
        "Al-099",
    }


def test_stability_bound_is_reported_against_the_row_band_without_refusing() -> None:
    import json

    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = _without_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=Decimal("1823"),
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        )
    )
    reference = F.observation(
        "silica-inference-bound-exceeds-row-band",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-solid-reference-with-band",
    )
    reference = replace(
        reference,
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="0.01 dex",
            value=Decimal("0.01"),
            basis="log10_dex",
        ),
    )

    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    inference = next(
        item
        for item in comparison.notices
        if item.reason.startswith("reference_polymorph_inferred_from_stability: ")
    )
    detail = json.loads(inference.reason.split(": ", 1)[1])

    assert Decimal(detail["bound_dex"]) > Decimal("0.01")
    assert detail["row_decision_band_dex"] == "0.01"
    assert detail["row_decision_band_refusal"] is None
    assert any(
        item.reason == "confidence_level_not_stated"
        for item in comparison.notices
    )

    unmapped = replace(
        reference,
        observation_id="silica-inference-bound-unmapped-unit",
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="1 furlong",
            value=Decimal("1"),
            basis="furlong",
        ),
        notices=(),
    )
    refused_comparison = fusion_comparison_reference(
        unmapped, engine=Engine.OPENIMCC
    )
    refused_inference = next(
        item
        for item in refused_comparison.notices
        if item.reason.startswith("reference_polymorph_inferred_from_stability: ")
    )
    refused_detail = json.loads(refused_inference.reason.split(": ", 1)[1])
    assert refused_detail["row_decision_band_dex"] is None
    assert refused_detail["row_decision_band_refusal"]["reason"] == (
        "printed_uncertainty_unit_unmapped"
    )
    assert detail["bound_exceeds_row_band"] is True
    assert comparison.value.point != reference.value.point


def test_single_table_cao_conversion_keeps_value_and_reports_printed_band() -> None:
    from simulator.reference_data.janaf import janaf_fusion_energy
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = _without_activity_reference_polymorph(
        F.activity_identity(
            formula="CaO",
            T_K=Decimal("1873"),
            endmember_phase=Phase.CR,
            component_basis="CaO",
        )
    )
    reference = F.observation(
        "single-table-cao-reference",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-cao-reference",
    )

    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    temperature = Decimal("1873")
    fusion = janaf_fusion_energy("CaO", temperature)
    # Ca-027/Ca-028 give G_s=-440.375+0.73*19.379=-426.22833 and
    # G_l=-406.017+0.73*16.969=-393.62963 kJ/mol at 1873 K, so
    # ΔG_fus=32.59870 kJ/mol. The exact activity and offset below are the
    # pre-refactor numeric golden from this same Ca-027/Ca-028 conversion.

    assert fusion.table_pair == ("Ca-027", "Ca-028")
    assert fusion.accepted_band_K == (Decimal("3150"), Decimal("3250"))
    assert fusion.band_relation == "inside"
    # Numeric golden carried forward from the pre-refactor exact CaO pin.
    assert comparison.value.point == Decimal("0.03698396471321415622463886555")
    assert len(comparison.notices) == 1
    conversion_notice = comparison.notices[0]
    assert conversion_notice.reason == (
        "reference_converted_via_fusion; reference-state conversion (not model error); "
        "oxide=CaO; source_activity_solid=0.3; "
        "converted_activity_liquid=0.03698396471321415622463886555; "
        "offset_dex=+0.9091077886543268821557037928; "
        "DeltaG_fus=32.59870 kJ/mol; T=1873 K; "
        "distance_below_JANAF_Tm=1327.0 K; "
        "source_sha256=b6a05e07aa1156d58ec9fa701a4c3e338dbbde38c0c6c16660a23c57aac7563d/"
        "44546e962fd516f7e9cf035429593916440008b7f81c06b5915da86b1203d072"
    )
    assert conversion_notice.band == (
        "JANAF fusion crossing 3200.0 K; JANAF_minus_accepted_Tm=0.0 K; "
        "accepted_Tm_band=[3150,3250] K; band_relation=inside; "
        "liquid_status=metastable; liquid_standard_certification=outside; "
        "certified_band_K=[3200.0,4500.0]; "
        "mismatch_interpretation=JANAF table crossing is within the printed "
        "accepted melting-point band; tables=Ca-027/Ca-028; "
        "dfusH=79.5 kJ/mol; dfusH_band=unbanded; "
        "dS_fus=dfusH/T_fus=24.84375 J/(mol K); "
        "dS_fus_band=[24.46153846153846153846153846,25.23809523809523809523809524] "
        "J/(mol K); complete=False; dG_fus(T=1873)=32.96765625 kJ/mol; "
        "dG_fus_band(T=1873)=[32.22904761904761904761904762,33.68353846153846153846153846] "
        "kJ/mol; complete=False"
    )


def test_fusion_residual_uses_only_the_verdict_actually_applied() -> None:
    from simulator.battery.score import fusion_comparison_reference

    uncertainty = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        verbatim="±0.10 dex",
        locator=F.loc(page=4, table="2"),
        value=Decimal("0.10"),
        basis="dex",
    )

    def make_reference(
        observation_id: str,
        formula: str,
        temperature: Decimal,
        polymorph: str | None,
        *,
        phase: Phase = Phase.CR,
    ):
        experiment = F.kems_experiment()
        identity = _with_activity_reference_polymorph(
            F.activity_identity(
                formula=formula,
                T_K=temperature,
                endmember_phase=phase,
                component_basis=formula,
            ),
            polymorph,
        )
        return replace(
            F.observation(
                observation_id,
                experiment.experiment_id,
                identity,
                Decimal("0.3"),
                evidence=EvidenceClass.MEASURED_DIRECT,
                source_id=observation_id,
            ),
            uncertainty=uncertainty,
        ), experiment

    # O-035/O-038 at 1995 K is already on the natural-liquid branch. The
    # conversion returns the unchanged value and no applied fusion verdict,
    # so this residual keeps the row's printed band without inventing a
    # conversion-uncertainty refusal.
    natural_reference, natural_experiment = make_reference(
        "fusion-residual-natural-high-cristobalite",
        "SiO2",
        Decimal("1995"),
        "cristobalite_high",
    )
    natural_conversion = fusion_comparison_reference(
        natural_reference, engine=Engine.INTERNAL_ANALYTICAL
    )
    natural_residual, _ = compile_residual(
        natural_reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(
            F.work(), natural_experiment, natural_reference, review="reviewed"
        ),
        prediction=_predict(
            natural_conversion.value.point, natural_conversion.identity
        ),
    )
    assert natural_conversion.value.point == natural_reference.value.point
    assert natural_residual.numeric is not None
    assert natural_residual.numeric.decision_band is not None
    assert natural_residual.refusal is None
    assert not any(
        notice.reason == "conversion_uncertainty_unprinted"
        for notice in natural_residual.notices
    )

    # With no polymorph axis, CaO's one eligible crystal table still produces
    # a real numeric fusion conversion. Its unprinted JANAF uncertainty must
    # therefore reach the residual as a typed no-band refusal.
    unset_reference, unset_experiment = make_reference(
        "fusion-residual-unset-polymorph",
        "CaO",
        Decimal("1873"),
        None,
    )
    unset_identity = _without_activity_reference_polymorph(
        unset_reference.identity
    )
    unset_reference = replace(unset_reference, identity=unset_identity)
    unset_conversion = fusion_comparison_reference(
        unset_reference, engine=Engine.INTERNAL_ANALYTICAL
    )
    unset_residual, _ = compile_residual(
        unset_reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(
            F.work(), unset_experiment, unset_reference, review="reviewed"
        ),
        prediction=_predict(unset_conversion.value.point, unset_conversion.identity),
    )
    assert unset_conversion.value.point != unset_reference.value.point
    assert unset_residual.numeric is not None
    assert unset_residual.numeric.decision_band is None
    assert unset_residual.refusal is not None
    assert unset_residual.refusal.detail["reason"] == (
        "conversion_uncertainty_unprinted"
    )

    # MAGEMin infers the omitted MgO crystal as periclase, its native target.
    # The source and target pair cancel exactly, so the number is unchanged and
    # no fusion verdict was applied to this residual.
    magemin_reference, magemin_experiment = make_reference(
        "fusion-residual-mgo-inferred-target",
        "MgO",
        Decimal("1873"),
        None,
    )
    magemin_reference = replace(
        magemin_reference,
        identity=_without_activity_reference_polymorph(
            magemin_reference.identity
        ),
    )
    magemin_conversion = fusion_comparison_reference(
        magemin_reference, engine=Engine.MAGEMIN
    )
    magemin_prediction = replace(
        _predict(magemin_conversion.value.point, magemin_conversion.identity),
        engine=Engine.MAGEMIN,
        channel="magemin",
    )
    magemin_residual, _ = compile_residual(
        magemin_reference,
        Engine.MAGEMIN,
        context=_context(
            F.work(), magemin_experiment, magemin_reference, review="reviewed"
        ),
        prediction=magemin_prediction,
    )
    assert magemin_conversion.value.point == magemin_reference.value.point
    assert magemin_residual.numeric is not None
    assert magemin_residual.numeric.decision_band is not None
    assert magemin_residual.refusal is None


def test_magemin_crystal_conversion_residual_uses_both_pair_uncertainties() -> None:
    from simulator.battery.score import (
        _fusion_comparison_reference_with_verdict,
        compile_residual,
    )

    temperature = Decimal("1823")
    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        ),
        "cristobalite_high",
    )
    uncertainty = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        verbatim="±0.10 dex",
        locator=F.loc(page=4, table="2"),
        value=Decimal("0.10"),
        basis="dex",
    )
    reference = replace(
        F.observation(
            "magemin-silica-crystal-reference-conversion-1823-K",
            experiment.experiment_id,
            identity,
            Decimal("0.3"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="synthetic-high-cristobalite-reference",
        ),
        uncertainty=uncertainty,
    )

    converted, applied_uncertainty = _fusion_comparison_reference_with_verdict(
        reference, engine=Engine.MAGEMIN
    )
    conversion_notice = next(
        notice
        for notice in converted.notices
        if notice.reason.startswith("MAGEMin native solid-reference conversion;")
    )
    assert conversion_notice.band is not None
    target_detail, source_detail = conversion_notice.band.split("; source_pair=", 1)
    assert target_detail.startswith(
        "JANAF reference cristobalite_high to quartz; target_pair="
    )
    assert "tables=O-037/O-038" in target_detail
    assert "dG_fus_sigma=" in target_detail
    assert "tables=O-035/O-038" in source_detail
    assert "dG_fus_sigma=" not in source_detail

    prediction = replace(
        _predict(converted.value.point, converted.identity),
        engine=Engine.MAGEMIN,
        channel="magemin",
    )
    residual, _candidate = compile_residual(
        reference,
        Engine.MAGEMIN,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        prediction=prediction,
    )
    assert residual.numeric is not None
    assert residual.numeric.decision_band is None
    assert residual.refusal is not None
    assert residual.refusal.detail["reason"] == (
        "conversion_uncertainty_partially_unprinted"
    )
    uncertainty_flag = next(
        notice
        for notice in residual.notices
        if notice.reason == "conversion_uncertainty_partially_unprinted"
    )
    assert uncertainty_flag.kind is NoticeKind.INPUT_OMITTED
    assert uncertainty_flag.band == (
        '{"printed_table_pairs": [["O-037", "O-038"]], '
        '"reason": "conversion_uncertainty_partially_unprinted", '
        '"unprinted_table_pairs": [["O-035", "O-038"]]}'
    )
    assert applied_uncertainty is not None
    assert tuple(
        component.table_pair for component in applied_uncertainty.components
    ) == (
        ("O-035", "O-038"),
        ("O-037", "O-038"),
    )
    assert tuple(
        component.role for component in applied_uncertainty.components
    ) == ("source", "target")
    assert applied_uncertainty.combination == "unavailable"
    assert applied_uncertainty.flags[0].reason == (
        "conversion_uncertainty_partially_unprinted"
    )


def test_magemin_two_printed_pair_sigmas_pin_residual_band(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery import score as score_module
    import simulator.reference_data.janaf as janaf_owner

    temperature = Decimal("1823")
    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        ),
        "cristobalite_high",
    )
    reference = replace(
        F.observation(
            "magemin-silica-two-pair-sigmas-1823-K",
            experiment.experiment_id,
            identity,
            Decimal("0.3"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="synthetic-high-cristobalite-reference",
        ),
        uncertainty=Uncertainty(
            kind=UncertaintyKind.PRINTED,
            verbatim="±0.10 dex",
            locator=F.loc(page=4, table="2"),
            value=Decimal("0.10"),
            basis="dex",
        ),
    )
    resolve_energy = janaf_owner._janaf_fusion_energy_for_pair

    def resolve_with_source_sigma(oxide, solid_table, liquid_table, temperature_K):
        energy = resolve_energy(oxide, solid_table, liquid_table, temperature_K)
        if (solid_table, liquid_table) == ("O-035", "O-038"):
            return replace(
                energy,
                sigma_delta_g_fus_kJ_per_mol=Decimal("0.5"),
                uncertainty_locator=(
                    4,
                    None,
                    "10",
                    "Synthetic printed source-pair uncertainty for this contract test.",
                ),
            )
        return energy

    monkeypatch.setattr(
        janaf_owner,
        "_janaf_fusion_energy_for_pair",
        resolve_with_source_sigma,
    )
    converted = score_module.fusion_comparison_reference(
        reference, engine=Engine.MAGEMIN
    )
    prediction = replace(
        _predict(converted.value.point, converted.identity),
        engine=Engine.MAGEMIN,
        channel="magemin",
    )
    residual, _candidate = score_module.compile_residual(
        reference,
        Engine.MAGEMIN,
        context=_context(F.work(), experiment, reference, review="reviewed"),
        prediction=prediction,
    )

    assert residual.numeric is not None
    assert residual.numeric.decision_band is not None
    assert residual.numeric.decision_band.band_basis == "fusion_combined_row_printed"
    assert residual.numeric.decision_band.value == Decimal(
        "0.1980261244948086299182499001"
    ), (
        residual.numeric.decision_band.value
    )

    combine_pairs = janaf_owner._fusion_conversion_uncertainty_for_pairs

    def combine_without_source(pairs):
        return combine_pairs(pairs[-1:])

    with monkeypatch.context() as mutation:
        mutation.setattr(
            janaf_owner,
            "_fusion_conversion_uncertainty_for_pairs",
            combine_without_source,
        )
        mutated_residual, _candidate = score_module.compile_residual(
            reference,
            Engine.MAGEMIN,
            context=_context(F.work(), experiment, reference, review="reviewed"),
            prediction=prediction,
        )
        assert mutated_residual.numeric is not None
        assert mutated_residual.numeric.decision_band is not None
        with pytest.raises(AssertionError):
            assert mutated_residual.numeric.decision_band.value == Decimal(
                "0.1980261244948086299182499001"
            )


def test_magemin_noop_crystal_conversion_emits_no_fusion_notice() -> None:
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="MgO",
            T_K=Decimal("1873"),
            endmember_phase=Phase.CR,
            component_basis="MgO",
        ),
        "periclase",
    )
    reference = F.observation(
        "magemin-mgo-inferred-periclase-noop",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-mgo-reference",
    )

    comparison = fusion_comparison_reference(reference, engine=Engine.MAGEMIN)

    assert comparison.value.point == reference.value.point
    assert not any(
        notice.reason.startswith("MAGEMin native solid-reference conversion;")
        for notice in comparison.notices
    )
    assert not any(
        "target_pair=" in (notice.band or "")
        for notice in comparison.notices
    )


@pytest.mark.parametrize(
    ("formula", "temperature", "polymorph"),
    (
        pytest.param("MgO", Decimal("1873"), "periclase", id="stated-periclase"),
        pytest.param("SiO2", Decimal("2001"), "quartz", id="quartz-above-table"),
    ),
)
def test_magemin_already_native_reference_bypasses_janaf_lookup(
    formula: str,
    temperature: Decimal,
    polymorph: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery import score as score_module
    import simulator.reference_data.janaf as janaf_owner

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula=formula,
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis=formula,
        ),
        polymorph,
    )
    reference = F.observation(
        f"magemin-native-noop-{formula}-{temperature}",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-magemin-native-noop",
    )

    lookups: list[str] = []
    resolve_energy = janaf_owner.janaf_fusion_energy
    resolve_pair = janaf_owner._janaf_fusion_energy_for_pair

    def track_energy(*args, **kwargs):
        lookups.append("fusion")
        return resolve_energy(*args, **kwargs)

    def track_pair(*args, **kwargs):
        lookups.append("pair")
        return resolve_pair(*args, **kwargs)

    monkeypatch.setattr(janaf_owner, "janaf_fusion_energy", track_energy)
    monkeypatch.setattr(janaf_owner, "_janaf_fusion_energy_for_pair", track_pair)

    comparison = score_module.fusion_comparison_reference(
        reference, engine=Engine.MAGEMIN
    )

    assert comparison is reference
    assert lookups == []
    assert not any(
        "fusion conversion missing input" in notice.reason
        or "MAGEMin native solid-reference conversion" in notice.reason
        for notice in comparison.notices
    )


def test_janaf_owner_scale_mutation_reaches_fusion_path_siblings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from simulator.battery import score as score_module
    from simulator.battery.generators.janaf import JANAF_R_J_PER_MOL_K
    import simulator.reference_data.janaf as janaf_owner

    assert janaf_owner.JANAF_R_J_MOL_K == JANAF_R_J_PER_MOL_K == Decimal("8.31441")

    temperature = Decimal("1473.15")
    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        ),
        "quartz",
    )
    reference = F.observation(
        "silica-quartz-shift-and-sigma-share-janaf-scale",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-shared-janaf-scale",
    )
    magemin_temperature = Decimal("1823")
    magemin_identity = F.activity_identity(
        formula="SiO2",
        T_K=magemin_temperature,
        endmember_phase=Phase.L,
        component_basis="SiO2",
    )
    magemin_reference = F.observation(
        "silica-liquid-to-magemin-quartz-shared-janaf-scale",
        experiment.experiment_id,
        magemin_identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-shared-janaf-scale",
    )
    unset_identity = _without_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=magemin_temperature,
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        )
    )
    unset_reference = F.observation(
        "silica-unset-polymorph-shared-janaf-scale",
        experiment.experiment_id,
        unset_identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-shared-janaf-scale",
    )

    def stability_bound(observation: Observation) -> Decimal:
        comparison = score_module.fusion_comparison_reference(
            observation, engine=Engine.OPENIMCC
        )
        inference = next(
            notice
            for notice in comparison.notices
            if notice.reason.startswith(
                "reference_polymorph_inferred_from_stability: "
            )
        )
        detail = json.loads(inference.reason.split(": ", 1)[1])
        assert detail["alternatives"]
        return Decimal(detail["bound_dex"])

    baseline, baseline_uncertainty = (
        score_module._fusion_comparison_reference_with_verdict(reference)
    )
    assert baseline_uncertainty is not None
    assert baseline_uncertainty.standard_uncertainty_dex is not None
    assert not any("B1259" in notice.reason for notice in baseline.notices)
    magemin_baseline = score_module.fusion_comparison_reference(
        magemin_reference, engine=Engine.MAGEMIN
    )
    assert (
        magemin_baseline.identity.reference_state.value.endmember.polymorph.value
        is Polymorph.QUARTZ
    )
    baseline_stability_bound = stability_bound(unset_reference)

    with monkeypatch.context() as mutation:
        mutation.setattr(
            janaf_owner,
            "JANAF_R_J_MOL_K",
            janaf_owner.JANAF_R_J_MOL_K * 2,
        )
        changed_scale, changed_uncertainty = (
            score_module._fusion_comparison_reference_with_verdict(reference)
        )
        changed_magemin = score_module.fusion_comparison_reference(
            magemin_reference, engine=Engine.MAGEMIN
        )
        changed_stability_bound = stability_bound(unset_reference)

    assert changed_scale.value.point != baseline.value.point
    assert changed_uncertainty is not None
    assert changed_uncertainty.standard_uncertainty_dex is not None
    assert (
        changed_uncertainty.standard_uncertainty_dex
        != baseline_uncertainty.standard_uncertainty_dex
    )
    assert abs(
        changed_uncertainty.standard_uncertainty_dex * 2
        - baseline_uncertainty.standard_uncertainty_dex
    ) <= Decimal("1e-27")
    assert changed_magemin.value.point != magemin_baseline.value.point
    assert changed_stability_bound != baseline_stability_bound
    assert abs(
        changed_stability_bound * 2 - baseline_stability_bound
    ) <= Decimal("1e-27")


def test_rejected_cao_reference_polymorph_is_not_converted_or_scored() -> None:
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="CaO",
            T_K=Decimal("1873"),
            endmember_phase=Phase.CR,
            component_basis="CaO",
        ),
        Polymorph.CLINOENSTATITE.value,
    )
    source_polymorph = identity.reference_state.value.endmember.polymorph
    assert source_polymorph is not None and source_polymorph.is_unknown
    assert source_polymorph.reason == (
        "polymorph clinoenstatite does not denote formula CaO"
    )
    reference = F.observation(
        "cao-reference-rejected-clinoenstatite",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-rejected-cao-reference",
    )

    comparison = fusion_comparison_reference(
        reference, engine=Engine.INTERNAL_ANALYTICAL
    )
    assert comparison.value.point == Decimal("0.3")
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.CR

    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(F.work(), experiment, reference, review="reviewed"),
    )
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_MISMATCH
    assert residual.refusal.detail["reason"] == "solid_reference_polymorph_rejected"
    assert residual.refusal.detail["polymorph_reason"] == source_polymorph.reason


def test_source_polymorph_classification_pin() -> None:
    from simulator.battery.score import (
        _source_polymorph_is_rejected,
        _source_polymorph_is_unspecified,
    )

    from simulator.battery.migrate import make_species

    omitted = make_species("MgO", Phase.CR).polymorph
    assert omitted is not None
    unrecognised = Species("MgO", Phase.CR, State.of("unknown-form")).polymorph
    contradictory_mgo = Species(
        "MgO", Phase.CR, State.of(Polymorph.CLINOENSTATITE)
    ).polymorph
    contradictory_cao = Species(
        "CaO", Phase.CR, State.of(Polymorph.CLINOENSTATITE)
    ).polymorph
    recognised = State.of(Polymorph.PERICLASE)

    for state in (omitted,):
        assert _source_polymorph_is_unspecified(state)
        assert not _source_polymorph_is_rejected(state)
    for state in (unrecognised, contradictory_mgo, contradictory_cao):
        assert state is not None
        assert not _source_polymorph_is_unspecified(state)
        assert _source_polymorph_is_rejected(state)
    assert not _source_polymorph_is_unspecified(recognised)
    assert not _source_polymorph_is_rejected(recognised)


def test_tridymite_fusion_conversion_extrapolation_is_flagged() -> None:
    from simulator.battery.enums import Polymorph
    from simulator.battery.generators.janaf import (
        JANAF_R_J_PER_MOL_K,
        janaf_fusion_energy,
    )
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    base_identity = F.activity_identity(
        formula="SiO2",
        T_K=Decimal("2001"),
        endmember_phase=Phase.CR,
        component_basis="SiO2",
    )
    before = F.observation(
        "silica-unknown-polymorph-before-tridymite-lift",
        experiment.experiment_id,
        _with_activity_reference_polymorph(base_identity, None),
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-tridymite-reference",
    )
    after = F.observation(
        "silica-tridymite-reference-after-lift",
        experiment.experiment_id,
        _with_activity_reference_polymorph(base_identity, Polymorph.TRIDYMITE),
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-tridymite-reference",
    )

    before_comparison = fusion_comparison_reference(
        before, engine=Engine.OPENIMCC
    )
    after_comparison = fusion_comparison_reference(after, engine=Engine.OPENIMCC)

    assert before_comparison.value.point == before.value.point
    assert (
        before_comparison.identity.reference_state.value.endmember.phase.value
        is Phase.CR
    )
    assert any(
        notice.reason == "printed_solid_reference_above_melting"
        for notice in before_comparison.notices
    )
    assert (
        after_comparison.identity.reference_state.value.endmember.phase.value
        is Phase.L
    )
    offset_notice = next(
        notice
        for notice in after_comparison.notices
        if "B1259 tridymite→cristobalite offset applied" in notice.reason
    )
    assert offset_notice.authority is Authority.EXTRAPOLATED
    assert offset_notice.band == "B1259 common printed H/S band [298.15, 2000.0] K"
    assert "fusion conversion missing input:" in offset_notice.reason
    assert "authority=extrapolated" in offset_notice.reason
    # Freeze the printed 2000 K differences beyond the B1259 band:
    # ΔH=0.105 kcal/mol and ΔS=0.060 cal/(mol K) at 2001 K.
    delta_g_tr_J_per_mol = (
        Decimal("0.105") * Decimal("4184")
        - Decimal("2001") * Decimal("0.060") * Decimal("4.184")
    )
    fusion = janaf_fusion_energy("SiO2", Decimal("2001"))
    expected = Decimal("0.3") * (
        -(
            delta_g_tr_J_per_mol
            + fusion.delta_g_fus_kJ_per_mol * Decimal("1000")
        )
        / (JANAF_R_J_PER_MOL_K * Decimal("2001"))
    ).exp()
    assert after_comparison.value.point == expected
    assert after_comparison.identity.reference_state.value.endmember.polymorph is None


def test_tridymite_fusion_conversion_applies_b1259_offset_to_value() -> None:
    from simulator.battery.enums import Polymorph
    from simulator.battery.generators.janaf import (
        JANAF_R_J_PER_MOL_K,
        janaf_fusion_energy,
    )
    from simulator.battery.score import (
        _b1259_tridymite_cristobalite_delta_g,
        fusion_comparison_reference,
    )

    temperature = Decimal("1900")
    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        ),
        Polymorph.TRIDYMITE,
    )
    reference = F.observation(
        "silica-tridymite-reference-at-1900K",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-tridymite-reference",
    )

    converted = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    # B1259 p. 145/p. 144 prints ΔfG=-136.315/-136.324 kcal/mol at 1900 K.
    # For equal chemical potential, both that source offset and the production
    # JANAF fusion Gibbs energy multiply activity by exp(-ΔG/RT).
    delta_g_tr_J_per_mol = Decimal("-0.009") * Decimal("4184")
    fusion = janaf_fusion_energy("SiO2", temperature)
    expected = Decimal("0.3") * (
        -(delta_g_tr_J_per_mol + fusion.delta_g_fus_kJ_per_mol * Decimal(1000))
        / (JANAF_R_J_PER_MOL_K * temperature)
    ).exp()
    assert converted.value.point == expected
    assert converted.identity.reference_state.value.endmember.phase.value is Phase.L
    assert any(
        "B1259 tridymite→cristobalite offset applied" in notice.reason
        and notice.authority is Authority.CERTIFIED
        for notice in converted.notices
    )
    # Linear interpolation between the printed 1800 and 1900 K H/S rows:
    # ΔH=0.105 kcal/mol and ΔS=0.060 cal/(mol K), so ΔG at 1850 K is −6 cal/mol.
    assert _b1259_tridymite_cristobalite_delta_g(Decimal("1850"))[0] == Decimal(
        "-25.104"
    )


def test_tridymite_offset_real_predictor_scores_above_fusion() -> None:
    from simulator.battery.enums import Polymorph

    experiment = F.kems_experiment()
    composition = Composition(
        basis="ordered_complete_mole_inventory",
        components=(
            ("SiO2", Decimal("0.6")),
            ("CaO", Decimal("0.4")),
        ),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    for temperature in (Decimal("2001"), Decimal("2300")):
        identity = _with_activity_reference_polymorph(
            F.activity_identity(
                formula="SiO2",
                T_K=temperature,
                endmember_phase=Phase.CR,
                component_basis="SiO2",
                composition=composition,
            ),
            Polymorph.TRIDYMITE,
        )
        reference = F.observation(
            f"silica-tridymite-residual-at-{temperature}K",
            experiment.experiment_id,
            identity,
            Decimal("0.3"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="synthetic-tridymite-residual-reference",
        )
        residual, candidate = compile_residual(
            reference,
            Engine.OPENIMCC,
            context=_context(F.work(), experiment, reference, review="reviewed"),
        )

        assert candidate is not None
        assert residual.numeric is not None
        assert (
            candidate.identity.reference_state.value.endmember.phase.value
            is Phase.L
        )
        offset_notices = [
            notice
            for notice in residual.notices
            if "B1259 tridymite→cristobalite offset applied" in notice.reason
        ]
        assert len(offset_notices) == 1
        offset_notice = offset_notices[0]
        assert offset_notice.authority is Authority.EXTRAPOLATED
        assert offset_notice.reason.startswith(
            "B1259 tridymite→cristobalite offset applied;"
        )
        assert "fusion conversion missing input:" in offset_notice.reason


@pytest.mark.parametrize("polymorph", (None, "quartz"))
def test_solid_activity_with_unmatched_polymorph_refuses_conversion(
    polymorph: str | None,
) -> None:
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="CaO",
            T_K=Decimal("1933"),
            endmember_phase=Phase.CR,
            component_basis="CaO",
        ),
        polymorph,
    )
    reference = F.observation(
        f"cao-solid-activity-{polymorph or 'unknown'}-polymorph",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-unmatched-solid-polymorph",
    )

    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    if polymorph is None:
        from simulator.battery.score import REFERENCE_POLYMORPH_INFERRED_REASON

        assert comparison.value.point != reference.value.point
        assert comparison.identity.reference_state.value.endmember.phase.value is Phase.L
        assert any(
            notice.reason.startswith(f"{REFERENCE_POLYMORPH_INFERRED_REASON}:")
            for notice in comparison.notices
        )
        return

    assert comparison.value.point == reference.value.point
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.CR

    assert not any(
        notice.reason.startswith("reference_converted_via_fusion;")
        for notice in comparison.notices
    )

    residual, _candidate = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=_context(F.work(), experiment, reference, review="reviewed"),
    )
    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_INCOMPLETE
    assert residual.refusal.detail["notice"] == (
        "fusion conversion missing input for CaO: no unique JANAF solid table "
        "for CaO polymorph quartz"
    )


def test_silica_solid_activity_above_quartz_crossing_keeps_quartz_table() -> None:
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=Decimal("1933"),
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        ),
        "quartz",
    )
    reference = F.observation(
        "silica-solid-activity-stated-quartz-polymorph",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-unmatched-solid-polymorph",
    )

    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    assert comparison.value.point == reference.value.point
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.L
    assert any(
        notice.kind is NoticeKind.OUT_OF_GAMMA_DOMAIN
        and "tables=O-037/O-038" in notice.band
        for notice in comparison.notices
    )


def test_missing_janaf_fusion_node_refuses_activity_residual(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from copy import deepcopy

    from simulator.battery.generators import janaf

    original_loader = janaf.load_table_document

    def missing_alumina_row(path):
        document = original_loader(path)
        if path.name != "Al-096.yaml":
            return document
        incomplete = deepcopy(document)
        incomplete["table"]["values"] = [
            row
            for row in incomplete["table"]["values"]
            if row["temperature"].get("value") != 1900
        ]
        return incomplete

    monkeypatch.setattr(janaf, "load_table_document", missing_alumina_row)
    monkeypatch.setattr("simulator.reference_data.janaf.load_table_document", missing_alumina_row)
    janaf._fusion_table_points.cache_clear()
    janaf._fusion_missing_gibbs_temperatures.cache_clear()

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="Al2O3",
            T_K=Decimal("1933"),
            endmember_phase=Phase.CR,
            component_basis="Al2O3",
        ),
        "corundum",
    )
    reference = F.observation(
        "alumina-solid-activity-with-missing-janaf-node",
        experiment.experiment_id,
        identity,
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-missing-janaf-node",
    )

    residual, _candidate = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=_context(F.work(), experiment, reference, review="reviewed"),
    )
    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_INCOMPLETE
    assert residual.refusal.detail["missing_input"] == (
        "JANAF solid/liquid formation Gibbs rows"
    )
    assert any(
        "needed JANAF table node row missing or changed" in notice.reason
        and "Al-096" in notice.reason
        for notice in residual.notices
    )


def test_absent_janaf_fusion_grid_node_refuses_interpolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.generators import janaf

    original_points = janaf._fusion_table_points

    def without_silica_1700(table_id: str):
        points, digest = original_points(table_id)
        if table_id == "O-038":
            points = tuple((t, g) for t, g in points if t != Decimal("1700"))
        return points, digest

    monkeypatch.setattr(janaf, "_fusion_table_points", without_silica_1700)
    monkeypatch.setattr("simulator.reference_data.janaf._fusion_table_points", without_silica_1700)
    monkeypatch.setattr(janaf, "_fusion_missing_gibbs_temperatures", lambda _table_id: ())
    monkeypatch.setattr("simulator.reference_data.janaf._fusion_missing_gibbs_temperatures", lambda _table_id: ())

    with pytest.raises(ValueError, match="1700"):
        janaf.janaf_fusion_energy("SiO2", Decimal("1673"))


def test_fusion_comparison_skips_missing_node_outside_interpolation_bracket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.generators import janaf
    from simulator.battery.score import fusion_comparison_reference

    original_points = janaf._fusion_table_points

    def without_silica_1700(table_id: str):
        points, digest = original_points(table_id)
        if table_id == "O-038":
            points = tuple((t, g) for t, g in points if t != Decimal("1700"))
        return points, digest

    monkeypatch.setattr(janaf, "_fusion_table_points", without_silica_1700)
    monkeypatch.setattr("simulator.reference_data.janaf._fusion_table_points", without_silica_1700)
    monkeypatch.setattr(janaf, "_fusion_missing_gibbs_temperatures", lambda _table_id: ())
    monkeypatch.setattr("simulator.reference_data.janaf._fusion_missing_gibbs_temperatures", lambda _table_id: ())
    experiment = F.kems_experiment()
    reference = F.observation(
        "silica-activity-across-missing-janaf-node",
        experiment.experiment_id,
        _with_activity_reference_polymorph(
            F.activity_identity(
                formula="SiO2",
                T_K=Decimal("1933"),
                endmember_phase=Phase.CR,
                component_basis="SiO2",
            ),
            "cristobalite_high",
        ),
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-missing-janaf-grid-node",
    )

    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    assert comparison.value.point != reference.value.point
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.L
    assert any(
        notice.reason.startswith("reference_converted_via_fusion;")
        for notice in comparison.notices
    )


def test_absent_janaf_grid_node_refuses_binary_cell_interpolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.diagnostic_helpers import binary_pot_battery as binary

    original_points = binary._cell_janaf_gibbs_points

    def without_wo_300(table_id: str):
        points, digest = original_points(table_id)
        if table_id == "O-027":
            points = tuple((t, g) for t, g in points if t != Decimal("300"))
        return points, digest

    monkeypatch.setattr(binary, "_cell_janaf_gibbs_points", without_wo_300)

    with pytest.raises(binary._OxygenBalanceRefusal, match="300"):
        binary._cell_oxide_thermodynamics("W", 325.0)


def test_silica_fusion_interpolates_from_restored_1700_row() -> None:
    from simulator.battery.generators.janaf import janaf_fusion_energy

    fusion = janaf_fusion_energy("SiO2", Decimal("1673"))
    assert fusion.delta_g_fus_kJ_per_mol == Decimal("1.21185")


def test_liquid_activity_reference_is_not_shifted() -> None:
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = F.activity_identity(
        formula="Al2O3",
        T_K=Decimal("1933"),
        endmember_phase=Phase.L,
        component_basis="Al2O3",
    )
    reference = F.observation(
        "alumina-liquid-activity",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-liquid-reference",
    )

    assert fusion_comparison_reference(reference, engine=Engine.OPENIMCC) is reference


def test_solid_activity_at_or_above_fusion_is_unshifted() -> None:
    from simulator.battery.generators.janaf import janaf_fusion_energy
    from simulator.battery.score import fusion_comparison_reference

    temperature = Decimal("3300")
    fusion = janaf_fusion_energy("CaO", temperature)
    assert temperature > fusion.melting_temperature_K
    experiment = F.kems_experiment()
    reference = F.observation(
        "cao-solid-activity-above-fusion",
        experiment.experiment_id,
        _with_activity_reference_polymorph(
            F.activity_identity(
                formula="CaO",
                T_K=temperature,
                endmember_phase=Phase.CR,
                component_basis="CaO",
            ),
            "lime",
        ),
        Decimal("0.4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-above-fusion",
    )

    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    assert comparison.value.point == reference.value.point
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.L
    notice = next(
        item
        for item in comparison.notices
        if "no numeric reference-state conversion applied" in item.reason
    )
    assert notice.band == fusion.band_diagnostic

def test_solid_activity_at_missing_fusion_node_is_refused() -> None:
    from simulator.reference_data.janaf import janaf_fusion_energy
    from simulator.battery.score import fusion_comparison_reference

    temperature = Decimal("3300")
    experiment = F.kems_experiment()
    reference = F.observation(
        "cao-solid-activity-above-fusion",
        experiment.experiment_id,
        _with_activity_reference_polymorph(
            F.activity_identity(
                formula="CaO",
                T_K=temperature,
                endmember_phase=Phase.CR,
                component_basis="CaO",
            ),
            "lime",
        ),
        Decimal("0.4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-above-fusion",
    )

    comparison = fusion_comparison_reference(reference, engine=Engine.OPENIMCC)
    fusion = janaf_fusion_energy("CaO", temperature)
    assert comparison.value.point == reference.value.point
    assert comparison.identity.reference_state.value.endmember.phase.value is Phase.L
    notice = next(
        item
        for item in comparison.notices
        if item.kind is NoticeKind.OUT_OF_GAMMA_DOMAIN
    )
    assert notice.band == fusion.band_diagnostic


@pytest.mark.parametrize(
    ("engine", "formula"),
    (
        (Engine.ALPHAMELTS, "SiO2"),
        (Engine.THERMOENGINE, "SiO2"),
        (Engine.ALPHAMELTS, "Al2O3"),
        (Engine.THERMOENGINE, "Al2O3"),
    ),
)
def test_melts_fusion_shift_uses_restored_alumina_rows(
    engine: Engine, formula: str
) -> None:
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    reference = F.observation(
        f"{engine.value}-{formula}-solid-activity",
        experiment.experiment_id,
        _with_activity_reference_polymorph(
            F.activity_identity(
                formula=formula,
                T_K=Decimal("1933"),
                endmember_phase=Phase.CR,
                component_basis=formula,
            ),
            "corundum" if formula == "Al2O3" else "cristobalite_high",
        ),
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-melts-reference-gap",
    )

    converted = fusion_comparison_reference(reference, engine=engine)
    if formula == "SiO2":
        assert converted.value.point != reference.value.point
        assert any(
            item.kind is NoticeKind.DERIVATION_USES_COMPILATION
            and "applied shift is approximate" in item.reason
            for item in converted.notices
        )
    else:
        assert converted.value.point != reference.value.point
        assert converted.identity.reference_state.value.endmember.phase.value is Phase.L
        assert any(
            item.kind is NoticeKind.DERIVATION_USES_COMPILATION
            and item.reason.startswith("reference_converted_via_fusion;")
            for item in converted.notices
        )


@pytest.mark.parametrize(
    ("engine", "formula", "bound"),
    (
        (Engine.ALPHAMELTS, "SiO2", "|delta| <= 0.005 dex over 1600–2300 K"),
        (Engine.THERMOENGINE, "SiO2", "|delta| <= 0.005 dex over 1600–2300 K"),
        (Engine.ALPHAMELTS, "Al2O3", "under-corrects by +0.03 dex at 1933 K"),
        (Engine.THERMOENGINE, "Al2O3", "under-corrects by +0.03 dex at 1933 K"),
    ),
)
def test_melts_liquid_reference_gap_is_attached_to_fusion_shift(
    engine: Engine, formula: str, bound: str
) -> None:
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    reference = F.observation(
        f"{engine.value}-{formula}-solid-activity",
        experiment.experiment_id,
        _with_activity_reference_polymorph(
            F.activity_identity(
                formula=formula,
                T_K=Decimal("1933"),
                endmember_phase=Phase.CR,
                component_basis=formula,
            ),
            "corundum" if formula == "Al2O3" else "cristobalite_high",
        ),
        Decimal("0.3"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="synthetic-melts-reference-gap",
    )

    converted = fusion_comparison_reference(reference, engine=engine)
    assert converted.value.point != reference.value.point
    assert any(
        item.kind is NoticeKind.DERIVATION_USES_COMPILATION
        and "applied shift is approximate" in item.reason
        and bound in item.reason
        and "source=tests/battery/test_score.py::"
        "test_melts_liquid_reference_gap_is_attached_to_fusion_shift" in item.reason
        for item in converted.notices
    )

def test_internal_analytical_kume_row_uses_janaf_liquid_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from simulator.battery import score
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.battery.records import StandardState
    from tests.battery.test_migrate import _migrate_real_extract

    monkeypatch.setattr(
        battery, "_call_with_hard_timeout", lambda call, timeout: call()
    )
    migrated = _migrate_real_extract(tmp_path, "kume-2000-cao-activities.yaml")
    observation = next(
        row
        for row in migrated.observations.values()
        if row.observation_id.endswith("::kume_2000_table2_sample_101")
    )
    identity = observation.identity
    assert isinstance(identity.reference_state, State)
    standard_state = identity.reference_state.value
    assert isinstance(standard_state, StandardState)
    observation = replace(
        observation,
        identity=replace(
            identity,
            fO2_Pa=State.of(Decimal("0.00001")),
            species=replace(identity.species, polymorph=State.of("lime")),
            reference_state=State.of(
                replace(
                    standard_state,
                    endmember=replace(
                        standard_state.endmember, polymorph=State.of("lime")
                    ),
                )
            ),
        ),
    )
    context = ScoreContext(
        works=migrated.works,
        experiments=migrated.experiments,
        observations={observation.observation_id: observation},
        benches=migrated.benches,
    )

    converted = score.fusion_comparison_reference(
        observation, engine=Engine.INTERNAL_ANALYTICAL
    )
    expected = score.fusion_comparison_reference(observation)
    assert converted.value.point == expected.value.point
    assert converted.value.point != observation.value.point
    assert converted.identity.reference_state.value.endmember.phase.value is Phase.L
    assert any(
        notice.reason.startswith("reference_converted_via_fusion;")
        for notice in converted.notices
    )

    residual, _candidate = score.compile_residual(
        observation,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        predict=lambda *args, **kwargs: score.predict_with_engine(
            *args, **kwargs, isolated=False
        ),
    )
    assert residual.numeric is not None
    assert abs(residual.numeric.value - Decimal("1.281")) <= Decimal("0.001")


def test_fusion_conversion_without_janaf_pair_returns_typed_notice() -> None:
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = F.activity_identity(
        formula="NaO0.5",
        T_K=Decimal("1000"),
        endmember_phase=Phase.CR,
        component_basis="NaO0.5",
    )
    reference = F.observation(
        "unsupported-solid-activity",
        experiment.experiment_id,
        identity,
        Decimal("0.5"),
        source_id="another-source",
    )

    result = fusion_comparison_reference(reference)

    assert result.value.point == reference.value.point
    assert result.identity.reference_state.value.endmember.phase.value is Phase.CR
    notice = next(n for n in result.notices if n.kind is NoticeKind.OUT_OF_GAMMA_DOMAIN)
    assert "NaO0.5" in notice.reason
    assert "no JANAF fusion table pair" in notice.reason
    assert notice.band


def test_magemin_without_native_activity_keeps_reference_for_unsupported_route() -> None:
    from simulator.battery.generators.bench import _engine_reports_formula
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="CaO",
            T_K=Decimal("2000"),
            endmember_phase=Phase.CR,
            component_basis="CaO",
        ),
        "lime",
    )
    reference = F.observation(
        "unestablished-engine-solid-activity",
        experiment.experiment_id,
        identity,
        Decimal("0.5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="another-source",
    )

    result = fusion_comparison_reference(reference, engine=Engine.MAGEMIN)
    prediction = replace(
        _predict(reference.value.point, identity), engine=Engine.MAGEMIN
    )
    residual, _candidate = compile_residual(
        reference,
        Engine.MAGEMIN,
        context=_context(F.work(), experiment, reference),
        prediction=prediction,
    )

    # c883dfb0a put MAGEMin on the melt-activity list, so the b150r
    # "engine reference is unestablished for magemin" notice is gone.
    # CaO has no native activity and the printed solid value stays.
    assert result.value.point == reference.value.point
    assert result.identity.reference_state.value.endmember.phase.value is Phase.CR
    assert not result.notices
    assert not any(
        "unestablished for magemin" in notice.reason
        for notice in residual.notices
    )
    assert _engine_reports_formula("magemin", "CaO") == (
        False,
        "typed-refusal:magemin_no_native_activity:CaO",
    )


def test_guo_mgo_periclase_reference_matches_magemin_native_basis() -> None:
    from simulator.battery.migrate import REPO_ROOT, load_migrated_store
    from simulator.battery.generators.bench import (
        _ENGINE_REPORTED_ACTIVITY,
        _reference_matches,
        activity_request_for_engine,
    )
    from simulator.battery.score import fusion_comparison_reference

    _works, _experiments, observations = load_migrated_store(
        REPO_ROOT, sources=("guo-2021-mgo-activity-cmas-slag",)
    )
    reference = next(
        row for row in observations.values()
        if row.identity.species.formula == "MgO"
        and row.identity.temperature_K is not None
        and row.identity.temperature_K.is_value
        and Decimal(str(row.identity.temperature_K.value)) == Decimal("1873")
    )
    converted = fusion_comparison_reference(reference, engine=Engine.MAGEMIN)
    standard = converted.identity.reference_state.value

    assert converted is reference
    assert standard.endmember.polymorph.value is Polymorph.PERICLASE
    assert _reference_matches(
        standard, _ENGINE_REPORTED_ACTIVITY["magemin"], "magemin"
    ) == (True, "raoultian_native_crystal_activity")

    measurement_band = Uncertainty(
        kind=UncertaintyKind.PRINTED,
        verbatim="±0.10 dex",
        locator=F.loc(page=4, table="2"),
        value=Decimal("0.10"),
        basis="dex",
    )
    unset_reference = replace(
        reference,
        identity=_without_activity_reference_polymorph(reference.identity),
        uncertainty=measurement_band,
    )
    inferred = fusion_comparison_reference(
        unset_reference, engine=Engine.MAGEMIN
    )

    assert inferred.value.point == unset_reference.value.point
    assert inferred.uncertainty == measurement_band
    inferred_standard = inferred.identity.reference_state.value
    assert inferred_standard.endmember.polymorph.value is Polymorph.PERICLASE
    assert not any(
        notice.reason.startswith("MAGEMin native solid-reference conversion;")
        or "target_pair=" in (notice.band or "")
        for notice in inferred.notices
    )
    readiness = activity_request_for_engine(
        _experiments[reference.experiment_id],
        inferred,
        Engine.MAGEMIN.value,
    )
    assert readiness is not None
    assert readiness.readiness.status.value == "ready", readiness.readiness.gaps
    assert readiness.payload is not None


def _raw_janaf_formation_gibbs_at(table_id: str, temperature_K: Decimal) -> Decimal:
    """Interpolate checked-in JANAF rows without the scorer's converter."""
    table_path = (
        Path(__file__).resolve().parents[2]
        / "data/literature/compilations/janaf/tables"
        / f"{table_id}.yaml"
    )
    table = yaml.safe_load(table_path.read_text(encoding="utf-8"))["table"]
    points = tuple(
        (
            Decimal(str(row["temperature"]["value"])),
            Decimal(str(row["formation_gibbs_energy"]["value"])),
        )
        for row in table["values"]
        if row.get("formation_gibbs_energy", {}).get("value") is not None
    )
    left, right = next(
        (a, b)
        for a, b in zip(points, points[1:])
        if a[0] <= temperature_K <= b[0]
    )
    return left[1] + (right[1] - left[1]) * (temperature_K - left[0]) / (
        right[0] - left[0]
    )


def test_silica_observation_polymorph_converts_to_magemin_quartz() -> None:
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=Decimal("1823"),
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        ),
        "cristobalite_high",
    )
    reference = F.observation(
        "silica-polymorph-magemin-reference",
        experiment.experiment_id,
        identity,
        Decimal("0.4"),
        source_id="silica-polymorph-source",
    )

    converted = fusion_comparison_reference(reference, engine=Engine.MAGEMIN)

    standard = converted.identity.reference_state.value
    assert standard.endmember.polymorph.value is Polymorph.QUARTZ
    assert converted.value.point != reference.value.point
    notice = next(
        item for item in converted.notices
        if item.kind is NoticeKind.DERIVATION_USES_COMPILATION
        and "MAGEMin native solid-reference conversion" in item.reason
    )
    assert "source_reference=cristobalite_high" in notice.reason
    assert "target_polymorph=quartz" in notice.reason
    temperature = Decimal("1823")
    independent_value = Decimal("0.4") * (
        (
            _raw_janaf_formation_gibbs_at("O-035", temperature)
            - _raw_janaf_formation_gibbs_at("O-037", temperature)
        )
        * Decimal(1000)
        / (Decimal("8.31441") * temperature)
    ).exp()
    assert independent_value == Decimal("0.3658848311154413382374911057")
    assert converted.value.point == independent_value


def test_liquid_silica_reference_converts_to_magemin_quartz_standard() -> None:
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = F.activity_identity(
        formula="SiO2",
        T_K=Decimal("1823"),
        endmember_phase=Phase.L,
        component_basis="SiO2",
    )
    reference = F.observation(
        "liquid-silica-magemin-reference",
        experiment.experiment_id,
        identity,
        Decimal("1"),
        source_id="liquid-silica-source",
    )

    converted = fusion_comparison_reference(reference, engine=Engine.MAGEMIN)

    standard = converted.identity.reference_state.value
    assert standard.endmember.phase.value is Phase.CR
    assert standard.endmember.polymorph.value is Polymorph.QUARTZ
    temperature = Decimal("1823")
    independent_value = (
        (
            _raw_janaf_formation_gibbs_at("O-038", temperature)
            - _raw_janaf_formation_gibbs_at("O-037", temperature)
        )
        * Decimal(1000)
        / (Decimal("8.31441") * temperature)
    ).exp()
    assert independent_value == Decimal("0.9597711225379085591688714995")
    assert converted.value.point == independent_value


def test_pure_liquid_silica_activity_converts_to_one_on_liquid_basis() -> None:
    from simulator.battery.score import fusion_comparison_reference

    temperature = Decimal("1823")
    experiment = F.kems_experiment()
    identity = F.activity_identity(
        formula="SiO2",
        T_K=temperature,
        endmember_phase=Phase.L,
        component_basis="SiO2",
    )
    reference = F.observation(
        "pure-liquid-silica-on-liquid-standard",
        experiment.experiment_id,
        identity,
        Decimal("1"),
        source_id="pure-liquid-silica-source",
    )

    magemin_basis = fusion_comparison_reference(reference, engine=Engine.MAGEMIN)
    liquid_basis = fusion_comparison_reference(
        magemin_basis, engine=Engine.OPENIMCC
    )

    assert magemin_basis.identity.reference_state.value.endmember.phase.value is Phase.CR
    assert (
        magemin_basis.identity.reference_state.value.endmember.polymorph.value
        is Polymorph.QUARTZ
    )
    assert liquid_basis.identity.reference_state.value.endmember.phase.value is Phase.L
    assert liquid_basis.value.point == pytest.approx(
        Decimal("1"), rel=Decimal("1e-9")
    )


def test_magemin_nonfinite_native_activity_is_one_typed_unavailable_prediction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.generators import bench as bench_module
    from simulator.battery.score import predict_with_engine
    from simulator.diagnostic_helpers.binary_pot_battery import EngineHandle
    from simulator.melt_backend.base import EquilibriumResult

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="MgO",
            T_K=Decimal("1873"),
            endmember_phase=Phase.CR,
            component_basis="MgO",
        ),
        "periclase",
    )
    reference = F.observation(
        "magemin-nonfinite-mgo",
        experiment.experiment_id,
        identity,
        Decimal("0.6"),
        source_id="magemin-nonfinite-source",
    )
    monkeypatch.setattr(
        bench_module,
        "_activity_request_for_engine_with_bench",
        lambda *_args, **_kwargs: F.activity_request(
            Engine.MAGEMIN,
            payload={
                "composition_mol": {
                    "SiO2": Decimal("0.55"),
                    "MgO": Decimal("0.20"),
                    "Al2O3": Decimal("0.25"),
                }
            }
        ),
    )

    class FailedNativeBackend:
        def equilibrate(self, **_kwargs):
            return EquilibriumResult(
                status="not_converged",
                diagnostics={
                    "backend_status_reason": "engine_not_converged",
                    "magemin_native_activity_invalid": True,
                },
            )

    handle = EngineHandle(
        "magemin", FailedNativeBackend(), True, None, False, False
    )
    prediction = predict_with_engine(
        Engine.MAGEMIN,
        reference,
        handles={"magemin": handle},
        experiment=experiment,
        isolated=False,
    )

    assert prediction.execution.state is ExecutionState.ATTEMPTED_UNAVAILABLE
    assert prediction.refusal_reason is RefusalReason.ATTEMPTED_UNAVAILABLE
    assert prediction.refusal_detail["reason"] == "engine_not_converged"
    assert "elapsed_s" not in prediction.refusal_detail
    notice = next(
        item for item in prediction.notices
        if item.kind is NoticeKind.OUT_OF_GAMMA_DOMAIN
    )
    assert notice.authority is Authority.EXTRAPOLATED


@pytest.mark.parametrize(
    ("cell_refusal", "engine_status", "reason", "refusal_reason"),
    [
        ("out_of_basis", "out_of_domain", "out_of_domain", RefusalReason.METRIC_DOMAIN),
        ("no_liquid", "refusal", "no_liquid", RefusalReason.ATTEMPTED_UNAVAILABLE),
        ("engine_timeout", "TimeoutError", "engine_timeout", RefusalReason.ATTEMPTED_UNAVAILABLE),
        ("unavailable", "RuntimeError", "runtime_error", RefusalReason.ATTEMPTED_UNAVAILABLE),
        pytest.param(
            "not_converged",
            "not_converged",
            "engine_not_converged",
            RefusalReason.ATTEMPTED_UNAVAILABLE,
            id="physics-nonconvergence",
        ),
    ],
)
def test_magemin_native_activity_failure_keeps_typed_cause(
    monkeypatch: pytest.MonkeyPatch,
    cell_refusal: str,
    engine_status: str,
    reason: str,
    refusal_reason: RefusalReason,
) -> None:
    from types import SimpleNamespace

    from simulator.battery.generators import bench as bench_module
    from simulator.battery.score import predict_with_engine
    from simulator.diagnostic_helpers import binary_pot_battery
    from simulator.diagnostic_helpers.binary_pot_battery import EngineHandle

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="MgO",
            T_K=Decimal("1873"),
            endmember_phase=Phase.CR,
            component_basis="MgO",
        ),
        "periclase",
    )
    reference = F.observation(
        f"magemin-failed-activity-{reason}",
        experiment.experiment_id,
        identity,
        Decimal("0.6"),
        source_id=f"magemin-failed-activity-source-{reason}",
    )
    monkeypatch.setattr(
        bench_module,
        "_activity_request_for_engine_with_bench",
        lambda *_args, **_kwargs: F.activity_request(
            Engine.MAGEMIN,
            payload={
                "composition_mol": {
                    "SiO2": Decimal("0.55"),
                    "MgO": Decimal("0.20"),
                    "Al2O3": Decimal("0.25"),
                }
            }
        ),
    )
    monkeypatch.setattr(
        binary_pot_battery,
        "equilibrate_cell",
        lambda *_args, **_kwargs: SimpleNamespace(
            status="refusal",
            refusal_reason=cell_refusal,
            engine_status=engine_status,
            engine_reason=engine_status,
            wall_s=0.1,
            melt_activities={"MgO": 0.6},
            notices=(),
            authority=None,
            certified_band=None,
            hostname="test",
            exit_code=None,
        ),
    )

    handle = EngineHandle("magemin", object(), True, None, False, False)
    prediction = predict_with_engine(
        Engine.MAGEMIN,
        reference,
        handles={"magemin": handle},
        experiment=experiment,
        isolated=False,
    )

    assert prediction.refusal_reason is refusal_reason
    assert prediction.refusal_detail["reason"] == reason
    assert prediction.refusal_detail["cell_refusal_reason"] == cell_refusal
    if cell_refusal == "engine_timeout":
        residual, _ = score_mod._refused_residual(
            reference, Engine.MAGEMIN, Quantity.ACTIVITY, Rail.MELT_ACTIVITY, "timeout",
            prediction.refusal_reason, prediction.refusal_detail, prediction.execution,
            prediction.notices, check_refs=(),
        )
        assert residual.refusal.detail["reason"] == "engine_timeout"
        assert residual.refusal.detail["backend_failure_disposition"] == "environment"


@pytest.mark.parametrize(
    ("backend_reason", "expected_reason"),
    tuple(
        (reason, "engine_transport_error:magemin")
        for reason in sorted(MAGEMIN_WORKER_LIFECYCLE_REASONS)
    ) + (("magemin_subprocess_timeout", "engine_timeout"),),
)
def test_magemin_typed_lifecycle_reason_survives_battery_score(
    monkeypatch: pytest.MonkeyPatch,
    backend_reason: str,
    expected_reason: str,
) -> None:
    from types import SimpleNamespace

    from simulator.battery.generators import bench as bench_module
    from simulator.battery.score import predict_with_engine
    from simulator.diagnostic_helpers.binary_pot_battery import EngineHandle
    from simulator.melt_backend.base import EquilibriumResult

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="MgO",
            T_K=Decimal("1873"),
            endmember_phase=Phase.CR,
            component_basis="MgO",
        ),
        "periclase",
    )
    reference = F.observation(
        f"magemin-lifecycle-score-{backend_reason}",
        experiment.experiment_id,
        identity,
        Decimal("0.6"),
        source_id=f"magemin-lifecycle-score-source-{backend_reason}",
    )
    monkeypatch.setattr(
        bench_module,
        "_activity_request_for_engine_with_bench",
        lambda *_args, **_kwargs: SimpleNamespace(
            provenance={
                "output_routes": {
                    "composition_mol": {"route": "normalized_printed_composition"}
                }
            },
            payload={
                "composition_mol": {
                    "SiO2": Decimal("0.55"),
                    "MgO": Decimal("0.20"),
                    "Al2O3": Decimal("0.25"),
                }
            }
        ),
    )

    class FailedBackend:
        def equilibrate(self, **_kwargs):
            return EquilibriumResult(
                status="not_converged",
                diagnostics={
                    "backend_status": "not_converged",
                    "backend_status_reason": backend_reason,
                },
            )

    prediction = predict_with_engine(
        Engine.MAGEMIN,
        reference,
        handles={
            "magemin": EngineHandle(
                "magemin", FailedBackend(), True, None, False, False
            )
        },
        experiment=experiment,
        isolated=False,
    )

    assert prediction.refusal_reason is RefusalReason.ATTEMPTED_UNAVAILABLE
    assert prediction.refusal_detail["reason"] == expected_reason
    if expected_reason == "engine_transport_error:magemin":
        assert prediction.refusal_detail["backend_status_reason"] == backend_reason


@pytest.mark.parametrize(
    "backend_reason",
    sorted(MAGEMIN_WORKER_LIFECYCLE_REASONS),
)
def test_magemin_lifecycle_reason_survives_phase_row_scoring(
    monkeypatch: pytest.MonkeyPatch,
    backend_reason: str,
) -> None:
    from simulator.battery.enums import PhaseRole
    from simulator.battery.score import predict_with_engine
    from simulator.melt_backend.base import EquilibriumResult

    experiment = F.tabulation_experiment()
    identity = Identity(
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        species=Species("SiO2", Phase.L),
        subtype=State.of("wt_percent"),
        temperature_K=State.of(Decimal("1673.15")),
        composition=State.of(
            Composition(
                "ordered_complete_mole_inventory",
                (("SiO2", Decimal("1")), ("MgO", Decimal("1"))),
                AmountBasis.MOLE_FRACTION,
            )
        ),
        fO2_Pa=State.of(Decimal("10")),
        total_pressure_Pa=State.of(Decimal("100000")),
        phase_role=State.of(PhaseRole.MELT),
    )
    observation = F.observation(
        f"magemin-lifecycle-phase-row-{backend_reason}",
        experiment.experiment_id,
        identity,
        Decimal("52.1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=f"magemin-lifecycle-phase-source-{backend_reason}",
    )
    failed_result = EquilibriumResult(
        status="not_converged",
        diagnostics={
            "backend_status": "not_converged",
            "backend_status_reason": backend_reason,
        },
    )
    monkeypatch.setattr(
        score_mod,
        "_equilibrate_phase_assemblage",
        lambda *_args, **_kwargs: failed_result,
    )

    prediction = predict_with_engine(
        Engine.MAGEMIN,
        observation,
        handles={"magemin": object()},
        experiment=experiment,
        isolated=False,
    )

    assert prediction.refusal_reason is RefusalReason.ATTEMPTED_UNAVAILABLE
    assert prediction.execution.state is ExecutionState.ATTEMPTED_UNAVAILABLE
    assert prediction.refusal_detail["reason"] == "engine_transport_error:magemin"
    assert prediction.refusal_detail["backend_status_reason"] == backend_reason
    if backend_reason == "magemin_engine_worker_died":
        assert prediction.refusal_detail["backend_status_reason"] == (
            "magemin_engine_worker_died"
        )


def test_magemin_bridge_runtime_error_stays_engine_defect_in_score(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from functools import wraps
    from types import SimpleNamespace

    from simulator.battery.generators import bench as bench_module
    from simulator.battery.score import predict_with_engine
    from simulator.diagnostic_helpers import binary_pot_battery
    from simulator.diagnostic_helpers.binary_pot_battery import (
        EngineHandle,
        EquilibrateCell,
    )
    from simulator.melt_backend.magemin import MAGEMinBackend

    def bridge_failure(**_kwargs):
        raise RuntimeError("injected bridge failure")

    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = "pymagemin"
    backend._binary_path = None
    backend._magemin_module = SimpleNamespace(minimize=bridge_failure)
    results = []
    equilibrate = backend.equilibrate

    @wraps(equilibrate)
    def capture_result(*args, **kwargs):
        result = equilibrate(*args, **kwargs)
        results.append(result)
        return result

    backend.equilibrate = capture_result
    cells = []
    equilibrate_cell = binary_pot_battery.equilibrate_cell

    def capture_cell(*args, **kwargs):
        cell = equilibrate_cell(*args, **kwargs)
        cells.append(cell)
        return cell

    monkeypatch.setattr(binary_pot_battery, "equilibrate_cell", capture_cell)
    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="MgO",
            T_K=Decimal("1873"),
            endmember_phase=Phase.CR,
            component_basis="MgO",
        ),
        "periclase",
    )
    reference = F.observation(
        "magemin-bridge-runtime-error-activity",
        experiment.experiment_id,
        identity,
        Decimal("0.6"),
        source_id="magemin-bridge-runtime-error-source",
    )
    monkeypatch.setattr(
        bench_module,
        "_activity_request_for_engine_with_bench",
        lambda *_args, **_kwargs: SimpleNamespace(
            provenance={
                "output_routes": {
                    "composition_mol": {"route": "normalized_printed_composition"}
                }
            },
            payload={
                "composition_mol": {
                    "SiO2": Decimal("0.55"),
                    "MgO": Decimal("0.20"),
                    "Al2O3": Decimal("0.25"),
                }
            }
        ),
    )

    prediction = predict_with_engine(
        Engine.MAGEMIN,
        reference,
        handles={
            "magemin": EngineHandle(
                "magemin", backend, True, None, False, False
            )
        },
        experiment=experiment,
        isolated=False,
    )

    assert backend._binary_path is None
    assert len(results) == len(cells) == 1
    assert results[0].status == "not_converged"
    assert results[0].diagnostics["backend_status_reason"] == "engine_crash"
    assert results[0].diagnostics["backend_failure_exception"] == "RuntimeError"
    assert cells[0].engine_reason == "engine_crash"
    assert prediction.refusal_reason is RefusalReason.ATTEMPTED_UNAVAILABLE
    assert prediction.refusal_detail["reason"] == "engine_not_converged"
    assert prediction.refusal_detail["engine_reason"] == "engine_crash"

    replayed_cell = EquilibrateCell.from_payload(cells[0].as_payload())
    monkeypatch.setattr(
        binary_pot_battery,
        "equilibrate_cell",
        lambda *_args, **_kwargs: replayed_cell,
    )
    replayed_prediction = predict_with_engine(
        Engine.MAGEMIN,
        reference,
        handles={
            "magemin": EngineHandle(
                "magemin", backend, True, None, False, False
            )
        },
        experiment=experiment,
        isolated=False,
    )
    assert replayed_prediction.refusal_detail["reason"] == "engine_not_converged"
    assert replayed_prediction.refusal_detail["engine_reason"] == "engine_crash"
    assert replayed_prediction.refusal_detail["reason"] == (
        prediction.refusal_detail["reason"]
    )
    assert replayed_prediction.refusal_reason is prediction.refusal_reason


def test_magemin_worker_lifecycle_result_is_transport_refusal_for_activity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import Future
    from functools import wraps
    from pathlib import Path
    from types import SimpleNamespace

    from simulator.battery.generators import bench as bench_module
    from simulator.diagnostic_helpers import binary_pot_battery
    from simulator.diagnostic_helpers.binary_pot_battery import (
        EngineHandle,
        EquilibrateCell,
    )
    from simulator.engine_pool import EngineWorkerDied
    from simulator.melt_backend.magemin import MAGEMinBackend

    class FailedPool:
        def close(self, *, cancel_pending: bool = False) -> None:
            pass

        def submit(self, *_args, **_kwargs):
            future = Future()
            future.set_exception(
                EngineWorkerDied("call", "fake MAGEMin worker exited")
            )
            return future

    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = "subprocess"
    backend._binary_path = Path("/fake/MAGEMin")
    pool = FailedPool()
    pool.workers = (SimpleNamespace(
        name="MAGEMin subprocess pool slot 0",
        _bootstrap_args=(
            str(backend._binary_path.resolve()),
            backend._database,
            dict(backend._config),
        ),
    ),)
    backend._subprocess_pool = pool
    results = []
    equilibrate = backend.equilibrate

    @wraps(equilibrate)
    def capture_result(*args, **kwargs):
        result = equilibrate(*args, **kwargs)
        results.append(result)
        return result

    backend.equilibrate = capture_result
    handle = EngineHandle("magemin", backend, True, None, False, False)
    cells = []
    equilibrate_cell = binary_pot_battery.equilibrate_cell

    def capture_cell(*args, **kwargs):
        cell = equilibrate_cell(*args, **kwargs)
        cells.append(cell)
        return cell

    monkeypatch.setattr(binary_pot_battery, "equilibrate_cell", capture_cell)
    experiment = F.kems_experiment()
    work = F.work(experiment.work_id)
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="MgO",
            T_K=Decimal("1873"),
            endmember_phase=Phase.CR,
            component_basis="MgO",
        ),
        "periclase",
    )
    reference = F.observation(
        "magemin-worker-lifecycle-activity",
        experiment.experiment_id,
        identity,
        Decimal("0.6"),
        source_id=work.work_id,
    )
    monkeypatch.setattr(
        bench_module,
        "_activity_request_for_engine_with_bench",
        lambda *_args, **_kwargs: F.activity_request(
            Engine.MAGEMIN,
            payload={
                "composition_mol": {
                    "SiO2": Decimal("0.55"),
                    "MgO": Decimal("0.20"),
                    "Al2O3": Decimal("0.25"),
                }
            }
        ),
    )
    context = ScoreContext(
        works={work.work_id: work},
        experiments={experiment.experiment_id: experiment},
        observations={reference.observation_id: reference},
    )

    prediction = predict_with_engine(
        Engine.MAGEMIN,
        reference,
        handles={"magemin": handle},
        experiment=experiment,
        isolated=False,
    )
    residual, _candidate = compile_residual(
        reference,
        Engine.MAGEMIN,
        context=context,
        prediction=prediction,
        comparison_ids={reference.observation_id},
    )

    assert len(results) == len(cells) == 1
    assert results[0].status == "not_converged"
    assert results[0].diagnostics["backend_status_reason"] == (
        "magemin_engine_worker_died"
    )
    assert (
        results[0].diagnostics["backend_failure_exception"] == "EngineWorkerDied"
    )
    assert cells[0].engine_reason == "magemin_engine_worker_died"
    assert prediction.refusal_reason is RefusalReason.ATTEMPTED_UNAVAILABLE
    assert (
        prediction.refusal_detail["reason"] == "engine_transport_error:magemin"
    )
    assert prediction.value is None
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal is not None
    assert (
        residual.refusal.detail["reason"] == "engine_transport_error:magemin"
    )
    assert not residual.score_eligible

    replayed_cell = EquilibrateCell.from_payload(cells[0].as_payload())
    monkeypatch.setattr(
        binary_pot_battery,
        "equilibrate_cell",
        lambda *_args, **_kwargs: replayed_cell,
    )
    replayed_prediction = predict_with_engine(
        Engine.MAGEMIN,
        reference,
        handles={"magemin": handle},
        experiment=experiment,
        isolated=False,
    )
    assert replayed_prediction.refusal_detail["reason"] == (
        "engine_transport_error:magemin"
    )
    assert replayed_prediction.refusal_detail["reason"] == (
        prediction.refusal_detail["reason"]
    )
    assert replayed_prediction.refusal_reason is prediction.refusal_reason


def test_magemin_composition_gate_is_a_typed_out_of_domain_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.generators import bench as bench_module
    from simulator.battery.score import predict_with_engine

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="MgO",
            T_K=Decimal("1873"),
            endmember_phase=Phase.CR,
            component_basis="MgO",
        ),
        "periclase",
    )
    reference = F.observation(
        "magemin-out-of-domain-mgo",
        experiment.experiment_id,
        identity,
        Decimal("0.6"),
        source_id="magemin-out-of-domain-source",
    )
    monkeypatch.setattr(
        bench_module,
        "_activity_request_for_engine_with_bench",
        lambda *_args, **_kwargs: F.activity_request(
            Engine.MAGEMIN,
            # Positive SiO2 beyond the calibration window is extrapolated
            # with a notice; zero silica remains a typed domain refusal.
            payload={"composition_mol": {"SiO2": Decimal("0"), "MgO": Decimal("1")}}
        ),
    )

    prediction = predict_with_engine(
        Engine.MAGEMIN,
        reference,
        experiment=experiment,
        handles={},
    )

    assert prediction.execution.state is ExecutionState.NOT_PROBED
    assert prediction.refusal_reason is RefusalReason.METRIC_DOMAIN
    assert prediction.refusal_detail["reason"] == "out_of_domain"
    assert prediction.refusal_detail["out_of_domain_reason"] == "silicate_window"
    assert prediction.refusal_detail["gate"] == "magemin_composition_validity"


def test_magemin_native_pair_failure_has_native_missing_input_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.generators import janaf

    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="SiO2",
            T_K=Decimal("1823"),
            endmember_phase=Phase.CR,
            component_basis="SiO2",
        ),
        "cristobalite_high",
    )
    reference = F.observation(
        "silica-native-pair-missing",
        experiment.experiment_id,
        identity,
        Decimal("0.4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="silica-native-pair-missing-source",
    )
    monkeypatch.setattr(
        janaf, "_janaf_eligible_pure_crystal_tables", lambda *_args: ()
    )

    residual, _candidate = compile_residual(
        reference,
        Engine.MAGEMIN,
        context=_context(F.work(), experiment, reference, review="reviewed"),
    )

    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_INCOMPLETE
    assert residual.refusal.detail["reason"] == (
        "magemin_native_reference_conversion_missing_input"
    )


def test_fusion_conversion_without_unique_janaf_crossing_returns_typed_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.generators import janaf
    from simulator.battery.score import fusion_comparison_reference

    experiment = F.kems_experiment()
    identity = F.activity_identity(
        formula="CaO",
        T_K=Decimal("2000"),
        endmember_phase=Phase.CR,
        component_basis="CaO",
    )
    reference = F.observation(
        "ambiguous-crossing-cao-activity",
        experiment.experiment_id,
        identity,
        Decimal("0.5"),
        source_id="another-source",
    )

    def no_unique_crossing(
        formula: str,
        solid_table: str,
        liquid_table: str,
        temperature_K: Decimal,
    ):
        raise ValueError(f"{formula}: expected one JANAF cr/l crossing, got []")

    monkeypatch.setattr("simulator.reference_data.janaf._janaf_fusion_energy_for_pair", no_unique_crossing)
    identity = _with_activity_reference_polymorph(identity, "lime")
    reference = replace(reference, identity=identity)
    result = fusion_comparison_reference(reference)

    assert result.value.point == reference.value.point
    assert result.identity.reference_state.value.endmember.phase.value is Phase.CR
    notice = next(n for n in result.notices if n.kind is NoticeKind.OUT_OF_GAMMA_DOMAIN)
    assert "CaO" in notice.reason
    assert "expected one JANAF cr/l crossing" in notice.reason


def test_score_store_reuses_and_closes_engine_handles_for_100_cells(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.diagnostic_helpers.binary_pot_battery import EngineHandle

    class _PoolLikeBackend:
        def __init__(self) -> None:
            self.read_fd, self.write_fd = os.pipe()
            self.calls = 0
            self.closed = False

        def equilibrate(self, **_kwargs):
            self.calls += 1
            raise RuntimeError("fd regression probe")

        def close(self) -> None:
            if self.closed:
                return
            os.close(self.read_fd)
            os.close(self.write_fd)
            self.closed = True

    opened = []

    def open_probe_engine(name: str) -> EngineHandle:
        backend = _PoolLikeBackend()
        opened.append(backend)
        return EngineHandle(
            name=name,
            backend=backend,
            available=True,
            unavailable_reason=None,
            takes_fo2=False,
            supports_intrinsic_fo2=True,
        )

    monkeypatch.setattr(battery, "open_battery_engine", open_probe_engine)
    experiment = F.tabulation_experiment()
    reference = F.observation(
        "fd-leak-reference",
        experiment.experiment_id,
        F.psat_identity("Na"),
        Decimal("0.1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    context = _context(F.work(), experiment, reference, review="reviewed")

    equilibrate_cell_calls = 0
    real_equilibrate_cell = battery.equilibrate_cell

    def count_equilibrate_cell(*args, **kwargs):
        nonlocal equilibrate_cell_calls
        equilibrate_cell_calls += 1
        return real_equilibrate_cell(*args, **kwargs)

    monkeypatch.setattr(battery, "equilibrate_cell", count_equilibrate_cell)
    import simulator.battery.score as score_module

    monkeypatch.setattr(
        score_module,
        "comparison_candidates",
        lambda _context: (reference,) * 100,
    )
    fd_before = len(os.listdir("/dev/fd"))
    try:
        residuals, _ = score_store(
            context,
            engines=(Engine.VAPOROCK,),
            include_diagnostics=False,
        )
        fd_after = len(os.listdir("/dev/fd"))
        assert len(residuals) == 100
        assert fd_after <= fd_before + 2, (
            f"file descriptors grew from {fd_before} to {fd_after} across "
            "100 cell calls"
        )
        assert len(opened) == 1
        assert opened[0].calls == 100
        assert equilibrate_cell_calls == 100
    finally:
        for backend in opened:
            backend.close()
    assert len(os.listdir("/dev/fd")) <= fd_before + 1


def test_score_store_attempts_all_owned_handle_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.diagnostic_helpers.binary_pot_battery import EngineHandle

    class _Backend:
        def __init__(self, fail_close: bool) -> None:
            self.fail_close = fail_close
            self.closed = False

        def equilibrate(self, **_kwargs):
            raise RuntimeError("engine probe")

        def close(self) -> None:
            self.closed = True
            if self.fail_close:
                raise RuntimeError("close probe")

    opened = []

    def open_probe_engine(name: str) -> EngineHandle:
        backend = _Backend(fail_close=not opened)
        opened.append(backend)
        return EngineHandle(
            name=name,
            backend=backend,
            available=True,
            unavailable_reason=None,
            takes_fo2=False,
            supports_intrinsic_fo2=True,
        )

    monkeypatch.setattr(battery, "open_battery_engine", open_probe_engine)
    experiment = F.tabulation_experiment()
    reference = F.observation(
        "fd-close-reference",
        experiment.experiment_id,
        F.psat_identity("Na"),
        Decimal("0.1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    context = _context(F.work(), experiment, reference, review="reviewed")

    import simulator.battery.score as score_module

    monkeypatch.setattr(
        score_module,
        "comparison_candidates",
        lambda _context: (reference,),
    )
    with pytest.raises(RuntimeError, match="close probe"):
        score_store(
            context,
            engines=(Engine.VAPOROCK, Engine.INTERNAL_ANALYTICAL),
            include_diagnostics=False,
        )

    assert len(opened) == 2
    assert all(backend.closed for backend in opened)


@pytest.mark.parametrize(
    ("formula", "temperature", "missing_reason"),
    (("CaO", Decimal("100"), "outside the JANAF table range"),),
)
def test_missing_janaf_fusion_input_refuses_activity_residual(
    formula: str, temperature: Decimal, missing_reason: str
) -> None:
    from simulator.battery.score import (
        FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION,
        fusion_comparison_reference,
    )

    experiment = F.kems_experiment()
    identity = F.activity_identity(
        formula=formula,
        T_K=temperature,
        endmember_phase=Phase.CR,
        component_basis=formula,
    )
    if formula == "CaO":
        identity = _with_activity_reference_polymorph(identity, "lime")
    reference = F.observation(
        f"missing-janaf-{formula}-activity",
        experiment.experiment_id,
        identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="another-source",
    )

    unconverted = fusion_comparison_reference(reference)
    assert unconverted.value.point == reference.value.point
    assert unconverted.identity.reference_state.value.endmember.phase.value is Phase.CR
    assert not any(
        notice.reason.startswith(f"{FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION};")
        for notice in unconverted.notices
    )

    residuals, _ = score_store(
        _context(F.work(), experiment, reference, review="reviewed"),
        engines=(Engine.OPENIMCC,),
    )
    assert len(residuals) == 1
    assert residuals[0].status is ResidualStatus.REFUSED
    assert residuals[0].refusal is not None
    assert residuals[0].refusal.reason is RefusalReason.IDENTITY_INCOMPLETE
    assert (
        residuals[0].refusal.detail["missing_input"]
        == "JANAF solid/liquid formation Gibbs rows"
    )
    notice = next(
        notice
        for notice in residuals[0].notices
        if notice.kind is NoticeKind.OUT_OF_GAMMA_DOMAIN
    )
    assert formula in notice.reason
    assert missing_reason in notice.reason
    if formula == "CaO":
        assert "JANAF table ranges" in notice.band


def test_allibert_solid_activity_fusion_conversion_is_diagnostic_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.generators.janaf import (
        janaf_fusion_energy,
    )
    from simulator.battery.score import (
        FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION,
        fusion_comparison_reference,
        flagged_stratum_rows,
        headline_rows,
        render_score_report_from_payloads,
    )

    assert "kems-051-allibert-1981" not in inspect.getsource(
        fusion_comparison_reference
    )

    temperature = Decimal("2000")
    composition = Composition(
        basis="printed_mole_fraction",
        components=(("CaO", Decimal("0.8")), ("Al2O3", Decimal("0.2"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    experiment = F.kems_experiment()
    identity = _with_activity_reference_polymorph(
        F.activity_identity(
            formula="CaO",
            T_K=temperature,
            endmember_phase=Phase.CR,
            component_basis="CaO",
            composition=composition,
        ),
        "lime",
    )
    reference = F.observation(
        "allibert-cao-solid-activity",
        experiment.experiment_id,
        identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="kems-051-allibert-1981",
    )

    # The owner selects JANAF Ca-027/Ca-028: their 2000 K delta-f G values
    # (-401.713 and -372.176 kJ/mol) differ by 29.537 kJ/mol; their equal
    # 3200 K values (-176.673) make the owner crossing exactly 3200.0 K and
    # delta-G zero there. The owner returns the page-read accepted CaO anchor,
    # 3200 +/- 50 K; the table crossing is also 3200 K. Its 2000 K conversion
    # derives distance=3200-2000=1200 K from the JANAF crossing.
    fusion = janaf_fusion_energy("CaO", temperature)
    assert fusion.delta_g_fus_kJ_per_mol == Decimal("29.537")
    assert fusion.melting_temperature_K == Decimal("3200.0")
    assert fusion.accepted_melting_temperature_K == Decimal("3200")
    at_melting = janaf_fusion_energy("CaO", fusion.melting_temperature_K)
    assert at_melting.delta_g_fus_kJ_per_mol == 0
    at_melting_reference = replace(
        reference,
        observation_id="allibert-cao-at-janaf-melting",
        identity=replace(
            identity, temperature_K=State.of(fusion.melting_temperature_K)
        ),
    )
    assert (
        fusion_comparison_reference(at_melting_reference).value.point
        == Decimal("1")
    )
    # For Al-096/Al-100, the owner pair's delta-f G differences are 14.299
    # at 2000 K and 10.217 at 2100 K; linear interpolation to 2060 K gives
    # 14.299 + 0.6*(10.217-14.299) = 11.8498 kJ/mol. The differences at
    # 2300/2400 K are 1.280/-3.545, so the owner's zero is
    # 2300 + 100*1.280/(1.280+3.545) = 2326.528497... K. Al-096's printed
    # 2327.000 K ALPHA <--> LIQUID marker supplies the accepted-Tm notice;
    # subtracting the 2060 K query gives the asserted 266.528497... K distance.
    alumina_fusion = janaf_fusion_energy("Al2O3", Decimal("2060"))
    assert alumina_fusion.delta_g_fus_kJ_per_mol == Decimal("11.8498")
    assert alumina_fusion.melting_temperature_K == Decimal(
        "2326.528497409326424870466321"
    )
    assert alumina_fusion.accepted_melting_temperature_K == Decimal("2327")
    alumina_reference = replace(
        reference,
        observation_id="allibert-alumina-solid-activity",
        identity=_with_activity_reference_polymorph(
            F.activity_identity(
                formula="Al2O3",
                T_K=Decimal("2060"),
                endmember_phase=Phase.CR,
                component_basis="Al2O3",
                composition=composition,
            ),
            "corundum",
        ),
    )
    converted_alumina = fusion_comparison_reference(alumina_reference)
    assert converted_alumina.value.point != alumina_reference.value.point
    assert converted_alumina.identity.reference_state.value.endmember.phase.value is Phase.L
    assert (
        converted_alumina.identity.reference_state.value.component_basis == "Al2O3"
    )
    alumina_notice = next(
        notice
        for notice in converted_alumina.notices
        if notice.reason.startswith(
            f"{FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION};"
        )
    )
    assert (
        "distance_below_JANAF_Tm=266.528497409326424870466321"
        in alumina_notice.reason
    )
    assert alumina_notice.band == alumina_fusion.band_diagnostic
    assert any(
        notice.kind is NoticeKind.DERIVATION_USES_COMPILATION
        and notice.reason.startswith("reference_converted_via_fusion;")
        for notice in converted_alumina.notices
    )
    silica_fusion = janaf_fusion_energy("SiO2", Decimal("1933"))
    # The owner selects high-cristobalite O-035/O-038. Their delta-f G
    # differences are +0.427 kJ/mol at 1900 K and -0.025 at 2000 K, so at
    # 1933 K the owner gives 0.427 + 0.33*(-0.452) = 0.27784 kJ/mol; its
    # linearly bracketed crossing is 1900 + 100*0.427/0.452 =
    # 1994.469026... K. Separately, O-038 prints the high-cristobalite ->
    # liquid anchor at 1996 +/- 5 K, which the owner returns as accepted Tm.
    assert silica_fusion.delta_g_fus_kJ_per_mol == Decimal("0.27784")
    assert Decimal("1994.4") < silica_fusion.melting_temperature_K < Decimal("1994.5")
    assert silica_fusion.accepted_melting_temperature_K == Decimal("1996")

    allibert_1933 = replace(
        reference,
        observation_id="allibert-cao-solid-activity-at-1933K",
        identity=replace(identity, temperature_K=State.of(Decimal("1933"))),
    )
    converted_1933 = fusion_comparison_reference(allibert_1933)
    # Premise: JANAF records Ca-027 (CaO(cr)) and Ca-028 (CaO(l)), each with
    # T=1900/2000 K formation-Gibbs rows and no printed page number. Linear
    # interpolation to 1933 K gives G_s°=-420.996+0.33*(-401.713+420.996)
    # =-414.63261 and G_l°=-389.048+0.33*(-372.176+389.048)=-383.48024
    # kJ/mol; ΔG_fus=+31.15237 kJ/mol. Therefore Δlog10(a)=-31.15237*1000
    # J/kJ/(8.31441 J/(mol K)*1933 K*ln10)=-0.8418061863721363 dex.
    # Units cancel to a dimensionless shift; a_l/a_s=10**shift is below one
    # because G_l°>G_s°: 0.1439440817603981956094785450, float.hex
    # 0x1.26cc279ce8c6cp-3.
    expected = Decimal("0.1439440817603981956094785450")
    assert float(converted_1933.value.point).hex() == "0x1.26cc279ce8c6cp-3"
    assert abs(converted_1933.value.point - expected) < Decimal("1e-27")

    converted = fusion_comparison_reference(reference)
    assert converted.identity.reference_state.value.endmember.phase.value is Phase.L
    assert converted.evidence.class_.is_unknown
    assert reference.value.point == Decimal("1")
    assert reference.identity.reference_state.value.endmember.phase.value is Phase.CR

    prediction = EnginePrediction(
        engine=Engine.OPENIMCC,
        channel="openimcc",
        execution=Execution(
            state=ExecutionState.PRODUCED,
            call_evidence="test:liquid-reference-activity",
        ),
        value=converted.value.point,
        unit="dimensionless",
        authority=Authority.CERTIFIED,
        coefficient_sources=_openimcc_activity_sources(),
        lineage_complete=True,
        identity=converted.identity,
    )
    context = _context(F.work(), experiment, reference, review="reviewed")
    residual, candidate = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=context,
        prediction=prediction,
    )

    assert candidate is not None
    assert candidate.identity.reference_state.value.endmember.phase.value is Phase.L
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None and residual.numeric.decision_band is None
    assert residual.score_eligible is False
    assert "not_flagged_stratum" in residual.exclusions
    assert "reference_measured_evidence" in residual.exclusions
    assert any(
        notice.reason.startswith(
            f"{FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION};"
        )
        and "reference-state conversion (not model error)" in notice.reason
        and "offset_dex=+" in notice.reason
        and "distance_below_JANAF_Tm=1200" in notice.reason
        and fusion.band_diagnostic in (notice.band or "")
        and "tables=Ca-027/Ca-028" in (notice.band or "")
        for notice in residual.notices
    )
    assert headline_rows(
        (residual,), context=context, engines=(Engine.OPENIMCC,)
    )[0]["n"] == 0
    assert [
        (row["stratum"], row["n"])
        for row in flagged_stratum_rows(
            (residual,), engines=(Engine.OPENIMCC,)
        )
    ] == [(FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION, 1)]

    payload = residual_to_plain(residual)
    for tier in ("measured", "compilation"):
        headline = next(
            row
            for row in headline_payloads(
                (payload,), (Engine.OPENIMCC,), tier=tier
            )
            if row["rail"] == residual.rail.value
        )
        assert headline["n"] == 0
        assert headline["n_candidates"] == 0
    assert [
        (row["stratum"], row["n"])
        for row in flagged_stratum_payloads(
            (payload,), (Engine.OPENIMCC,)
        )
    ] == [(FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION, 1)]
    report = render_score_report_from_payloads(
        (payload,),
        engines=(Engine.OPENIMCC,),
        hostname="test",
        observations={},
    )
    assert (
        f"| {residual.rail.value} | {Engine.OPENIMCC.value} | "
        "— | 0 | 0 | 0 | 0 |"
    ) in report
    assert (
        f"| {FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION} | "
        f"{residual.rail.value} | {Engine.OPENIMCC.value} | 1 |"
    ) in report

    source_point_reference = replace(
        reference,
        identity=replace(
            identity,
            species=replace(
                identity.species, phase=State.unknown("unmapped printed melt phase")
            ),
            composition=State.unknown("no composition mapped from source"),
        ),
        point_conditions={"composition": Located(State.of(composition))},
    )
    converted_source_point = fusion_comparison_reference(
        source_point_reference
    )
    assert not converted_source_point.identity.composition.is_value
    assert converted_source_point.identity.species.phase.is_unknown
    assert (
        converted_source_point.identity.reference_state.value.component_basis
        == "CaO"
    )
    assert (
        converted_source_point.identity.reference_state.value.endmember.phase.value
        is Phase.L
    )
    alumina_source_point = replace(
        alumina_reference,
        identity=replace(
            alumina_reference.identity,
            species=replace(
                alumina_reference.identity.species,
                phase=State.unknown("unmapped printed melt phase"),
            ),
            composition=State.unknown("no composition mapped from source"),
        ),
        point_conditions={"composition": Located(State.of(composition))},
    )
    converted_alumina_source_point = fusion_comparison_reference(
        alumina_source_point
    )
    assert (
        converted_alumina_source_point.identity.reference_state.value.component_basis
        == "Al2O3"
    )
    assert converted_alumina_source_point.identity.species.phase.is_unknown
    from simulator.battery.generators.bench import activity_request_for_engine
    from types import SimpleNamespace

    monkeypatch.setitem(
        sys.modules,
        "openimcc",
        SimpleNamespace(IMCC_PARENT_OXIDES=("CaO", "Al2O3", "SiO2", "MgO")),
    )

    activity_request = activity_request_for_engine(
        experiment, converted_alumina, Engine.ALPHAMELTS.value
    )
    assert activity_request is not None
    assert activity_request.payload is not None
    assert activity_request.payload["reference_state"] == (
        "raoultian_pure_liquid_endmember"
    )

    model_derived_reference = replace(
        reference,
        observation_id="allibert-cao-model-derived-diagnostic",
        evidence=replace(
            reference.evidence,
            class_=State.of(EvidenceClass.MODEL_DERIVED),
        ),
    )
    diagnostic_context = _context(
        F.work(), experiment, model_derived_reference, review="reviewed"
    )

    dispatched_points = []

    def predict_diagnostic_activity(engine, point, *, handles, experiment):
        dispatched_points.append(point)
        assert point.identity.species.phase.value is Phase.L
        assert point.identity.reference_state.value.endmember.phase.value is Phase.L
        assert point.identity.composition.is_value
        assert point.identity.composition.value == composition
        assert point.identity.reference_state.value.component_basis == "CaO"
        return EnginePrediction(
            engine=engine,
            channel="internal-analytical",
            execution=Execution(
                state=ExecutionState.PRODUCED,
                call_evidence="test:liquid-reference-activity",
            ),
            value=point.value.point,
            unit="dimensionless",
            authority=Authority.CERTIFIED,
            coefficient_sources=("nasa-cea-thermo",),
            lineage_complete=True,
            identity=point.identity,
        )

    import simulator.battery.score as score_module

    monkeypatch.setattr(score_module, "predict_with_engine", predict_diagnostic_activity)
    diagnostic_residuals, diagnostic_candidates = score_store(
        diagnostic_context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
    )
    assert len(diagnostic_residuals) == 1
    assert len(dispatched_points) == 1
    diagnostic_residual = diagnostic_residuals[0]
    assert diagnostic_residual.reference == model_derived_reference.observation_id
    assert diagnostic_residual.numeric is not None
    assert diagnostic_residual.score_eligible is False
    assert diagnostic_residual.status is ResidualStatus.NO_BAND
    assert len(diagnostic_candidates) == 1
    candidate = next(iter(diagnostic_candidates.values()))
    assert candidate.evidence.class_.value is EvidenceClass.ENGINE_PREDICTION
    assert headline_rows(
        diagnostic_residuals,
        context=diagnostic_context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
    )[0]["n"] == 0
    assert [
        (row["stratum"], row["n"])
        for row in flagged_stratum_rows(
            diagnostic_residuals, engines=(Engine.INTERNAL_ANALYTICAL,)
        )
    ] == [(FLAGGED_STRATUM_REFERENCE_CONVERTED_VIA_FUSION, 1)]


def test_admitted_model_derived_rows_emit_residuals_per_imcc_engine(
    tmp_path: Path,
) -> None:
    import simulator.battery.score as score_module
    from tests.battery.test_migrate import _migrate_real_extract

    context = load_score_context(
        sources=(
            "allibert",
            "stolyarova",
            "kems-ms2000-044",
            "kems-012-sossi-2019",
        )
    )
    fresh_sources = {
        source_id: _migrate_real_extract(
            tmp_path / source_id,
            f"{source_id}.yaml",
            use_repository_index_row=True,
        )
        for source_id in (
            "kems-051-allibert-1981",
            "kems-053-stolyarova-1991",
            "stolyarova-1995-cao-alumina-kems",
            "stolyarova-1996-cao-alumina-silica-kems",
            "kems-ms2000-044",
            "kems-012-sossi-2019",
        )
    }
    fresh_observations = {
        key: observation
        for migrated in fresh_sources.values()
        for key, observation in migrated.observations.items()
    }
    observations = {
        key: observation
        for key, observation in context.observations.items()
        if observation.source_id not in fresh_sources
    }
    context = replace(
        context,
        observations={**observations, **fresh_observations},
    )
    observations = context.observations
    filtered = context
    fresh_stolyarova_1996_pressures = {
        key: observation
        for key, observation in fresh_sources[
            "stolyarova-1996-cao-alumina-silica-kems"
        ].observations.items()
        if observation.source_id == "stolyarova-1996-cao-alumina-silica-kems"
        and isinstance(observation.identity, Identity)
        and quantity_token(observation.identity) is Quantity.P_PARTIAL
        and observation.observation_id.split("::")[1].startswith(
            "stolyarova_1996_table2_pO"
        )
        and observation.admission.status is AdmissionStatus.ADMITTED
    }
    assert len(fresh_stolyarova_1996_pressures) == 55
    # 606aedd6f relabelled these columns measured_reduced and the cell
    # oxygen lineage became untyped. Table 2 footnote a and Eqs. (7)–(9)
    # print calculated pressures; the ion-current inputs are not printed.
    assert all(
        observation.evidence.class_.is_value
        and observation.evidence.class_.value is EvidenceClass.QUOTED_ATTRIBUTED
        for observation in fresh_stolyarova_1996_pressures.values()
    )
    stolyarova_atomic_oxygen_pressures = {
        key
        for key in observations
        if key.startswith(
            "kems-053-stolyarova-1991::"
            "stolyarova_1991_o_atomic_partial_pressure_1933k_equilibrium::T=1933.00:"
        )
    }
    admitted_model_derived = {
        key
        for key, obs in observations.items()
        if obs.admission.status is AdmissionStatus.ADMITTED
        and key not in stolyarova_atomic_oxygen_pressures
        and obs.evidence.class_.is_value
        and obs.evidence.class_.value is EvidenceClass.MODEL_DERIVED
    }
    allibert_activities = {
        key
        for key, obs in observations.items()
        if obs.source_id == "kems-051-allibert-1981"
        and isinstance(obs.identity, Identity)
        and quantity_token(obs.identity) is Quantity.ACTIVITY
    }
    allibert_admitted = {
        key
        for key in allibert_activities
        if observations[key].admission.status is AdmissionStatus.ADMITTED
    }
    allibert_rejected = allibert_activities - allibert_admitted
    stolyarova_activities = {
        key
        for key, obs in observations.items()
        if obs.source_id == "kems-053-stolyarova-1991"
        and isinstance(obs.identity, Identity)
        and quantity_token(obs.identity) is Quantity.ACTIVITY
    }
    stolyarova_1995_derived_pressures = {
        key
        for key, obs in observations.items()
        if obs.source_id == "stolyarova-1995-cao-alumina-kems"
        and isinstance(obs.identity, Identity)
        and quantity_token(obs.identity) is Quantity.P_PARTIAL
        and obs.admission.status is AdmissionStatus.ADMITTED
        and obs.evidence.class_.is_value
        and obs.evidence.class_.value is EvidenceClass.MODEL_DERIVED
    }
    stolyarova_1996_derived_pressures = {
        key
        for key, obs in observations.items()
        if obs.source_id == "stolyarova-1996-cao-alumina-silica-kems"
        and isinstance(obs.identity, Identity)
        and quantity_token(obs.identity) is Quantity.P_PARTIAL
        and obs.admission.status is AdmissionStatus.ADMITTED
        and obs.evidence.class_.is_value
        and obs.evidence.class_.value is EvidenceClass.MODEL_DERIVED
    }
    kems_model_derived = {
        key
        for key, obs in observations.items()
        if obs.source_id in {"kems-ms2000-044", "kems-012-sossi-2019"}
        and obs.admission.status is AdmissionStatus.ADMITTED
        and obs.evidence.class_.is_value
        and obs.evidence.class_.value is EvidenceClass.MODEL_DERIVED
    }
    headline_diagnostic_references = (
        (stolyarova_activities & admitted_model_derived)
        | stolyarova_atomic_oxygen_pressures
        | stolyarova_1995_derived_pressures
        | stolyarova_1996_derived_pressures
        | kems_model_derived
    )
    assert len(allibert_admitted) == 16
    assert len(allibert_rejected) == 55
    assert len(stolyarova_activities) == 54
    assert len(stolyarova_atomic_oxygen_pressures) == 9
    assert all(
        observations[key].admission.status is AdmissionStatus.ADMITTED
        for key in stolyarova_atomic_oxygen_pressures
    )
    fresh_stolyarova_pressures = {
        key: observation
        for key, observation in fresh_sources[
            "kems-053-stolyarova-1991"
        ].observations.items()
        if key in stolyarova_atomic_oxygen_pressures
    }
    assert set(fresh_stolyarova_pressures) == stolyarova_atomic_oxygen_pressures
    # d-342: Table Ib prints P_O as calculated from equilibrium (1). It is
    # not an m/z 16 ion current corrected for O2 fragmentation, so the
    # row stays quoted_attributed. The source-oxygen command is unchanged.
    assert all(
        observation.admission.status is AdmissionStatus.ADMITTED
        and observation.evidence.class_.is_value
        and observation.evidence.class_.value is EvidenceClass.QUOTED_ATTRIBUTED
        for observation in fresh_stolyarova_pressures.values()
    )
    # 1995 calculated oxygen stays measured_reduced. The 1996 Table 2
    # columns are quoted_attributed: footnote a and Eqs. (7)–(9) calculate
    # them, and the row ion currents are not printed.
    assert len(stolyarova_1995_derived_pressures) == 0
    assert len(stolyarova_1996_derived_pressures) == 0
    stolyarova_1995_measured_pressures = {
        key
        for key, obs in observations.items()
        if obs.source_id == "stolyarova-1995-cao-alumina-kems"
        and isinstance(obs.identity, Identity)
        and quantity_token(obs.identity) is Quantity.P_PARTIAL
        and obs.admission.status is AdmissionStatus.ADMITTED
        and obs.evidence.class_.is_value
        and obs.evidence.class_.value is EvidenceClass.MEASURED_REDUCED
    }
    stolyarova_1996_measured_pressures = {
        key
        for key, obs in observations.items()
        if obs.source_id == "stolyarova-1996-cao-alumina-silica-kems"
        and isinstance(obs.identity, Identity)
        and quantity_token(obs.identity) is Quantity.P_PARTIAL
        and obs.admission.status is AdmissionStatus.ADMITTED
        and obs.evidence.class_.is_value
        and obs.evidence.class_.value is EvidenceClass.QUOTED_ATTRIBUTED
    }
    # Eqn 1 p_O (9), Eqn 2 p_O (8), and calculated p_O2 (9).
    assert len(stolyarova_1995_measured_pressures) == 26
    # Table 2's calculated 1933 K oxygen-pressure columns: 30 pO, 10 p'O, 15 p''O.
    assert len(stolyarova_1996_measured_pressures) == 55
    assert {
        observations[key].observation_id.split("::")[1]
        for key in stolyarova_1996_measured_pressures
    } == {
        "stolyarova_1996_table2_pO_1933k",
        "stolyarova_1996_table2_pO_prime_1933k",
        "stolyarova_1996_table2_pO_double_prime_1933k",
    }
    assert [
        sum(
            observations[key].observation_id.split("::")[1] == observation_id
            for key in stolyarova_1996_measured_pressures
        )
        for observation_id in (
            "stolyarova_1996_table2_pO_1933k",
            "stolyarova_1996_table2_pO_prime_1933k",
            "stolyarova_1996_table2_pO_double_prime_1933k",
        )
    ] == [30, 10, 15]
    # dc7eafe24 adds the quoted Table 4 gamma successors. 5f44bd3ee copies the
    # parent derivation onto them, and 4000d10b6 adds the printed PbO# channel:
    # its 1573.15 K cell is admitted as model_derived (extract species.PbO,
    # observation sossi_2019_pb_table4_gamma_this_work_quoted_20260906_pbo_hash,
    # Table 4 p. 57). The combined KEMS cohort is 51.
    assert len(kems_model_derived) == 51
    assert len(
        stolyarova_activities | stolyarova_atomic_oxygen_pressures | kems_model_derived
    ) == 114
    assert len(headline_diagnostic_references) == 78
    assert admitted_model_derived == (
        headline_diagnostic_references
        - stolyarova_atomic_oxygen_pressures
        - stolyarova_1996_derived_pressures
    )
    reprints = {key for key in kems_model_derived if "ms2000_044_sio2_activity_na_system_" in key}
    assert len(reprints) == 12
    candidate_ids = {obs.observation_id for obs in score_module.comparison_candidates(filtered)}
    assert admitted_model_derived & candidate_ids == admitted_model_derived - reprints

    def typed_test_refusal(engine, point, *, handles, experiment, bench=None, **_kwargs):
        # compile_residual always forwards bench= when a recorded bench exists
        # (b-693 reactive-cell path). Accept and forward it.
        if (
            point.source_id == "kems-053-stolyarova-1991"
            and isinstance(point.identity, Identity)
            and quantity_token(point.identity) is Quantity.ACTIVITY
        ):
            return score_module.predict_with_engine(
                engine,
                point,
                handles=handles,
                experiment=experiment,
                bench=bench,
            )
        reason = (
            RefusalReason.IDENTITY_UNKNOWN
            if point.source_id == "kems-051-allibert-1981"
            else RefusalReason.IDENTITY_INCOMPLETE
        )
        return EnginePrediction(
            engine=engine,
            channel=score_module.ENGINE_CHANNELS[engine],
            execution=Execution(state=ExecutionState.NOT_PROBED),
            coefficient_sources=(),
            lineage_complete=False,
            refusal_reason=reason,
            refusal_detail={"reason": "test_engine_identity_unavailable"},
            identity=point.identity if isinstance(point.identity, Identity) else None,
        )

    engines = (Engine.OPENIMCC,)
    residuals, _ = score_store(
        filtered,
        engines=engines,
        predict=typed_test_refusal,
    )
    headline_diagnostic_residuals = [
        residual
        for residual in residuals
        if residual.reference in headline_diagnostic_references
    ]
    assert len(headline_diagnostic_residuals) == len(headline_diagnostic_references)
    model_derived_residuals = [
        residual
        for residual in headline_diagnostic_residuals
        if residual.reference in admitted_model_derived
    ]
    assert len(model_derived_residuals) == len(admitted_model_derived)
    for row in model_derived_residuals:
        if row.reference in reprints:
            F.assert_reprint_refusal(row, observations[row.reference], "primary_missing")
    assert all(
        any(
            notice.kind is NoticeKind.FIGURE_ONLY
            and notice.reason == "evidence_class:model_derived"
            for notice in residual.notices
        )
        for residual in model_derived_residuals if residual.reference not in reprints
    )
    # d-342 leaves the nine Table Ib points quoted_attributed, outside
    # MEASURED_EVIDENCE, so they carry the same measured-evidence exclusion
    # as the other diagnostic references.
    assert all(
        "reference_measured_evidence" in residual.exclusions
        for residual in headline_diagnostic_residuals if residual.reference not in reprints
    )
    diagnostic_context = replace(
        filtered,
        observations={
            key: observations[key] for key in headline_diagnostic_references
        },
        origins={
            key: value
            for key, value in filtered.origins.items()
            if key in headline_diagnostic_references
        },
    )

    from simulator.battery.score import headline_payload_records, headline_rows

    def assert_empty_measured_headlines(rows):
        # Dual-headline owners also emit all_numeric records; this assertion
        # is about the measured/certified grid staying empty for diagnostics.
        measured = [
            row for row in rows if row.get("tier", "measured") == "measured"
        ]
        assert measured
        assert all(
            row["n"] == 0
            and row["n_refused"] == 0
            and row["n_candidates"] == 0
            and row["n_score_eligible"] == 0
            and row["rms_dex"] is None
            and row["band_width_dex"] is None
            and row["n_inside_band"] == 0
            for row in measured
        )

    object_headlines = headline_rows(
        headline_diagnostic_residuals,
        context=diagnostic_context,
        engines=engines,
    )
    assert_empty_measured_headlines(object_headlines)
    assert all(row["n_eligible_references"] == 0 for row in object_headlines)
    payload_rows = [
        residual_to_plain(residual) for residual in headline_diagnostic_residuals
    ]
    assert all(
        row.get("status") == ResidualStatus.REFUSED.value
        or row.get("notices")
        or row.get("refusal")
        for row in payload_rows
    )
    payload_record_headlines = headline_payload_records(
        payload_rows,
        engines=engines,
        observations=diagnostic_context.observations,
        origins=diagnostic_context.origins,
    )
    assert_empty_measured_headlines(payload_record_headlines)
    for engine in engines:
        assert_empty_measured_headlines(
            headline_payloads(payload_rows, (engine,), tier="measured")
        )

    def engine_rows(source_ids: set[str], engine: Engine):
        return [
            residual
            for residual in residuals
            if observations[residual.reference].source_id in source_ids
            and residual.key.rsplit("::", 1)[-1] == engine.value
        ]

    for engine in engines:
        allibert_rows = engine_rows({"kems-051-allibert-1981"}, engine)
        assert len(allibert_rows) == 16
        assert {row.reference for row in allibert_rows} == allibert_admitted
        assert all(row.status is ResidualStatus.REFUSED for row in allibert_rows)
        # b-617 types Allibert's printed per-point phases: the two xCaO = 0.80
        # "CaO + melt" points refuse as two-phase bulk compositions. Under
        # d-274, the 14 single-phase points with uncomputable pressure sums
        # reach the test predictor with an unverified-apparatus notice.
        assert all(row.refusal is not None for row in allibert_rows)
        assert (
            sum(
                row.refusal.reason is RefusalReason.BULK_NOT_LIQUID_COMPOSITION
                for row in allibert_rows
            )
            == 2
        )
        assert (
            sum(
                row.refusal.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
                for row in allibert_rows
            )
            == 0
        )
        assert (
            sum(
                row.refusal.reason is RefusalReason.IDENTITY_UNKNOWN
                and any(
                    notice.kind is NoticeKind.UNVERIFIED_APPARATUS
                    for notice in row.notices
                )
                for row in allibert_rows
            )
            == 14
        )
        assert all(not row.score_eligible for row in allibert_rows)
        allibert_cao_rows = [
            row
            for row in allibert_rows
            if observations[row.reference].identity.species.formula == "CaO"
        ]
        allibert_alumina_rows = [
            row
            for row in allibert_rows
            if observations[row.reference].identity.species.formula == "Al2O3"
        ]
        assert len(allibert_cao_rows) == 8
        assert all(
            any(
                notice.reason.startswith(
                    "reference_polymorph_inferred_stable_phase:"
                )
                for notice in row.notices
            )
            for row in allibert_cao_rows
        )
        # a5c006e43 added printed row/column coordinates to each point; the
        # migrator hashes the full point, so these seven admitted rows changed IDs.
        unprinted_cao_references = {
            "kems-051-allibert-1981::allibert_1981_table2_cao_activity_kems::points:h="
            + suffix
            for suffix in (
                "0a9ee70de0a3",
                "0e32f4985ad8",
                "537d124817e3",
                "5c0602c60016",
                "a124fa850837",
                "b03402915fb9",
                "c6f2b8a83874",
            )
        }
        affected_cao_rows = [
            row
            for row in allibert_cao_rows
            if row.reference in unprinted_cao_references
        ]
        assert {row.reference for row in affected_cao_rows} == unprinted_cao_references
        assert all(
            row.refusal is not None
            and row.refusal.reason is RefusalReason.IDENTITY_UNKNOWN
            and "fusion_source_reference_phase_unprinted"
            not in row.refusal.detail.get("secondary_reasons", ())
            and any(
                notice.reason.startswith(
                    "reference_polymorph_inferred_stable_phase:"
                )
                for notice in row.notices
            )
            for row in affected_cao_rows
        )
        assert len(allibert_alumina_rows) == 8
        for row in allibert_alumina_rows:
            polymorph = (
                observations[row.reference]
                .identity.reference_state.value.endmember.polymorph
            )
            assert polymorph is not None
            if polymorph.is_value:
                assert polymorph.value is Polymorph.CORUNDUM
                conversion_notice = next(
                    notice
                    for notice in row.notices
                    if notice.kind is NoticeKind.DERIVATION_USES_COMPILATION
                    and notice.reason.startswith("reference_converted_via_fusion;")
                )
                assert "source polymorph is unknown" not in conversion_notice.reason
            else:
                assert polymorph.is_unknown
                assert any(
                    notice.reason.startswith(
                        "reference_polymorph_inferred_stable_phase:"
                    )
                    for notice in row.notices
                )
                assert any(
                    notice.reason.startswith("reference_converted_via_fusion;")
                    for notice in row.notices
                )
        assert not any(row.reference in allibert_rejected for row in residuals)

        stolyarova_rows = engine_rows(
            {"kems-053-stolyarova-1991", "stolyarova-1995-cao-alumina-kems"},
            engine,
        )
        stolyarova_rows.extend(
            row
            for row in residuals
            if row.reference
            in stolyarova_1996_derived_pressures | stolyarova_1996_measured_pressures
            and row.key.rsplit("::", 1)[-1] == engine.value
        )
        unavailable_stolyarova_refs = {
            obs.observation_id
            for obs in observations.values()
            if obs.source_id
            in {"kems-053-stolyarova-1991", "stolyarova-1995-cao-alumina-kems"}
            and obs.admission.status is AdmissionStatus.REJECTED
            and obs.value.kind is ValueKind.UNAVAILABLE
            and isinstance(obs.identity, Identity)
            and score_module.rail_for_quantity(
                quantity_token(obs.identity),
                species_formula=obs.identity.species.formula,
            )
            is not None
        }
        assert unavailable_stolyarova_refs <= {
            row.reference for row in stolyarova_rows
        }
        expected_stolyarova_refs = {
            observation.observation_id
            for observation in score_module.comparison_candidates(filtered)
            if observation.source_id
            in {
                "kems-053-stolyarova-1991",
                "stolyarova-1995-cao-alumina-kems",
            }
        } | unavailable_stolyarova_refs | stolyarova_1996_derived_pressures | stolyarova_1996_measured_pressures
        assert {row.reference for row in stolyarova_rows} == expected_stolyarova_refs
        assert len(stolyarova_rows) == len(expected_stolyarova_refs)
        activity_rows = [
            row for row in stolyarova_rows if row.reference in stolyarova_activities
        ]
        derived_pressure_rows = [
            row
            for row in stolyarova_rows
            if row.reference in stolyarova_atomic_oxygen_pressures
        ]
        assert len(activity_rows) == 54
        assert len(derived_pressure_rows) == 9
        # 4e0819f6d and 3de591b81 type those oxygen columns quoted, so they
        # are not the model-derived residual slice. d170a39b8 pinned the
        # observation counts; the slice of this model-derived set is empty.
        stolyarova_1995_rows = [
            row
            for row in stolyarova_rows
            if row.reference in stolyarova_1995_derived_pressures
        ]
        assert len(stolyarova_1995_rows) == 0
        stolyarova_1996_rows = [
            row
            for row in stolyarova_rows
            if row.reference in stolyarova_1996_derived_pressures
        ]
        assert len(stolyarova_1996_rows) == 0
        stolyarova_1996_measured_rows = [
            row
            for row in stolyarova_rows
            if row.reference in stolyarova_1996_measured_pressures
        ]
        assert len(stolyarova_1996_measured_rows) == 55
        assert all(
            row.status is ResidualStatus.REFUSED for row in stolyarova_1996_measured_rows
        )
        assert all(not row.score_eligible for row in stolyarova_1996_measured_rows)
        assert all(
            observations[row.reference].evidence.class_.is_value
            and observations[row.reference].evidence.class_.value
            is EvidenceClass.QUOTED_ATTRIBUTED
            for row in stolyarova_1996_measured_rows
        )
        # Quoted oxygen is outside MEASURED_EVIDENCE, so the apparatus gate
        # (including effusion regime) does not apply. The rows still refuse
        # identity_incomplete.
        assert {
            row.refusal.reason
            for row in stolyarova_1996_measured_rows
            if row.refusal is not None
        } == {
            RefusalReason.IDENTITY_INCOMPLETE,
        }
        def _in_cell_effusion_refusal(row) -> bool:
            return (
                row.refusal is not None
                and row.refusal.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
                and row.refusal.detail.get("primary_check")
                == "in_cell_partial_pressure_sum"
            )

        for row in stolyarova_rows:
            assert not _in_cell_effusion_refusal(row)
            if row.refusal is None:
                assert row.numeric is not None
                assert any(
                    notice.kind is NoticeKind.UNVERIFIED_APPARATUS
                    and "regime unverified" in notice.reason
                    and notice.reason.startswith(
                        "apparatus_unverified:in_cell_partial_pressure_sum;"
                    )
                    for notice in row.notices
                )
        # t-1123a classifies the printed x(SiO2)=0.33/0.25 activity points as
        # two-phase bulk compositions. On a regenerated store their 12 rows
        # correctly refuse the single-liquid engine; the diagnostic headline
        # assertions above still exclude every model-derived row from measured
        # headlines. The store is intentionally not regenerated in this lane.
        class_s_activity_refs = {
            row.reference
            for row in activity_rows
            if any(
                notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
                and notice.band == score_module.TWO_PHASE_BULK_COMPOSITION_STATUS
                for notice in observations[row.reference].notices
            )
        }
        bulk_refused_activity_refs = {
            row.reference
            for row in activity_rows
            if row.refusal is not None
            and row.refusal.reason is RefusalReason.BULK_NOT_LIQUID_COMPOSITION
        }
        assert bulk_refused_activity_refs == class_s_activity_refs
        for row in activity_rows:
            if row.reference in class_s_activity_refs:
                continue
            assert not _in_cell_effusion_refusal(row)
            if row.refusal is None:
                assert row.numeric is not None
                assert row.score_eligible is False
                assert any(
                    notice.kind is NoticeKind.UNVERIFIED_APPARATUS
                    and "regime unverified" in notice.reason
                    for notice in row.notices
                )
            else:
                assert row.refusal.reason in {
                    RefusalReason.IDENTITY_INCOMPLETE,
                    RefusalReason.UNDERDETERMINED_APPARATUS,
                    RefusalReason.UNSUPPORTED,
                    RefusalReason.IDENTITY_UNKNOWN,
                    RefusalReason.EFFUSION_REGIME_UNVERIFIED,
                }
        assert any(
            score_module.FLAGGED_STRATUM_UNVERIFIED_APPARATUS
            in score_module.flagged_strata(row.notices)
            for row in activity_rows
        )
        assert all(not row.score_eligible for row in stolyarova_rows)
        assert all(row.status is ResidualStatus.REFUSED for row in stolyarova_1995_rows)


def test_kume_real_migrated_activity_scores_numeric_with_openimcc(
    tmp_path: Path,
) -> None:
    pytest.importorskip("openimcc", reason="openimcc is not importable")
    from tests.battery.test_migrate import _migrate_real_extract

    result = _migrate_real_extract(
        tmp_path, "kume-2000-cao-activities.yaml", write=True
    )
    work_id = next(iter(result.works))
    observation_id = next(
        observation_id
        for observation_id in result.observations
        if observation_id.endswith("::kume_2000_table2_sample_101")
    )
    context = load_score_context(
        tmp_path / "tree", sources=("kume-2000-cao-activities",)
    )
    reference = context.observations[observation_id]

    assert reference.identity.species.phase.is_value
    assert reference.identity.species.phase.value is Phase.L

    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        work_id=work_id,
    )
    residual = next(row for row in residuals if row.reference == observation_id)

    assert residual.score_eligible is False
    assert residual.refusal is None or (
        residual.refusal.reason is not RefusalReason.IDENTITY_INCOMPLETE
        or residual.refusal.detail.get("reason")
        != "fusion_source_reference_phase_unprinted"
    )
    assert any(
        notice.reason.startswith("reference_polymorph_inferred_stable_phase:")
        for notice in residual.notices
    )
    assert not any(
        notice.reason == "fusion_source_reference_phase_unprinted"
        for notice in residual.notices
    )
    # t-1225 supports this Table 2 method, so no apparatus warning is expected.
    assert not any(
        notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        for notice in residual.notices
    )


def test_ms2000_admitted_alkali_activities_score_with_liquid_sample_phase(
    tmp_path: Path,
) -> None:
    from tests.battery.test_migrate import _migrate_real_extract
    from simulator.battery.validity import comparison_method_cell_constant_cancels

    _migrate_real_extract(
        tmp_path,
        "kems-ms2000-044.yaml",
        write=True,
        use_repository_index_row=True,
    )
    context = load_score_context(
        tmp_path / "tree",
        sources=("kems-ms2000-044",),
    )
    alkali_rows = {
        observation.observation_id: observation
        for observation in context.observations.values()
        if observation.source_id == "kems-ms2000-044"
        and isinstance(observation.identity, Identity)
        and quantity_token(observation.identity) is Quantity.ACTIVITY
        and observation.identity.species.formula in {"Na2O", "K2O"}
        and observation.admission.status is AdmissionStatus.ADMITTED
        and observation.evidence.class_.is_value
        and observation.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
    }
    assert len(alkali_rows) == 24
    assert Counter(
        context.observations[key].identity.species.formula for key in alkali_rows
    ) == {"Na2O": 12, "K2O": 12}
    assert all(
        observation.identity.species.phase.is_value
        and observation.identity.species.phase.value is Phase.L
        and comparison_method_cell_constant_cancels(observation.provenance)
        for observation in alkali_rows.values()
    )

    def predict_same_activity(engine, point, *, handles, experiment):
        return EnginePrediction(
            engine=engine,
            channel=score_mod.ENGINE_CHANNELS[engine],
            execution=Execution(
                state=ExecutionState.PRODUCED,
                call_evidence="test:reported-activity",
            ),
            value=point.value.point,
            unit=QUANTITY_UNITS[Quantity.ACTIVITY],
            authority=Authority.CERTIFIED,
            coefficient_sources=_openimcc_activity_sources(),
            lineage_complete=True,
            identity=point.identity,
        )

    experiment = context.experiments[
        next(iter(alkali_rows.values())).experiment_id
    ]
    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        work_id=experiment.work_id,
        rail=Rail.MELT_ACTIVITY,
        predict=predict_same_activity,
    )
    scored_rows = [row for row in residuals if row.reference in alkali_rows]
    assert len(scored_rows) == 24
    assert {row.reference for row in scored_rows} == set(alkali_rows)
    for row in scored_rows:
        observation = alkali_rows[row.reference]
        if observation.identity.species.formula == "Na2O":
            F.assert_reprint_refusal(row, observation, "primary_missing")
    scored_rows = [row for row in scored_rows if row.numeric is not None]
    assert len(scored_rows) == 12
    assert all(
        row.numeric.value == 0
        and row.numeric.decision_band is not None
        and row.numeric.decision_band.band_basis == "row_printed"
        and row.status is ResidualStatus.MATCH
        for row in scored_rows
    )
    assert all(
        any(notice.kind is NoticeKind.UNVERIFIED_APPARATUS for notice in row.notices)
        for row in scored_rows
    )


def test_allibert_xcao_0_80_rows_refuse_bulk_not_liquid_composition(tmp_path: Path) -> None:
    """Printed 'CaO + melt' is the two-phase marker. The scorer does not stamp it liquid."""

    from simulator.battery.identity import quantity_token
    from simulator.battery.score import compile_residual
    from tests.battery.test_migrate import _migrate_real_extract

    result = _migrate_real_extract(tmp_path, "kems-051-allibert-1981.yaml")
    rows = []
    for observation in result.observations.values():
        if observation.source_id != "kems-051-allibert-1981":
            continue
        if quantity_token(observation.identity) is not Quantity.ACTIVITY:
            continue
        if str(getattr(observation.locator, "table", None)) != "II":
            continue
        holders = [observation.identity.composition]
        holders.append((observation.point_conditions or {}).get("composition"))
        cao = None
        for holder in holders:
            state = getattr(holder, "state", holder)
            if state is None or not getattr(state, "is_value", False) or state.value is None:
                continue
            cao = next(
                (amount for name, amount in state.value.components if name == "CaO"),
                None,
            )
            if cao is not None:
                break
        if cao is None:
            continue
        if cao == Decimal("0.8"):
            rows.append(observation)
    assert len(rows) == 2
    assert {observation.identity.species.formula for observation in rows} == {
        "CaO",
        "Al2O3",
    }

    def predict_must_not_run(*args, **kwargs):
        raise AssertionError("two-phase bulk row reached the engine")

    context = ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations={observation.observation_id: observation for observation in rows},
        extract_review={"kems-051-allibert-1981": "reviewed"},
    )
    for observation in rows:
        assert observation.identity.species.phase.is_unknown
        assert "bulk_composition_in_two_phase_region" in (
            observation.identity.species.phase.reason or ""
        )
        for engine in (Engine.OPENIMCC,):
            residual, _candidate = compile_residual(
                observation,
                engine,
                context=context,
                predict=predict_must_not_run,
            )
            assert residual.status is ResidualStatus.REFUSED
            assert residual.numeric is None
            assert residual.refusal is not None
            assert (
                residual.refusal.reason
                is RefusalReason.BULK_NOT_LIQUID_COMPOSITION
            )


def test_sole_typed_bench_without_recorded_link_is_not_adopted() -> None:
    """An unlinked bench stays unknown while the melt-only closure is flagged."""
    from simulator.battery.enums import BenchIdentityBasis, CellMaterial
    from simulator.battery.records import Bench, BenchIdentity

    experiment = F.kems_experiment()
    assert experiment.bench_id is None
    bench = Bench(
        id="sole-w",
        work_id=experiment.work_id or "work-1",
        identity=BenchIdentity(
            BenchIdentityBasis.INFERRED_FROM_EMBEDDED_EVIDENCE,
            reason="test fixture",
        ),
        cell_materials=(F.located(CellMaterial.W),),
    )
    composition = Composition(
        basis="ordered_complete_mole_inventory",
        components=(("K2O", Decimal("0.2")), ("SiO2", Decimal("0.8"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    ident = replace(
        _partial_identity(),
        composition=State.of(composition),
        species=Species("K", Phase.G),
        fO2_Pa=State.unknown("no fO2 printed"),
    )
    reference = F.observation(
        "unlinked-sole-bench",
        experiment.experiment_id,
        ident,
        Decimal("1e-6"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="sole-bench-work",
    )
    context = replace(
        _context(F.work(), experiment, reference, review="reviewed"),
        benches={bench.id: bench},
    )
    residual, _candidate = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=context,
    )
    assert residual.refusal is None
    assert residual.numeric is not None
    assert any(
        notice.kind is NoticeKind.REACTIVE_CELL_NOT_MODELLED
        and '"cell_material":[]' in notice.reason
        for notice in residual.notices
    )
    assert any(
        notice.reason == (
            "fo2_tier=3; physics_rung=3:congruent_effusion_balance; "
            "route=effusion_oxygen_balance"
        )
        for notice in residual.notices
    )


def _cell_material_score_case(material, inference):
    from simulator.battery.enums import BenchIdentityBasis
    from simulator.battery.records import Bench, BenchIdentity

    bench_id = f"cell-{material.value}"
    experiment = replace(F.kems_experiment(), bench_id=bench_id)
    reference = F.observation(
        f"{bench_id}-row",
        experiment.experiment_id,
        replace(
            _partial_identity(),
            species=Species("K", Phase.G),
            total_pressure_Pa=State.of(Decimal("1e-6")),
        ),
        Decimal("1e-6"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="test-kems",
    )
    fo2_inference = Derivation(
        relation="inferred fO2 from oxygen balance",
        inputs=("printed oxygen-bearing species",),
        parameters=(),
        output_unit="Pa",
    )
    reference = replace(
        reference,
        point_conditions={
            **(reference.point_conditions or {}),
            "fO2_Pa": Located(
                State.of(Decimal("1e-8")),
                locator=F.loc(page=18, paragraph="Results"),
                inference=fo2_inference,
            ),
        },
    )
    bench = Bench(
        id=bench_id,
        work_id=experiment.work_id or "work-1",
        identity=BenchIdentity(
            BenchIdentityBasis.INFERRED_FROM_EMBEDDED_EVIDENCE,
            reason="cell material fixture",
        ),
        cell_materials=(F.located(material),)
        if inference is None
        else (
            Located(
                State.of(material),
                locator=F.loc(page=18, paragraph="Results"),
                inference=inference,
            ),
        ),
    )
    context = replace(
        _context(F.work(), experiment, reference, review="reviewed"),
        benches={bench.id: bench},
    )
    prediction = lambda engine, identity, **kwargs: EnginePrediction(
        engine=engine,
        channel=engine.value,
        execution=Execution(state=ExecutionState.PRODUCED, call_evidence="test:predict"),
        value=Decimal("1e-6"),
        unit="Pa",
        authority=Authority.CERTIFIED,
        coefficient_sources=("test",),
        lineage_complete=True,
        identity=getattr(identity, "identity", identity),
    )
    return reference, context, bench, prediction


def test_unlinked_knudsen_row_keeps_closure_with_assumption_notice(monkeypatch) -> None:
    from simulator.battery.enums import CellMaterial
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    reference, context, bench, _ = _cell_material_score_case(CellMaterial.W, None)
    reference = replace(
        reference,
        identity=replace(
            reference.identity,
            composition=State.of(
                Composition(
                    basis="printed_mole_fraction",
                    amount_basis=AmountBasis.MOLE_FRACTION,
                    components=(("CaO", Decimal("0.6")), ("SiO2", Decimal("0.4"))),
                )
            ),
        ),
    )
    requests = []
    request_type = battery.Po2Request

    def capture_request(**kwargs):
        request = request_type(**kwargs)
        requests.append(request)
        return request

    monkeypatch.setattr(battery, "Po2Request", capture_request)
    monkeypatch.setattr(
        battery,
        "open_battery_engine",
        lambda name: battery.EngineHandle(
            name=name,
            backend=None,
            available=False,
            unavailable_reason="test unavailable",
            takes_fo2=False,
            supports_intrinsic_fo2=True,
        ),
    )
    prediction = predict_with_engine(
        Engine.OPENIMCC,
        reference,
        experiment=context.experiments[reference.experiment_id],
        bench=bench,
    )
    closure_requests = [
        request for request in requests
        if request.mode == battery.PO2_OXYGEN_BALANCE_EFFUSION
    ]
    assert len(closure_requests) == 1
    assert closure_requests[0].cell_material == "W"
    assert closure_requests[0].po2_bar is None
    assert not any(request.mode == battery.PO2_COMMANDED for request in requests)
    assert any(
        notice.kind is NoticeKind.INPUT_OMITTED
        and notice.reason == (
            "predict-and-flag substitution: congruent vapour-only zero-storage closure; "
            "source_oxygen_fallback=lineage_untyped"
        )
        for notice in prediction.notices
    )


def _migrated_stolyarova_cell_context(tmp_path: Path) -> ScoreContext:
    from simulator.battery.migrate import Migrator, write_outputs

    fixture = (
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "battery"
        / "stolyarova-1996-inferred-cell.yaml"
    )
    root = tmp_path / "stolyarova-store"
    extract_dir = root / "data" / "literature" / "extracts"
    extract_dir.mkdir(parents=True)
    shutil.copyfile(fixture, extract_dir / fixture.name)

    migrator = Migrator(root, index={}, aliases={})
    migrator.migrate_extracts()
    migrator.finalize()
    write_outputs(migrator.result, root)
    context = load_score_context(root)
    review = dict(context.extract_review)
    review["stolyarova-1996-cao-alumina-silica-kems"] = "reviewed"
    return replace(context, extract_review=review)


@pytest.mark.parametrize(
    "record_form",
    (
        "bench.cell_materials[0]",
        "bench.cell_material_and_liner",
        "experiment.apparatus.cell_material_and_liner",
    ),
)
def test_inferred_cell_material_is_noticed_in_each_record_form(record_form: str) -> None:
    from simulator.battery.enums import CellMaterial
    from simulator.battery.records import Apparatus
    from simulator.battery.score import _cell_apparatus_inference_notices

    inference = Derivation(
        relation="extract_inference",
        inputs=("inferred=true", "Mo ions identify the cell material"),
        parameters=(),
        output_unit="as_published",
    )
    reference, context, bench, _prediction = _cell_material_score_case(
        CellMaterial.MO, inference
    )
    experiment = context.experiments[reference.experiment_id]
    if record_form == "bench.cell_material_and_liner":
        bench = replace(
            bench,
            cell_materials=None,
            cell_material_and_liner=Located(State.of("Mo"), inference=inference),
        )
    elif record_form == "experiment.apparatus.cell_material_and_liner":
        bench = replace(bench, cell_materials=None)
        experiment = replace(
            experiment,
            apparatus=Apparatus(
                cell_material_and_liner=Located(State.of("Mo"), inference=inference)
            ),
        )

    notices = _cell_apparatus_inference_notices(reference, experiment, bench)
    notice = next(item for item in notices if item.kind is NoticeKind.CELL_MATERIAL_INFERRED)
    assert json.loads(notice.reason.partition(":")[2])["field"] == record_form


def test_stolyarova_partial_pressure_species_phase_follows_the_printed_field(
    tmp_path: Path,
) -> None:
    """The fixture's melt string names the condensed source, not the Al vapour."""

    context = _migrated_stolyarova_cell_context(tmp_path)
    reference = next(
        item
        for item in context.observations.values()
        if isinstance(item.identity, Identity)
        and quantity_token(item.identity) is Quantity.P_PARTIAL
        and item.evidence.class_.is_value
        and item.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
    )
    assert reference.identity.species.formula == "Al"
    assert reference.identity.species.phase.value is Phase.G
    assert reference.derivation is not None
    assert "condensed source" in reference.derivation.relation


def test_real_stolyarova_cell_passes_mo_gate_and_scores_with_notice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.enums import CellMaterial
    from simulator.battery.score import predict_with_engine
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    context = _migrated_stolyarova_cell_context(tmp_path)
    reference = next(
        item
        for item in context.observations.values()
        if isinstance(item.identity, Identity)
        and quantity_token(item.identity) is Quantity.P_PARTIAL
        and item.evidence.class_.is_value
        and item.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
    )
    experiment = context.experiments[reference.experiment_id]
    assert experiment.bench_id is not None
    bench = context.benches[experiment.bench_id]
    material = bench.cell_materials[0]
    assert material.state.value is CellMaterial.MO
    assert material.inference is not None
    assert material.inference.relation == "extract_inference"
    assert material.inference.inputs[0] == "inferred=true"

    # Stolyarova does not publish orifice geometry. Supply valid test geometry
    # so this integration case reaches prediction and residual scoring.
    ordinary_kems = F.kems_experiment(
        experiment.experiment_id, experiment.work_id or "work-1"
    )
    experiment = replace(
        experiment,
        apparatus=ordinary_kems.apparatus,
        pressure_environment=ordinary_kems.pressure_environment,
    )
    engine_handle = battery.EngineHandle(
        name=Engine.OPENIMCC.value,
        backend=object(),
        available=True,
        unavailable_reason=None,
        takes_fo2=False,
        supports_intrinsic_fo2=True,
        identity={"version": "test"},
    )
    prediction_inputs = []

    def fake_equilibrate(_handle, pot, *, temperature_K, po2, **_kwargs):
        prediction_inputs.append(po2)
        return battery.EquilibrateCell(
            pot_id=pot.pot_id,
            engine=Engine.OPENIMCC.value,
            temperature_K=temperature_K,
            po2=po2,
            status="ok",
            refusal_reason=None,
            engine_status="ok",
            engine_reason=None,
            melt_activities={},
            gas_partial_pressures_Pa={
                reference.identity.species.formula: float(reference.value.point)
            },
            liquid_fraction=1.0,
            wall_s=0.0,
            cpu_s=0.0,
            hostname="test",
        )

    monkeypatch.setattr(battery, "open_battery_engine", lambda _name: engine_handle)
    monkeypatch.setattr(battery, "equilibrate_cell", fake_equilibrate)
    prediction = predict_with_engine(
        Engine.OPENIMCC,
        reference,
        experiment=experiment,
        bench=bench,
    )
    assert reference.identity.species.phase.value is Phase.G
    assert len(prediction_inputs) == 1
    assert prediction_inputs[0].cell_material == "Mo"
    liquid = replace(
        reference,
        identity=replace(
            reference.identity,
            species=replace(reference.identity.species, phase=State.of(Phase.L)),
        ),
    )
    refused = predict_with_engine(
        Engine.OPENIMCC,
        liquid,
        experiment=experiment,
        bench=bench,
    )
    assert len(prediction_inputs) == 1
    assert refused.refusal_reason is RefusalReason.IDENTITY_MISMATCH
    assert refused.refusal_detail["reason"] == (
        "partial-pressure-condensed-species-not-on-gas-map"
    )
    assert refused.refusal_detail["observation_basis"] == "Al(l)"

    # This legacy extract leaves several identity axes unresolved. Use a typed
    # KEMS scoring identity for the residual while keeping the migrated row id,
    # measured value, and inferred bench unchanged.
    reference = replace(
        reference,
        identity=replace(
            _partial_identity(),
            species=Species("K", Phase.G),
            temperature_K=reference.identity.temperature_K,
            total_pressure_Pa=State.of(Decimal("1e-6")),
        ),
        point_conditions={
            **(reference.point_conditions or {}),
            "fO2_Pa": Located(
                State.of(Decimal("1e-8")),
                locator=F.loc(page=18, paragraph="Results"),
                inference=Derivation(
                    relation="inferred fO2 from oxygen balance",
                    inputs=("printed oxygen-bearing species",),
                    parameters=(),
                    output_unit="Pa",
                ),
            ),
        },
    )
    prediction = replace(prediction, identity=reference.identity)

    context = replace(
        context,
        experiments={**context.experiments, experiment.experiment_id: experiment},
    )
    band = DecisionBand(Decimal("0.2"), "dimensionless", "clean KEMS band")
    residual, _ = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=context,
        prediction=prediction,
        derived_band=band,
    )
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.numeric.decision_band is None
    assert residual.refusal is not None
    assert residual.refusal.detail["reason"] == "unparseable_printed_uncertainty"
    assert residual.score_eligible is False
    assert any(
        item.kind is NoticeKind.CELL_MATERIAL_INFERRED
        for item in residual.notices
    )
    strata = flagged_stratum_payloads(
        (residual_to_plain(residual),), (Engine.OPENIMCC,)
    )
    assert strata[0]["stratum"] == "cell-material-inferred"




def test_inferred_mo_cell_scores_and_is_visible_on_residual_row() -> None:
    from simulator.battery.enums import CellMaterial

    inference = Derivation(
        relation="inferred from printed Mo oxide ions",
        inputs=("Mo+;MoO+;MoO2+;MoO3+",),
        parameters=(),
        output_unit="cell material",
    )
    reference, context, bench, prediction = _cell_material_score_case(
        CellMaterial.MO, inference
    )
    clean_exp = replace(
        context.experiments[reference.experiment_id],
        experiment_id="clean-for-score",
        bench_id="clean-pt",
    )
    clean_rows = tuple(
        replace(
            reference,
            observation_id=f"clean-for-score-{index}",
            experiment_id=clean_exp.experiment_id,
            value=Value.point_of(value),
        )
        for index, value in enumerate((Decimal("1e-6"), Decimal("2e-6")))
    )
    clean_bench = replace(
        bench,
        id="clean-pt",
        cell_materials=(F.located(CellMaterial.PT),),
    )
    context = replace(
        context,
        observations={
            **context.observations,
            **{row.observation_id: row for row in clean_rows},
        },
        experiments={**context.experiments, clean_exp.experiment_id: clean_exp},
        benches={**context.benches, clean_bench.id: clean_bench},
    )

    residual, _candidate = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=context,
        predict=prediction,
    )

    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.numeric.decision_band is None
    assert residual.score_eligible is False
    assert "not_flagged_stratum" in residual.exclusions
    notice = next(
        item for item in residual.notices
        if item.kind is NoticeKind.CELL_MATERIAL_INFERRED
    )
    payload = residual_to_plain(residual)
    serialized_notice = next(
        item for item in payload["notices"]
        if item["kind"] == NoticeKind.CELL_MATERIAL_INFERRED.value
    )
    evidence = json.loads(notice.reason.partition(":")[2])
    assert evidence["field"] == "bench.cell_materials[0]"
    assert evidence["inference"]["relation"] == "inferred from printed Mo oxide ions"
    assert evidence["locator"]["page"] == 18
    assert serialized_notice["reason"] == notice.reason
    from simulator.battery.score import flagged_stratum_payloads

    report_strata = flagged_stratum_payloads((payload,), (Engine.OPENIMCC,))
    assert report_strata == [
        {
            "stratum": "cell-material-inferred",
            "rail": Rail.VAPOUR.value,
            "engine": Engine.OPENIMCC.value,
            "n": 1,
            "median_dex": "0",
            "rms_dex": "0",
        }
    ]




@pytest.mark.parametrize(
    "relation", ("mm_to_m", "cm_to_m", "identity:m", "extract_inference")
)
@pytest.mark.parametrize("field", ("orifice_area_m2", "orifice_diameter_m"))
def test_derived_apparatus_convenience_value_does_not_raise_inference_notice(
    relation: str,
    field: str,
) -> None:
    from simulator.battery.records import ApparatusGeometry
    from simulator.battery.score import _cell_apparatus_inference_notices

    reference = F.observation(
        "converted-orifice",
        "converted-kems",
        _partial_identity(),
        Decimal("1e-6"),
    )
    conversion = Derivation(
        relation=relation,
        inputs=("printed orifice geometry",),
        parameters=(),
        output_unit="m" if field == "orifice_diameter_m" else "m2",
    )
    area = replace(F.located(Decimal("1e-6")), inference=conversion)
    experiment = replace(
        F.kems_experiment("converted-kems"),
        apparatus=replace(
            F.kems_experiment("converted-kems").apparatus,
            geometry=ApparatusGeometry(**{field: area}),
        ),
    )
    assert _cell_apparatus_inference_notices(reference, experiment, None) == ()


def test_noninferred_cell_material_has_no_inference_notice() -> None:
    from simulator.battery.enums import CellMaterial

    reference, context, _bench, prediction = _cell_material_score_case(
        CellMaterial.MO, None
    )

    residual, _candidate = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=context,
        predict=prediction,
    )

    assert residual.status is not ResidualStatus.REFUSED
    assert residual.numeric is not None
    assert not any(
        item.kind is NoticeKind.CELL_MATERIAL_INFERRED
        for item in residual.notices
    )


def test_derived_effusion_knudsen_number_does_not_raise_apparatus_notice() -> None:
    from simulator.battery.enums import CellMaterial

    reference, context, _bench, prediction = _cell_material_score_case(
        CellMaterial.MO, None
    )
    inference = Derivation(
        relation="inferred orifice Knudsen number",
        inputs=("printed free-molecular description",),
        parameters=(),
        output_unit="dimensionless",
    )
    experiment = context.experiments[reference.experiment_id]
    regime = replace(
        experiment.pressure_environment.regime,
        knudsen_number_orifice=Located(
            State.of(Value.point_of(Decimal("20"))),
            locator=F.loc(page=18, paragraph="Results"),
            inference=inference,
        ),
    )
    experiment = replace(
        experiment,
        pressure_environment=replace(experiment.pressure_environment, regime=regime),
    )
    context = replace(context, experiments={experiment.experiment_id: experiment})

    residual, _candidate = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=context,
        predict=prediction,
    )

    assert not any(
        item.kind is NoticeKind.CELL_MATERIAL_INFERRED
        for item in residual.notices
    )


def test_inferred_nonmodelled_cell_predicts_with_reactive_notice() -> None:
    from simulator.battery.enums import CellMaterial
    from simulator.battery.records import union_notices
    from simulator.battery.score import _cell_oxygen_not_modelled_notice

    reference, context, bench, prediction = _cell_material_score_case(
        CellMaterial.TA,
        Derivation(
            relation="inferred tantalum cell",
            inputs=("printed Ta ion",),
            parameters=(),
            output_unit="cell material",
        ),
    )
    # Injected prediction carries the production reactive-cell notice.
    def predict(engine, obs, **kwargs):
        base = prediction(engine, obs, **kwargs)
        return replace(
            base,
            notices=union_notices(
                base.notices,
                (
                    _cell_oxygen_not_modelled_notice(
                        Quantity.P_PARTIAL, bench.cell_materials
                    ),
                ),
            ),
        )

    residual, _candidate = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=context,
        predict=predict,
    )

    assert residual.refusal is None or residual.refusal.detail.get("reason") != (
        "reactive_cell_oxygen_reservoir"
    )
    assert any(
        item.kind is NoticeKind.CELL_MATERIAL_INFERRED
        for item in residual.notices
    )
    assert any(
        item.kind is NoticeKind.REACTIVE_CELL_NOT_MODELLED
        or "reactive cell: oxygen balance of the cell not modelled" in item.reason
        for item in residual.notices
    )


def test_score_store_refuses_synthetic_unknown_reference_activity_point() -> None:
    work = F.work("unknown-activity-reference-fixture")
    experiment = F.tabulation_experiment(
        "unknown-activity-reference-experiment", work.work_id
    )
    identity = replace(
        F.activity_identity(formula="CaO"),
        reference_state=State.unknown("source reference state not printed"),
    )
    observation = F.observation(
        "unknown-activity-reference-fixture::activity",
        experiment.experiment_id,
        identity,
        Decimal("0.42"),
        source_id=work.work_id,
    )
    observation = replace(
        observation,
        evidence=replace(
            observation.evidence,
            class_=State.unknown("method class not established"),
        ),
    )
    context = _context(work, experiment, observation)

    def no_prediction(*args, **kwargs):
        pytest.fail("unknown activity reference state must refuse before prediction")

    residuals, _ = score_store(
        context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        include_diagnostics=True,
        predict=no_prediction,
    )

    assert len(residuals) == 1
    residual = residuals[0]
    assert residual.reference == observation.observation_id
    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_UNKNOWN
    assert residual.refusal.detail["reason"] == "activity_reference_state_unknown"
    assert residual.refusal.detail["fields"] == ["reference_state"]


def _migrated_extract_context(*extract_names: str) -> ScoreContext:
    from simulator.battery.migrate import Migrator

    root = Path(__file__).resolve().parents[2]
    migrator = Migrator(root)
    for extract_name in extract_names:
        migrator._migrate_extract(root / "data/literature/extracts" / extract_name)
    return ScoreContext(
        works=migrator.result.works,
        experiments=migrator.result.experiments,
        observations=migrator.result.observations,
        benches=migrator.result.benches,
        root=root,
    )


def test_score_store_refuses_unavailable_stolyarova_figure_only_rows() -> None:
    source_id = "stolyarova-1996-cao-alumina-silica-kems"
    context = _migrated_extract_context(f"{source_id}.yaml")
    figure_row_keys = {
        "stolyarova_1996_fig1_al2o3_activity_figure_only",
        "stolyarova_1996_fig1_cao_activity_figure_only",
        "stolyarova_1996_fig1_sio2_activity_figure_only",
        "stolyarova_1996_fig2_al2o3_activity_figure_only",
        "stolyarova_1996_fig2_cao_activity_figure_only",
        "stolyarova_1996_fig2_sio2_activity_figure_only",
    }
    figure_rows = tuple(
        obs
        for obs in context.observations.values()
        if obs.source_id == source_id
        and obs.observation_id.partition("::")[2] in figure_row_keys
    )
    assert {
        obs.observation_id.partition("::")[2] for obs in figure_rows
    } == figure_row_keys
    assert all(
        obs.locator.figure in {"1", "2"} for obs in figure_rows
    )
    assert all(
        obs.evidence.class_.value is EvidenceClass.FIGURE_ONLY for obs in figure_rows
    )
    assert all(
        obs.admission.status is AdmissionStatus.REJECTED for obs in figure_rows
    )
    assert all(obs.value.kind is ValueKind.UNAVAILABLE for obs in figure_rows)
    assert all(
        obs.value.unavailable_reason == "figure_not_digitized" for obs in figure_rows
    )
    figure_context = replace(
        context,
        observations={obs.observation_id: obs for obs in figure_rows},
        origins={
            obs.observation_id: context.origins[obs.observation_id]
            for obs in figure_rows
            if obs.observation_id in context.origins
        },
    )
    residuals, _ = score_store(
        figure_context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        include_diagnostics=True,
    )

    assert {residual.reference for residual in residuals} == {
        obs.observation_id for obs in figure_rows
    }
    for residual in residuals:
        assert residual.status is ResidualStatus.REFUSED
        assert residual.numeric is None
        assert residual.score_eligible is False
        refusal = residual.refusal
        assert refusal is not None
        assert refusal.reason is RefusalReason.METRIC_DOMAIN
        assert refusal.detail == {
            "reason": "figure_not_digitized",
            "value_kind": ValueKind.UNAVAILABLE.value,
        }


def test_score_store_refuses_rejected_unavailable_stolyarova_rows_by_state() -> None:
    from simulator.battery.score import comparison_candidates, rail_for_quantity

    context = _migrated_extract_context(
        "kems-053-stolyarova-1991.yaml",
        "stolyarova-1995-cao-alumina-kems.yaml",
    )

    root = context.root
    expected_row_keys = {
        "stolyarova_1991_gibbs_integral_energy_fig3::points:h=cd704583d7d4",
        "stolyarova_1991_gibbs_integral_energy_fig3::points:h=a5d8822cf03d",
        "stolyarova_1991_gibbs_integral_energy_fig3::points:h=cc225cf7fcf4",
        "stolyarova_1991_gibbs_integral_energy_fig3::points:h=90a9faf3168d",
        "stolyarova_1991_gibbs_integral_energy_fig3::points:h=3f4c707e2ac9",
        "stolyarova_1995_cao_activity_fig1_figure_only",
        "stolyarova_1995_alumina_activity_fig1_figure_only",
    }
    observations = {
        observation.observation_id: observation
        for observation in context.observations.values()
        if observation.observation_id.partition("::")[2] in expected_row_keys
    }
    assert {key.partition("::")[2] for key in observations} == expected_row_keys
    context = replace(context, observations=observations)
    assert not {
        observation.observation_id
        for observation in comparison_candidates(context)
    } & observations.keys()

    def prediction_must_not_run(*_args, **_kwargs):
        pytest.fail("unavailable observations must refuse before prediction")

    residuals, _candidates = score_store(
        context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        predict=prediction_must_not_run,
    )
    assert {residual.reference for residual in residuals} == observations.keys()
    for residual in residuals:
        observation = observations[residual.reference]
        expected_rail = (
            Rail.MELT_ACTIVITY
            if observation.source_id == "stolyarova-1995-cao-alumina-kems"
            else Rail.THERMOCHEMISTRY
        )
        assert observation.admission.status is AdmissionStatus.REJECTED
        assert observation.value.kind is ValueKind.UNAVAILABLE
        assert rail_for_quantity(
            quantity_token(observation.identity),
            species_formula=observation.identity.species.formula,
        ) is expected_rail
        assert residual.status is ResidualStatus.REFUSED
        assert residual.numeric is None
        assert residual.score_eligible is False
        assert residual.rail is expected_rail
        assert residual.refusal is not None
        assert residual.refusal.reason is RefusalReason.METRIC_DOMAIN
        assert residual.refusal.detail == {
            "reason": observation.value.unavailable_reason,
            "value_kind": ValueKind.UNAVAILABLE.value,
        }


def test_score_store_records_each_in_scope_observation_in_small_fixture() -> None:
    work = F.work("score-drop-fixture")
    experiment = F.tabulation_experiment(
        "score-drop-fixture-experiment", work.work_id
    )
    activity_identity = replace(
        F.activity_identity(formula="CaO"),
        reference_state=State.unknown("source reference state not printed"),
    )
    activity = F.observation(
        "score-drop-fixture::activity",
        experiment.experiment_id,
        activity_identity,
        Decimal("0.42"),
        evidence=EvidenceClass.MEASURED_REDUCED,
        source_id=work.work_id,
    )
    activity = replace(
        activity,
        evidence=replace(
            activity.evidence,
            class_=State.unknown("unmapped method_class measured_reduced"),
        ),
    )
    figure_identity = replace(
        activity_identity,
        quantity=State.unknown("unsupported quantity 'CaO_activity_figure_only'"),
    )
    figure = F.observation(
        "score-drop-fixture::figure-only",
        experiment.experiment_id,
        figure_identity,
        Decimal("0"),
        evidence=EvidenceClass.FIGURE_ONLY,
        admission=AdmissionStatus.REJECTED,
        source_id=work.work_id,
    )
    figure = replace(
        figure,
        value=Value(
            kind=ValueKind.CATEGORICAL,
            categorical="bound_not_point_ordering",
        ),
    )
    context = _context(work, experiment, activity, figure)

    def no_prediction(*args, **kwargs):
        pytest.fail("fixture observations must refuse before prediction")

    residuals, _ = score_store(
        context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        include_diagnostics=True,
        predict=no_prediction,
    )

    records_by_reference = Counter(row.reference for row in residuals)
    assert records_by_reference.keys() == {activity.observation_id, figure.observation_id}
    assert all(records_by_reference[obs.observation_id] >= 1 for obs in (activity, figure))


def test_transition_temperature_refuses_before_generic_engine_pot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.diagnostic_helpers.binary_pot_battery import (
        EngineHandle,
        EquilibrateCell,
    )

    identity = replace(
        F.activity_identity(
            formula="CaO",
            component_basis="CaO",
            composition=Composition(
                basis="ordered_complete_mole_inventory",
                components=(("SiO2", Decimal("0.5")), ("CaO", Decimal("0.5"))),
                amount_basis=AmountBasis.MOLE_FRACTION,
            ),
        ),
        quantity=Quantity.TRANSITION_TEMPERATURE,
        subtype=State.of("liquidus"),
    )
    reference = F.observation(
        "transition-temperature-generic-fallthrough",
        F.tabulation_experiment().experiment_id,
        identity,
        Decimal("1673.15"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    opened: list[str] = []
    pots = []

    def open_probe_engine(name: str) -> EngineHandle:
        opened.append(name)
        return EngineHandle(
            name=name,
            backend=object(),
            available=True,
            unavailable_reason=None,
            takes_fo2=False,
            supports_intrinsic_fo2=True,
        )

    def equilibrate_probe(handle, pot, **kwargs):
        pots.append(pot)
        return EquilibrateCell(
            pot_id="transition-probe",
            engine=handle.name,
            temperature_K=kwargs["temperature_K"],
            po2=kwargs["po2"],
            status="ok",
            refusal_reason=None,
            engine_status="ok",
            engine_reason=None,
            melt_activities={"CaO": 0.25},
            gas_partial_pressures_Pa={},
            liquid_fraction=1.0,
            wall_s=0.0,
            cpu_s=0.0,
            hostname="test",
        )

    monkeypatch.setattr(battery, "open_battery_engine", open_probe_engine)
    monkeypatch.setattr(battery, "equilibrate_cell", equilibrate_probe)
    from simulator.battery import score as score_module

    parsed_formulas: list[str] = []
    parse_formula = score_module.parse_species_formula

    def track_formula_parse(formula: str, *, species: Species | None = None):
        parsed_formulas.append(formula)
        return parse_formula(formula, species=species)

    monkeypatch.setattr(score_module, "parse_species_formula", track_formula_parse)

    predictions = {
        engine: predict_with_engine(engine, reference)
        for engine in score_module.SCORE_ENGINE_SET
    }

    assert opened == []
    assert pots == []
    assert parsed_formulas == []
    prediction = predictions[Engine.OPENIMCC]
    assert prediction.value is None
    assert prediction.unit is None
    assert prediction.coefficient_sources == ()
    assert prediction.execution.state is ExecutionState.UNSUPPORTED
    assert prediction.refusal_reason is RefusalReason.UNSUPPORTED
    assert prediction.refusal_detail == {
        "reason": "quantity_not_predicted",
        "quantity": Quantity.TRANSITION_TEMPERATURE.value,
    }


    for prediction in predictions.values():
        assert prediction.value is None
        assert prediction.unit is None
        assert prediction.execution.state is ExecutionState.UNSUPPORTED
        assert prediction.refusal_reason is RefusalReason.UNSUPPORTED
        assert prediction.refusal_detail == {
            "reason": "quantity_not_predicted",
            "quantity": Quantity.TRANSITION_TEMPERATURE.value,
        }

    monkeypatch.setattr(
        score_module,
        "_ENGINE_CELL_PREDICTED_QUANTITIES",
        score_module._ENGINE_CELL_PREDICTED_QUANTITIES
        | {Quantity.TRANSITION_TEMPERATURE},
    )
    prediction = predict_with_engine(Engine.OPENIMCC, reference)

    assert len(opened) == 1
    assert len(pots) == 1
    assert "CaO" in parsed_formulas
    assert prediction.value is None
    assert prediction.unit is None
    assert prediction.refusal_reason is RefusalReason.UNSUPPORTED
    assert prediction.refusal_detail == {
        "reason": "quantity_not_predicted",
        "quantity": Quantity.TRANSITION_TEMPERATURE.value,
    }


@pytest.mark.parametrize(
    "quantity",
    [Quantity.ENTHALPY_OF_FUSION, Quantity.ENTROPY_OF_FUSION],
)
def test_fusion_quantities_are_cleanly_refused_by_engine_scorer(quantity) -> None:
    from simulator.battery.score import rail_for_quantity, score_store

    experiment = F.tabulation_experiment(
        experiment_id="fusion-exp", work_id="fusion-work"
    )
    identity = Identity(
        quantity=quantity,
        species=Species("Na", Phase.CR),
        temperature_K=State.of(Decimal("1200")),
        subtype=State.of("solid_to_liquid"),
    )
    observation = F.observation(
        f"fusion::{quantity.value}",
        experiment.experiment_id,
        identity,
        Decimal("12"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-fusion",
    )

    assert rail_for_quantity(quantity) is Rail.THERMOCHEMISTRY
    prediction = predict_with_engine(Engine.MAGEMIN, observation)

    assert prediction.value is None
    assert prediction.execution.state is ExecutionState.UNSUPPORTED
    assert prediction.refusal_reason is RefusalReason.ENGINE_DOES_NOT_REPORT_FUSION

    residuals, _candidates = score_store(
        _context(
            F.work("fusion-work"),
            experiment,
            observation,
            review="reviewed",
        ),
        engines=(Engine.MAGEMIN,),
        rail=Rail.THERMOCHEMISTRY,
        include_diagnostics=False,
    )
    assert len(residuals) == 1
    residual = residuals[0]
    assert residual.rail is Rail.THERMOCHEMISTRY
    assert residual.execution.state is ExecutionState.UNSUPPORTED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.ENGINE_DOES_NOT_REPORT_FUSION


@pytest.mark.parametrize("parent_id", ("parent-source::raw", "parent-source:raw"))
def test_filtered_score_context_resolves_cross_source_validation_parent(
    tmp_path: Path, parent_id: str
) -> None:
    from simulator.battery.migrate import dump_yaml, to_plain

    child_source = "child-source"
    parent_source = "parent-source"
    child_id = f"{child_source}::reduced"
    work = replace(F.work(), source_ids=(child_source, parent_source))
    experiment = F.tabulation_experiment()
    parent = F.observation(
        parent_id,
        experiment.experiment_id,
        F.pref_identity(),
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=parent_source,
    )
    child = F.observation(
        child_id,
        experiment.experiment_id,
        F.pref_identity(),
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_REDUCED,
        source_id=child_source,
        derived_from=(parent_id,),
        derivation=Derivation(
            "reported reduction", (parent_id,), (), "Pa"
        ),
    )

    literature = tmp_path / "data" / "literature"
    (literature / "works").mkdir(parents=True)
    (literature / "extracts-v2").mkdir()
    dump_yaml(
        {"work": to_plain(work), "experiments": [to_plain(experiment)]},
        literature / "works" / "work.yaml",
    )
    for observation in (parent, child):
        dump_yaml(
            {"observations": [to_plain(observation)]},
            literature / "extracts-v2" / f"{observation.source_id}.yaml",
        )

    full = load_score_context(tmp_path)
    filtered = load_score_context(tmp_path, sources=(child_source,))

    assert child_id in full.observations
    assert child_id in filtered.observations
    assert parent_id not in filtered.observations
    assert full.hard_issues_by_observation.get(child_id) is None
    assert filtered.hard_issues_by_observation.get(child_id) == (
        full.hard_issues_by_observation.get(child_id)
    )


def _duplicate_of_score_fixture(
    *,
    duplicate_target: str | None = "primary",
    primary_status: AdmissionStatus = AdmissionStatus.ADMITTED,
    include_primary: bool = True,
):
    primary_id = "primary-source::primary"
    twin_id = "secondary-source::twin"
    experiment = F.tabulation_experiment()
    identity = F.o2_identity()
    primary = F.observation(
        primary_id,
        experiment.experiment_id,
        identity,
        Decimal("-100"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        admission=primary_status,
        source_id="primary-source",
    )
    twin = F.observation(
        twin_id,
        experiment.experiment_id,
        identity,
        Decimal("-100"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="secondary-source",
    )
    if duplicate_target is not None:
        twin = replace(
            twin,
            provenance={"duplicate_of_observation_id": duplicate_target},
        )
    observations = (primary, twin) if include_primary else (twin,)
    context = _context(
        F.work(), experiment, *observations, review="reviewed"
    )
    residuals, _candidates = score_store(
        context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        predict=lambda _engine, point, **_kwargs: _predict(
            point.value.point, point.identity
        ),
    )
    return context, residuals


def test_duplicate_of_scores_one_twin_and_keeps_typed_primary_reference() -> None:
    context, residuals = _duplicate_of_score_fixture()

    assert "secondary-source::twin" not in {
        observation.observation_id
        for observation in score_mod.comparison_candidates(context)
    }
    by_reference = {row.reference: row for row in residuals}
    assert set(by_reference) == {
        "primary-source::primary",
        "secondary-source::twin",
    }
    assert by_reference["primary-source::primary"].numeric is not None
    twin = by_reference["secondary-source::twin"]
    assert twin.numeric is None
    assert twin.score_eligible is False
    assert twin.refusal is not None
    assert twin.refusal.reason is RefusalReason.REFERENTIAL_INTEGRITY
    assert twin.refusal.detail == {
        "reason": "duplicate_of",
        "primary_observation_id": "primary-source::primary",
        "resolution": "excluded",
    }


def test_identical_unlinked_observation_still_scores_independently() -> None:
    _context_without_link, residuals = _duplicate_of_score_fixture(
        duplicate_target=None
    )

    assert {row.reference for row in residuals if row.numeric is not None} == {
        "primary-source::primary",
        "secondary-source::twin",
    }


@pytest.mark.parametrize(
    ("include_primary", "primary_status", "resolution"),
    (
        (False, AdmissionStatus.ADMITTED, "primary_missing"),
        (True, AdmissionStatus.PENDING, "primary_not_admitted"),
    ),
)
def test_duplicate_of_missing_or_unadmitted_primary_refuses_without_dropping(
    include_primary: bool,
    primary_status: AdmissionStatus,
    resolution: str,
) -> None:
    _context_with_bad_link, residuals = _duplicate_of_score_fixture(
        primary_status=primary_status,
        include_primary=include_primary,
    )

    twins = [
        row for row in residuals if row.reference == "secondary-source::twin"
    ]
    assert len(twins) == 1
    assert twins[0].numeric is None
    assert twins[0].refusal is not None
    assert twins[0].refusal.reason is RefusalReason.REFERENTIAL_INTEGRITY
    expected_detail = {
        "reason": "duplicate_of",
        "primary_observation_id": (
            "primary" if resolution == "primary_missing" else "primary-source::primary"
        ),
        "resolution": resolution,
    }
    if resolution == "primary_not_admitted":
        expected_detail["primary_admission_status"] = "pending"
    assert twins[0].refusal.detail == expected_detail
def _printed_diameter_experiment(
    diameter: Value,
    *,
    kn: Decimal | None = None,
    inference: Derivation | None = None,
    located: bool = True,
    calibrated: bool = False,
    clausing: Decimal | None = None,
):
    experiment = F.kems_experiment(
        orifice_area=None, clausing=None, kn=kn, calibrated=calibrated
    )
    assert experiment.apparatus is not None
    page = F.loc(page=221, section="Experimental")
    return replace(
        experiment,
        apparatus=replace(
            experiment.apparatus,
            geometry=ApparatusGeometry(
                orifice_diameter_m=Located(
                    State.of(diameter),
                    locator=page if located else None,
                    inference=inference,
                ),
                clausing_factor=(
                    None
                    if clausing is None
                    else Located(State.of(clausing), locator=page)
                ),
            ),
        ),
    )


def _cell_total_pressure_observation(experiment, pressure: Decimal):
    identity = replace(
        F.psat_identity("Ca"),
        quantity=Quantity.P_PARTIAL,
        total_pressure_Pa=State.of(pressure),
    )
    return F.observation(
        f"cell-pressure-{pressure}",
        experiment.experiment_id,
        identity,
        pressure,
        evidence=EvidenceClass.MEASURED_DIRECT,
    )


def test_shornikov_2025_printed_orifice_interval_passes_apparatus_geometry_gate() -> None:
    """Shornikov 2025 prints 0.25-0.30 mm (p. 221). Calibrated KEMS has no value band."""

    from simulator.battery.migrate import (
        experiment_from_plain,
        load_yaml,
        observation_from_plain,
    )
    from simulator.battery.score import flagged_strata

    root = Path(__file__).resolve().parents[2]
    work = load_yaml(
        root / "data/literature/works/10.1007_978-3-031-80664-3_20.yaml"
    )
    experiments = {
        item["experiment_id"]: experiment_from_plain(item)
        for item in work["experiments"]
    }
    store = load_yaml(
        root
        / "data/literature/extracts-v2/shornikov-2025-calcium-oxide-evaporation.yaml"
    )
    kems_rows = []
    for payload in store["observations"]:
        observation = observation_from_plain(payload)
        quantity = quantity_token(observation.identity)
        experiment = experiments.get(observation.experiment_id)
        evidence = observation.evidence.class_
        if (
            quantity not in {Quantity.P_PARTIAL, Quantity.P_SAT}
            or experiment is None
            or not experiment.method.is_value
            or experiment.method.value is not MethodToken.KNUDSEN_EFFUSION
            or not evidence.is_value
            or evidence.value
            not in {
                EvidenceClass.MEASURED_DIRECT,
                EvidenceClass.MEASURED_TABULATED,
                EvidenceClass.MEASURED_REDUCED,
            }
        ):
            continue
        kems_rows.append((experiment, observation, quantity))

    # 14 series x 15 temperatures = 210 pressures. The 75 model_derived
    # series are outside the apparatus gate. 105 tabulated + 30 reduced
    # = 135 measured KEMS rows.
    assert len(store["observations"]) == 210
    assert len(kems_rows) == 135
    assert (
        sum(
            observation.evidence.class_.value is EvidenceClass.MEASURED_TABULATED
            for _experiment, observation, _quantity in kems_rows
        )
        == 105
    )
    assert (
        sum(
            observation.evidence.class_.value is EvidenceClass.MEASURED_REDUCED
            for _experiment, observation, _quantity in kems_rows
        )
        == 30
    )
    for experiment, observation, quantity in kems_rows:
        gate = underdetermined_apparatus(
            experiment, quantity, observation=observation
        )
        assert gate.passed, (observation.observation_id, gate)
        geometry = next(
            check for check in gate.checks if check.name == "geometry_determinants"
        )
        assert geometry.detail["missing"] == []
        assert geometry.detail["apparatus_geometry_interval_printed"] is True
        assert geometry.detail["regime_checked_at"] == "both_ends"
        assert geometry.detail["value_band"] is None
        notice = apparatus_geometry_interval_notice(
            experiment, quantity, origin=observation.observation_id
        )
        assert notice is not None
        assert notice.kind is NoticeKind.APPARATUS_GEOMETRY_INTERVAL_PRINTED
        assert notice.band is None
        assert "effusion regime checked at both ends" in notice.reason
        assert "d_max" not in notice.reason
        assert "no value band" in notice.reason
        assert flagged_strata((notice,)) == ()
        assert observation.value.kind is ValueKind.POINT
        assert observation.uncertainty.kind is UncertaintyKind.NONE

    experiment, observation, quantity = kems_rows[0]
    residual, _candidate = _compile(
        observation,
        experiment,
        _predict(observation.value.point, observation.identity),
    )
    interval_notices = tuple(
        item
        for item in residual.notices
        if item.kind is NoticeKind.APPARATUS_GEOMETRY_INTERVAL_PRINTED
    )
    assert len(interval_notices) == 1
    assert interval_notices[0].band is None
    assert interval_notices[0].origin == observation.observation_id
    assert flagged_strata(interval_notices) == ()


def test_knudsen_raw_rate_interval_evaluates_at_geometric_mean_diameter() -> None:
    """0.25-0.30 mm -> d_gm = 0.2739 mm and +/-0.079 dex (d-326)."""

    from simulator.battery.score import flagged_strata
    from simulator.chemistry.langmuir_knudsen import hertz_knudsen_k_kg_s_m2_pa

    d_min = Decimal("0.00025")
    d_max = Decimal("0.00030")
    rate = Decimal("1e-10")
    temperature = Decimal("1800")
    molar_mass = Decimal("0.040078")
    diameter = Located(
        State.of(
            Value(ValueKind.INTERVAL, interval_low=d_min, interval_high=d_max)
        ),
        locator=F.loc(page=221, section="Experimental"),
    )
    result = knudsen_effusion_pressure_from_mass_rate(
        rate,
        temperature,
        molar_mass,
        diameter,
        clausing_factor=Decimal("1"),
        origin="synthetic-knudsen-interval",
    )
    d_gm = (d_min * d_max).sqrt()
    # Ruling identity: (d_max / d_gm)^2 = d_max / d_min = 1.20.
    assert d_max / d_min == Decimal("1.2")
    assert abs((d_max / d_gm) ** 2 - (d_max / d_min)) < Decimal("1e-20")
    assert (d_gm * Decimal("1000")).quantize(Decimal("0.0001")) == Decimal("0.2739")
    assert result.evaluation_diameter_m == d_gm
    ruling_band = Decimal("1.20").ln() / Decimal(10).ln()
    assert result.band_dex is not None
    assert abs(result.band_dex - ruling_band) < Decimal("1e-12")
    assert result.band_dex.quantize(Decimal("0.001")) == Decimal("0.079")

    # Independent of this reducer: invert the existing float kinetic coefficient.
    coefficient = hertz_knudsen_k_kg_s_m2_pa(float(temperature), float(molar_mass))
    area = math.pi * (float(result.evaluation_diameter_m) / 2) ** 2
    independent_Pa = (float(rate) / area) / coefficient
    assert abs(float(result.pressure_Pa) - independent_Pa) / independent_Pa < 1e-9

    at_mean = knudsen_effusion_pressure_from_mass_rate(
        rate,
        temperature,
        molar_mass,
        d_gm,
        clausing_factor=Decimal("1"),
        origin="synthetic-knudsen-point-mean",
    )
    assert at_mean.pressure_Pa == result.pressure_Pa
    assert at_mean.band_dex is None
    assert at_mean.notice is None

    constant_clausing = knudsen_effusion_pressure_from_mass_rate(
        rate,
        temperature,
        molar_mass,
        diameter,
        clausing_factor=Decimal("0.8"),
        origin="synthetic-knudsen-constant-clausing",
    )
    assert abs(constant_clausing.band_dex - result.band_dex) < Decimal("1e-20")
    assert abs(constant_clausing.band_dex - ruling_band) < Decimal("1e-12")
    assert (
        abs(constant_clausing.pressure_Pa * Decimal("0.8") - result.pressure_Pa)
        / result.pressure_Pa
        < Decimal("1e-24")
    )
    ideal = knudsen_effusion_pressure_from_mass_rate(
        rate,
        temperature,
        molar_mass,
        diameter,
        origin="synthetic-knudsen-ideal-orifice",
    )
    assert ideal.pressure_Pa == result.pressure_Pa
    for invalid_clausing in (Decimal("0"), Decimal("1.01")):
        with pytest.raises(ValueError, match="clausing_factor must be a point"):
            knudsen_effusion_pressure_from_mass_rate(
                rate,
                temperature,
                molar_mass,
                diameter,
                clausing_factor=invalid_clausing,
                origin="synthetic-knudsen-invalid-clausing",
            )

    assert result.notice is not None
    assert result.notice.kind is NoticeKind.APPARATUS_GEOMETRY_INTERVAL_PRINTED
    assert result.notice.band == f"+/-{result.band_dex} dex"
    assert "geometric mean" in result.notice.reason
    assert "effusion regime checked" not in result.notice.reason
    assert "d_max" not in result.notice.reason
    assert flagged_strata((result.notice,)) == ()

    with pytest.raises(ValueError, match="missing clausing_factor"):
        knudsen_effusion_pressure_from_mass_rate(
            rate,
            temperature,
            molar_mass,
            diameter,
            orifice_channel_length_m=Located(
                State.of(Value.point_of("0.001")),
                locator=F.loc(page=222),
            ),
            origin="synthetic-knudsen-length-without-clausing",
        )

    experiment = _printed_diameter_experiment(
        Value(ValueKind.INTERVAL, interval_low=d_min, interval_high=d_max)
    )
    gate = underdetermined_apparatus(experiment, Quantity.MASS_LOSS_RATE)
    assert gate.passed, gate


def test_point_orifice_geometry_is_unchanged_by_interval_rule() -> None:
    from simulator.battery.score import flagged_strata

    diameter = Decimal("0.00030")
    experiment = _printed_diameter_experiment(Value.point_of(diameter))
    gate = underdetermined_apparatus(experiment, Quantity.P_PARTIAL)
    assert gate.passed
    geometry = next(
        check for check in gate.checks if check.name == "geometry_determinants"
    )
    assert "apparatus_geometry_interval_printed" not in geometry.detail
    assert apparatus_geometry_interval_notice(
        experiment, Quantity.P_PARTIAL, origin=experiment.experiment_id
    ) is None

    # Point limit stays min(10 Pa, d_mm). 0.30 mm -> 0.30 Pa.
    passing = _cell_total_pressure_observation(experiment, Decimal("0.30"))
    passing_gate = effusion_regime_unverified(
        experiment, Quantity.P_PARTIAL, observation=passing
    )
    assert passing_gate.passed
    passing_check = next(
        check
        for check in passing_gate.checks
        if check.name == "orifice_pressure_to_diameter"
    )
    assert Decimal(passing_check.detail["pressure_limit_Pa"]) == Decimal("0.30")
    assert Decimal(passing_check.detail["orifice_diameter_m"]) == diameter
    failing = _cell_total_pressure_observation(experiment, Decimal("0.31"))
    failing_gate = effusion_regime_unverified(
        experiment, Quantity.P_PARTIAL, observation=failing
    )
    assert failing_gate.passed is False
    assert failing_gate.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED

    reduced = knudsen_effusion_pressure_from_mass_rate(
        Decimal("1e-10"),
        Decimal("1800"),
        Decimal("0.040078"),
        diameter,
        origin="point-geometry-row",
    )
    assert reduced.evaluation_diameter_m == diameter
    assert reduced.band_dex is None
    assert reduced.notice is None

    identity = replace(F.psat_identity("Ca"), quantity=Quantity.P_PARTIAL)
    reference = F.observation(
        "point-geometry-kems",
        experiment.experiment_id,
        identity,
        Decimal("0.01"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    residual, _candidate = _compile(
        reference, experiment, _predict(Decimal("0.01"), identity)
    )
    assert not any(
        item.kind is NoticeKind.APPARATUS_GEOMETRY_INTERVAL_PRINTED
        for item in residual.notices
    )
    assert NoticeKind.APPARATUS_GEOMETRY_INTERVAL_PRINTED.value not in flagged_strata(
        residual.notices
    )

    bound = _printed_diameter_experiment(
        Value(
            ValueKind.BOUND,
            bound_operator="<=",
            bound_value=Decimal("0.00030"),
        )
    )
    bound_gate = underdetermined_apparatus(bound, Quantity.P_PARTIAL)
    assert bound_gate.passed is False
    assert bound_gate.reason is RefusalReason.UNDERDETERMINED_APPARATUS
    missing = next(
        check.detail["missing"]
        for check in bound_gate.checks
        if check.name == "geometry_determinants"
    )
    assert missing == ["orifice_diameter_m"]


def test_effusion_regime_failure_at_d_max_still_refuses() -> None:
    """Interval 0.25-0.30 mm must pass the coded p/d limit at both ends.

    The limit is min(10 Pa, d_m * 1000): 0.25 Pa at 0.25 mm and 0.30 Pa at
    0.30 mm. 0.28 Pa passes the loose end and fails the strict end, so the
    interval refuses. 0.25 Pa passes both ends. 1 Pa fails both. A point
    0.30 mm row keeps the 0.30 Pa limit in the point-geometry test.
    """

    experiment = _printed_diameter_experiment(
        Value(
            ValueKind.INTERVAL,
            interval_low=Decimal("0.00025"),
            interval_high=Decimal("0.00030"),
        )
    )
    refused = effusion_regime_unverified(
        experiment,
        Quantity.P_PARTIAL,
        observation=_cell_total_pressure_observation(experiment, Decimal("1")),
    )
    assert refused.passed is False
    assert refused.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    check = next(
        item for item in refused.checks if item.name == "orifice_pressure_to_diameter"
    )
    assert Decimal(check.detail["orifice_diameter_low_m"]) == Decimal("0.00025")
    assert Decimal(check.detail["orifice_diameter_high_m"]) == Decimal("0.00030")
    assert check.detail["regime_checked_at"] == "both_ends"
    assert Decimal(check.detail["orifice_diameter_m"]) == Decimal("0.00025")
    assert Decimal(check.detail["pressure_limit_Pa"]) == Decimal("0.25")

    borderline = effusion_regime_unverified(
        experiment,
        Quantity.P_PARTIAL,
        observation=_cell_total_pressure_observation(experiment, Decimal("0.28")),
    )
    assert borderline.passed is False
    assert borderline.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
    borderline_check = next(
        item
        for item in borderline.checks
        if item.name == "orifice_pressure_to_diameter"
    )
    assert Decimal(borderline_check.detail["pressure_limit_Pa"]) == Decimal("0.25")
    assert Decimal(borderline_check.detail["in_cell_total_pressure_Pa"]) > Decimal(
        borderline_check.detail["pressure_limit_Pa"]
    )

    passed = effusion_regime_unverified(
        experiment,
        Quantity.P_PARTIAL,
        observation=_cell_total_pressure_observation(experiment, Decimal("0.25")),
    )
    assert passed.passed
    passed_check = next(
        item
        for item in passed.checks
        if item.name == "orifice_pressure_to_diameter"
    )
    assert Decimal(passed_check.detail["pressure_limit_Pa"]) == Decimal("0.25")
    assert Decimal(passed_check.detail["in_cell_total_pressure_Pa"]) <= Decimal(
        passed_check.detail["pressure_limit_Pa"]
    )


def _geometry_missing(outcome) -> list[str]:
    return next(
        check.detail["missing"]
        for check in outcome.checks
        if check.name == "geometry_determinants"
    )


def test_unprinted_diameter_interval_stays_underdetermined_apparatus() -> None:
    """An interval is geometry only when printed, and only for case 1 or case 2.

    Activity, activity coefficient, log10 Kf, and reference pressure keep a
    point orifice. A point diameter does not satisfy the kinetic area
    determinant. An area interval is not a point area.
    """

    interval = Value(
        ValueKind.INTERVAL,
        interval_low=Decimal("0.00025"),
        interval_high=Decimal("0.00030"),
    )
    for experiment in (
        _printed_diameter_experiment(
            interval,
            inference=Derivation("diameter read from a figure", (), (), "m"),
        ),
        _printed_diameter_experiment(interval, located=False),
    ):
        gate = underdetermined_apparatus(experiment, Quantity.P_PARTIAL)
        assert gate.passed is False
        assert gate.reason is RefusalReason.UNDERDETERMINED_APPARATUS
        assert _geometry_missing(gate) == ["orifice_diameter_m"]
        geometry = next(
            check for check in gate.checks if check.name == "geometry_determinants"
        )
        assert "apparatus_geometry_interval_printed" not in geometry.detail
        assert (
            apparatus_geometry_interval_notice(
                experiment, Quantity.P_PARTIAL, origin=experiment.experiment_id
            )
            is None
        )
        identity = replace(F.psat_identity("Ca"), quantity=Quantity.P_PARTIAL)
        observation = F.observation(
            "unprinted-interval",
            experiment.experiment_id,
            identity,
            Decimal("0.01"),
            evidence=EvidenceClass.MEASURED_DIRECT,
        )
        regime = effusion_regime_unverified(
            experiment, Quantity.P_PARTIAL, observation=observation
        )
        assert regime.passed is False
        pressure = next(
            check
            for check in regime.checks
            if check.name == "in_cell_partial_pressure_sum"
        )
        assert Decimal(pressure.detail["pressure_limit_Pa"]) == Decimal("10")
        assert pressure.detail["limit_basis"].startswith("Drowart_standalone")

    activity = _printed_diameter_experiment(
        interval, calibrated=True, clausing=Decimal("0.8")
    )
    for quantity in (
        Quantity.ACTIVITY,
        Quantity.ACTIVITY_COEFFICIENT,
        Quantity.LOG10_KF,
        Quantity.P_REFERENCE,
    ):
        gate = underdetermined_apparatus(activity, quantity)
        assert gate.passed is False, quantity
        assert _geometry_missing(gate) == ["orifice_area_m2"], quantity

    point_diameter = _printed_diameter_experiment(Value.point_of(Decimal("0.00030")))
    point_rate = underdetermined_apparatus(point_diameter, Quantity.MASS_LOSS_RATE)
    assert point_rate.passed is False
    assert _geometry_missing(point_rate) == ["orifice_area_m2"]

    inferred_rate = underdetermined_apparatus(
        _printed_diameter_experiment(
            interval,
            inference=Derivation("diameter read from a figure", (), (), "m"),
        ),
        Quantity.MASS_LOSS_RATE,
    )
    assert inferred_rate.passed is False
    assert _geometry_missing(inferred_rate) == ["orifice_area_m2"]

    area_host = F.kems_experiment(
        orifice_area=None, clausing=None, kn=None, calibrated=False
    )
    assert area_host.apparatus is not None
    area_interval = replace(
        area_host,
        apparatus=replace(
            area_host.apparatus,
            geometry=ApparatusGeometry(
                orifice_area_m2=Located(
                    State.of(interval),
                    locator=F.loc(page=221, section="Experimental"),
                )
            ),
        ),
    )
    area_gate = underdetermined_apparatus(area_interval, Quantity.P_PARTIAL)
    assert area_gate.passed is False
    assert _geometry_missing(area_gate) == ["orifice_area_m2"]


def test_printed_knudsen_number_notice_does_not_claim_both_ends() -> None:
    """A printed orifice Kn is the regime check. Do not claim the diameter path."""

    experiment = _printed_diameter_experiment(
        Value(
            ValueKind.INTERVAL,
            interval_low=Decimal("0.00025"),
            interval_high=Decimal("0.00030"),
        ),
        kn=Decimal("20"),
    )
    notice = apparatus_geometry_interval_notice(
        experiment, Quantity.P_PARTIAL, origin=experiment.experiment_id
    )
    assert notice is not None
    assert "Knudsen" in notice.reason
    assert "both ends" not in notice.reason
    assert "d_max" not in notice.reason
    assert notice.band is None
    gate = underdetermined_apparatus(experiment, Quantity.P_PARTIAL)
    assert gate.passed
    geometry = next(
        check for check in gate.checks if check.name == "geometry_determinants"
    )
    assert geometry.detail["regime_checked_at"] == "printed_orifice_kn"
    regime = effusion_regime_unverified(
        experiment,
        Quantity.P_PARTIAL,
        observation=_cell_total_pressure_observation(experiment, Decimal("0.28")),
    )
    assert regime.passed
    assert regime.checks[0].name == "orifice_knudsen"


@pytest.mark.parametrize(
    "quantity", (Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT)
)
def test_published_typed_activity_unknown_method_scores_flagged_and_pressure_unknown_method_still_refuses(
    quantity: Quantity,
) -> None:
    from simulator.battery.score import (
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
        flagged_strata,
    )

    experiment = _unknown_method_experiment()
    identity = replace(
        F.activity_identity(
            formula="CaO",
            T_K=Decimal("1823"),
            endmember_phase=Phase.L,
            component_basis="CaO",
        ),
        quantity=quantity,
    )
    activity = F.observation(
        "published-cao-activity-unknown-method",
        experiment.experiment_id,
        identity,
        Decimal("0.4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="published-activity-work",
    )
    residual, _candidate = _compile(
        activity,
        experiment,
        _predict(Decimal("0.3"), identity),
        review="reviewed",
    )

    assert residual.status is not ResidualStatus.REFUSED
    assert residual.numeric is not None
    assert residual.score_eligible is False
    notice = next(
        item
        for item in residual.notices
        if item.kind is NoticeKind.UNVERIFIED_APPARATUS
    )
    assert "method_unknown" in notice.reason
    assert flagged_strata(residual.notices) == (
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
    )

    pressure_identities = (
        (F.psat_identity("Na"), Decimal("0.1")),
        (_partial_identity(), Decimal("1")),
    )
    for index, (pressure_identity, value) in enumerate(pressure_identities):
        pressure = F.observation(
            f"unknown-method-pressure-{index}",
            experiment.experiment_id,
            pressure_identity,
            value,
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="published-pressure-work",
        )
        flagged, _candidate = _compile(
            pressure,
            experiment,
            _predict(value, pressure_identity),
            review="reviewed",
        )
        assert flagged.status is ResidualStatus.NO_BAND
        assert flagged.numeric is not None
        assert flagged.score_eligible is False
        notice = next(
            item
            for item in flagged.notices
            if item.kind is NoticeKind.UNVERIFIED_APPARATUS
        )
        assert notice.reason.startswith("method_unknown:")
        assert notice.authority is Authority.EXTRAPOLATED

    untyped_identity = replace(
        identity,
        reference_state=State.not_applicable("published reference state is absent"),
    )
    untyped_activity = F.observation(
        "published-cao-activity-unknown-method-untyped-reference",
        experiment.experiment_id,
        untyped_identity,
        Decimal("0.4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="published-activity-work",
    )
    untyped_refused, _candidate = _compile(
        untyped_activity,
        experiment,
        _predict(Decimal("0.3"), untyped_identity),
        review="reviewed",
    )
    assert untyped_refused.status is ResidualStatus.REFUSED
    assert untyped_refused.refusal is not None
    # Explicitly inapplicable is invalid on both activity profiles. It
    # cannot be replaced with the default for an unprinted standard.
    assert untyped_refused.refusal.reason is RefusalReason.INVALID_IDENTITY
    assert untyped_refused.refusal.detail["fields"] == ["reference_state"]
    assert any(
        notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        and notice.reason.startswith("method_unknown:")
        for notice in untyped_refused.notices
    )
    assert not any(notice.stated_default for notice in untyped_refused.notices)


def test_static_equilibrium_method_is_scoped_to_the_vapour_rail() -> None:
    experiment = F.tabulation_experiment(method=MethodToken.STATIC_EQUILIBRIUM)
    reference = F.observation(
        "static-method-activity",
        experiment.experiment_id,
        F.activity_identity(formula="NaO0.5"),
        Decimal("0.5"),
        source_id="static-source",
    )
    calls: list[Engine] = []

    def predict(engine, observation, **_kwargs):
        calls.append(engine)
        return _predict(Decimal("0.5"), observation.identity)

    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=ScoreContext(
            works={},
            experiments={experiment.experiment_id: experiment},
            observations={reference.observation_id: reference},
        ),
        predict=predict,
    )
    assert residual.rail is Rail.MELT_ACTIVITY
    assert calls == [Engine.INTERNAL_ANALYTICAL]


@pytest.mark.parametrize(
    "quantity", (Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT)
)
def test_uncalibrated_kems_activity_uses_calibration_not_grounded_stratum(
    quantity: Quantity,
) -> None:
    from simulator.battery.score import (
        FLAGGED_STRATUM_CALIBRATION_NOT_GROUNDED,
        FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
        flagged_strata,
    )

    identity = replace(
        F.activity_identity(formula="NaO0.5"), quantity=quantity
    )
    experiment = F.kems_experiment(
        orifice_area=None, clausing=None, kn=Decimal("20"), calibrated=False
    )
    reference = replace(
        F.observation(
            "uncalibrated-comparison-activity",
            experiment.experiment_id,
            identity,
            Decimal("0.2"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="stolyarova-1996-cao-alumina-silica-kems",
        ),
        provenance=_comparison_activity_provenance(
            "same_effective_setup_assumed"
        ),
    )
    gates = run_validity_gates(experiment, reference)
    if quantity is Quantity.ACTIVITY_COEFFICIENT:
        assert gates.passed is False
        assert gates.reason is RefusalReason.UNDERDETERMINED_APPARATUS
        calibration_check = next(
            check for check in gates.checks if check.name == "kems_calibration"
        )
        assert calibration_check.passed is False
        assert calibration_check.detail["flag"] == "calibration_not_grounded"
        residual, _ = _compile(
            reference,
            experiment,
            _predict(Decimal("0.2"), identity),
            review="reviewed",
        )
        assert residual.status is ResidualStatus.NO_BAND
        assert residual.numeric is not None
        assert residual.score_eligible is False
        calibration_notice = next(
            notice
            for notice in residual.notices
            if notice.reason.startswith("calibration_not_grounded:")
        )
        assert (
            "KEMS activity requires a recorded calibration"
            in calibration_notice.reason
        )
        assert "check_detail=" in calibration_notice.reason
        assert calibration_notice.authority is Authority.EXTRAPOLATED
        apparatus_notice = next(
            notice
            for notice in residual.notices
            if notice.reason.startswith("apparatus_unverified:geometry_determinants")
        )
        assert "original_reason=underdetermined_apparatus" in apparatus_notice.reason
        assert flagged_strata(residual.notices) == (
            FLAGGED_STRATUM_CALIBRATION_NOT_GROUNDED,
            FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
        )
        context = _context(F.work(), experiment, reference, review="reviewed")
        _assert_flagged_residual_is_excluded_from_measured_headline(
            residual, context, Engine.INTERNAL_ANALYTICAL
        )
        return

    calibration_check = next(
        check for check in gates.checks if check.name == "kems_calibration"
    )
    assert gates.passed
    assert calibration_check.passed
    assert calibration_check.detail["flag"] == "calibration_not_grounded"

    residual, _ = _compile(
        reference,
        experiment,
        _predict(Decimal("0.2"), identity),
        review="reviewed",
    )
    assert residual.status is not ResidualStatus.REFUSED
    assert residual.numeric is not None
    assert residual.score_eligible is False
    notice = next(
        notice
        for notice in residual.notices
        if notice.kind is NoticeKind.UNVERIFIED_APPARATUS
    )
    assert notice.reason.startswith(
        "calibration_not_grounded: original_reason=No calibration entry has been "
        "recorded yet."
    )
    assert "KEMS activity requires a recorded calibration" in notice.reason
    assert "check_detail=" in notice.reason
    assert "authority=extrapolated" in notice.reason
    assert flagged_strata(residual.notices) == (
        FLAGGED_STRATUM_CALIBRATION_NOT_GROUNDED,
    )


def test_unknown_method_on_vapour_is_typed_method_unknown() -> None:
    exp = _unknown_method_experiment()
    gate = underdetermined_apparatus(exp, Quantity.P_SAT)
    assert gate.passed is False
    assert gate.reason is RefusalReason.METHOD_UNKNOWN
    assert gate.primary_check == "method"
    assert gate.reason is not RefusalReason.UNDERDETERMINED_APPARATUS

    ident = F.psat_identity("Na")
    ref = F.observation(
        "yakovlev-psat",
        exp.experiment_id,
        ident,
        Decimal("0.1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="work-1",
    )
    residual, _ = _compile(
        ref,
        exp,
        _predict(Decimal("0.1"), ident),
        review="reviewed",
    )
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.score_eligible is False
    notice = next(
        item
        for item in residual.notices
        if item.kind is NoticeKind.UNVERIFIED_APPARATUS
    )
    assert notice.reason.startswith("method_unknown:")
    assert notice.authority is Authority.EXTRAPOLATED
