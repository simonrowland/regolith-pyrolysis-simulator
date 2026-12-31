"""FeO activities are converted once to the scorer's JANAF Fe-019 standard."""

from __future__ import annotations

import json
import math
import shutil
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest

from simulator.battery.enums import (
    AmountBasis,
    Authority,
    Engine,
    EvidenceClass,
    ExecutionState,
    Quantity,
    ResidualStatus,
)
from simulator.battery.records import Composition, Execution
from simulator.battery.migrate import REPO_ROOT, Migrator
from simulator.battery.score import (
    EnginePrediction,
    ScoreContext,
    compile_residual,
    dumps_residual_line,
)
import simulator.battery.score as score_module
from tests.battery import factories as F


_CONDENSATE_DIGEST = "493c67d5ba23b75767cc3ce4bd6e571bd2400162b3affdbbc581a7b0ae75362e"
_OPENIMCC_DEFAULT_VERSION = "1.0.6-d066-v4"
_OPENIMCC_DEFAULT_PACK_DIGEST = (
    "0879f5a8e94dfd844ed5cfcd900677b496a89e717a85f320b3e0b374ebcdc3b0"
)
_OPENIMCC_DEFAULT_REDOX_PACK_DIGEST = (
    "4beed3886a70ddda484fd2da46c1da74c8a0ea23dd8e6125cca4ecdadaf7cdbc"
)
# t-2137 gives activities their own method default, so only the default= text of
# the method_unknown notice changed ("engine-native equilibrium activity without
# measurement correction"); every other field of the line is the same. On this
# OpenIMCC version, restoring the former default text gives back
# 14163a94dd0976cd2b9da0ae90735e0402c13c098b8515b07396328d42ecfdeb exactly.
_DISTIN_1880_RESIDUAL_SHA256 = (
    "374d4d6d4facd44575056cf953f459da22cbce66f5903eb5c5c442a9f064ad7f"
)
_DISTIN_1880_RESIDUAL_DEX = Decimal("-0.003980084850405924")
_INTERNAL_RESIDUAL_SHA256 = (
    "61b0c0bb1105c233265d2e0175899f2c28bb0db324798c8e850025c8864acac0"
)


def _openimcc_sources(
    *, pack_version: str, pack_digest: str, condensate_digest: str
) -> tuple[str, ...]:
    return (
        f"openimcc-pack-version:{pack_version}",
        f"openimcc-pack-digest:{pack_digest}",
        f"openimcc-condensate-table:sha256:{condensate_digest}",
        f"openimcc-melt-binding:sha256:{pack_digest}",
    )


def _case(
    engine: Engine,
    coefficient_sources: tuple[str, ...],
    *,
    temperature_K: Decimal = Decimal("1643.15"),
    formula: str = "FeO",
):
    temperature = temperature_K
    experiment = F.tabulation_experiment(T_K=temperature)
    identity = F.activity_identity(
        formula=formula,
        T_K=temperature,
        component_basis=formula,
        composition=Composition(
            "oxides",
            (("FeO", Decimal("0.2")), ("SiO2", Decimal("0.8"))),
            AmountBasis.MOLE_FRACTION,
        ),
    )
    reference = F.observation(
        "feo-standard-baseline",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="feo-standard-test",
    )
    work = F.work()
    context = ScoreContext(
        works={work.work_id: work},
        experiments={experiment.experiment_id: experiment},
        observations={reference.observation_id: reference},
        extract_review={"feo-standard-test": "reviewed"},
        hostname="test",
    )
    prediction = EnginePrediction(
        engine=engine,
        channel=engine.value,
        execution=Execution(
            state=ExecutionState.PRODUCED,
            call_evidence="test:feo-standard",
        ),
        value=Decimal("0.2"),
        unit="dimensionless",
        authority=Authority.CERTIFIED,
        coefficient_sources=coefficient_sources,
        lineage_complete=False,
        identity=identity,
        version="test",
    )
    return context, experiment, reference, prediction


@pytest.mark.parametrize("temperature, shift", [(1673.15, 0.295), (1873.15, 0.202), (2073.15, 0.127)])
def test_openimcc_standard_conversion_and_authority(temperature, shift):
    sources = _openimcc_sources(
        pack_version=_OPENIMCC_DEFAULT_VERSION,
        pack_digest=_OPENIMCC_DEFAULT_PACK_DIGEST,
        condensate_digest=_CONDENSATE_DIGEST,
    )
    context, _, reference, prediction = _case(
        Engine.OPENIMCC, sources, temperature_K=Decimal(str(temperature))
    )
    residual, _ = compile_residual(
        reference, Engine.OPENIMCC, context=context, prediction=prediction
    )
    assert float(residual.numeric.value) == pytest.approx(shift, abs=0.001)
    authority = "anchored" if temperature == 1673.15 else "extrapolated"
    assert any("DG46-MASSON65" in n.reason and authority in n.reason for n in residual.notices)


@pytest.mark.parametrize("formula, shift, authority", [
    ("SiO2", 0.0007, "extrapolated"),
    ("Na2O", 0.00784, "anchored"),
    ("NaO0.5", 0.00392, "anchored"),
])
@pytest.mark.parametrize("quantity", [Quantity.ACTIVITY, Quantity.ACTIVITY_COEFFICIENT])
def test_openimcc_rbt84_offset(formula, shift, authority, quantity):
    sources = _openimcc_sources(
        pack_version=_OPENIMCC_DEFAULT_VERSION,
        pack_digest=_OPENIMCC_DEFAULT_PACK_DIGEST,
        condensate_digest=_CONDENSATE_DIGEST,
    )
    _, _, _, prediction = _case(
        Engine.OPENIMCC, sources, temperature_K=Decimal("1873.15")
    )
    identity = prediction.identity
    identity = replace(identity, quantity=quantity, species=replace(identity.species, formula=formula))
    converted, refusal = score_module._canonicalize_activity_prediction(
        replace(prediction, identity=identity)
    )
    assert refusal is None
    assert float((converted.value / prediction.value).log10()) == pytest.approx(shift, abs=0.0001)
    assert any(authority in n.reason for n in converted.notices)


@pytest.mark.parametrize("parent", ["Na2O", "SiO2"])
def test_below_gas_domain_extends_the_certified_edge(parent):
    from openimcc.liquid_reference import parent_liquid_standard, parent_liquid_standard_offset

    sources = _openimcc_sources(
        pack_version=_OPENIMCC_DEFAULT_VERSION,
        pack_digest=_OPENIMCC_DEFAULT_PACK_DIGEST,
        condensate_digest=_CONDENSATE_DIGEST,
    )
    standard, refusal = score_module._resolve_activity_standard(
        Engine.OPENIMCC, sources, parent, Decimal("1173"), Quantity.ACTIVITY
    )
    assert refusal is None
    assert standard.notice.authority is Authority.EXTRAPOLATED
    assert "outside declared G(T) interval" in standard.notice.reason
    edge = parent_liquid_standard(parent).certified_T_K[0]
    assert str(edge) in standard.notice.band
    first = parent_liquid_standard_offset(parent, edge).value_J_per_mol
    second = parent_liquid_standard_offset(parent, edge + 1).value_J_per_mol
    assert (float(standard.offset_j_mol) - first) / (1173 - edge) == pytest.approx(second - first)


@pytest.mark.parametrize("parent", ["MgO", "CaO", "Al2O3", "TiO2"])
def test_matching_openimcc_janaf_parents_have_zero_offset(parent):
    sources = _openimcc_sources(
        pack_version=_OPENIMCC_DEFAULT_VERSION,
        pack_digest=_OPENIMCC_DEFAULT_PACK_DIGEST,
        condensate_digest=_CONDENSATE_DIGEST,
    )
    standard, refusal = score_module._resolve_activity_standard(
        Engine.OPENIMCC, sources, parent, Decimal("1673.15"), Quantity.ACTIVITY
    )
    assert refusal is None
    assert standard.offset_j_mol == 0


@pytest.mark.parametrize("parent", ["K2O", "MnO"])
def test_no_janaf_liquid_uses_flagged_pack_basis(parent):
    sources = _openimcc_sources(
        pack_version=_OPENIMCC_DEFAULT_VERSION,
        pack_digest=_OPENIMCC_DEFAULT_PACK_DIGEST,
        condensate_digest=_CONDENSATE_DIGEST,
    )
    _, _, _, prediction = _case(Engine.OPENIMCC, sources)
    identity = prediction.identity
    prediction = replace(prediction, identity=replace(
        identity, species=replace(identity.species, formula=parent)
    ))
    converted, refusal = score_module._canonicalize_activity_prediction(prediction)
    assert refusal is None
    assert converted.value == prediction.value
    notice = converted.notices[-1]
    assert score_module._is_flagged_stratum_notice(notice)
    assert notice.kind is score_module.NoticeKind.STATED_DEFAULT
    assert notice.stated_default.original_reason == "basis_unverified"
    assert "construction_method=" in notice.reason
    assert "crystal_table_id=" in notice.reason


def test_declared_zero_offset_feo_standards_preserve_residual_bytes() -> None:
    engine = Engine.INTERNAL_ANALYTICAL
    sources = ("nasa-cea-thermo",)
    context, _experiment, reference, prediction = _case(engine, sources)
    resolver = getattr(score_module, "_resolve_activity_standard", None)
    converter = getattr(score_module, "_canonicalize_activity_prediction", None)
    assert callable(resolver)
    assert callable(converter)

    standard, refusal = resolver(engine, prediction.coefficient_sources, "FeO", None, Quantity.ACTIVITY)
    assert refusal is None
    assert standard is not None
    assert standard.name == "JANAF-type"
    assert standard.offset_j_mol == Decimal(0)

    canonical_prediction, refusal = converter(prediction)
    assert refusal is None
    assert canonical_prediction.value is prediction.value
    before, before_candidate = compile_residual(
        reference, engine, context=context, prediction=prediction
    )
    after, after_candidate = compile_residual(
        reference, engine, context=context, prediction=canonical_prediction
    )
    before_bytes = dumps_residual_line(before, before_candidate).encode("utf-8")
    after_bytes = dumps_residual_line(after, after_candidate).encode("utf-8")

    assert before.numeric is not None
    assert before.numeric.value.as_tuple() == Decimal("0.0").as_tuple()
    assert before_bytes == after_bytes
    assert sha256(before_bytes).hexdigest() == _INTERNAL_RESIDUAL_SHA256


@pytest.fixture
def raw_predictions(monkeypatch):
    raw = []
    canonicalize = score_module._canonicalize_activity_prediction

    def capture(prediction, **kwargs):
        raw.append(prediction)
        return canonicalize(prediction, **kwargs)

    monkeypatch.setattr(score_module, "_canonicalize_activity_prediction", capture)
    return raw


def _assert_unverified_basis(residual, candidate, raw_value, detail):
    assert residual.refusal is None
    assert residual.numeric is not None
    assert candidate.value.point == raw_value
    notice, = (n for n in residual.notices
               if n.stated_default and n.stated_default.axis == "liquid_standard")
    assert notice.kind is score_module.NoticeKind.STATED_DEFAULT
    assert notice.stated_default.original_reason == "basis_unverified"
    assert "zero offset" in notice.reason
    assert json.loads(notice.stated_default.basis) == detail
    assert score_module.FLAGGED_STRATUM_STATED_DEFAULT in score_module.flagged_strata((notice,))


def test_openimcc_feo_row_flags_a_changed_condensate_digest() -> None:
    actual_digest = "a" * 64
    sources = _openimcc_sources(
        pack_version=_OPENIMCC_DEFAULT_VERSION,
        pack_digest=_OPENIMCC_DEFAULT_PACK_DIGEST,
        condensate_digest=actual_digest,
    )
    context, _experiment, reference, prediction = _case(Engine.OPENIMCC, sources)

    residual, candidate = compile_residual(
        reference, Engine.OPENIMCC, context=context, prediction=prediction
    )

    _assert_unverified_basis(residual, candidate, prediction.value, {
        "reason": "openimcc_feo_condensate_table_digest_mismatch",
        "expected_condensate_table_digest": _CONDENSATE_DIGEST,
        "actual_condensate_table_digest": actual_digest,
    })


def test_openimcc_closed_redox_feo_row_flags_changed_redox_pack_digest() -> None:
    actual_digest = "c" * 64
    context, _experiment, reference, prediction = _case(
        Engine.OPENIMCC,
        (f"openimcc-redox-pack:sha256:{actual_digest}",),
    )

    residual, candidate = compile_residual(
        reference, Engine.OPENIMCC, context=context, prediction=prediction
    )

    _assert_unverified_basis(residual, candidate, prediction.value, {
        "reason": "openimcc_feo_redox_pack_digest_mismatch",
        "expected_redox_pack_digest": _OPENIMCC_DEFAULT_REDOX_PACK_DIGEST,
        "actual_redox_pack_digest": actual_digest,
    })


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_openimcc_feo_row_flags_when_gas_load_loses_condensate_identity(
    monkeypatch: pytest.MonkeyPatch, raw_predictions,
) -> None:
    import openimcc

    from simulator.diagnostic_helpers.binary_pot_battery import open_battery_engine

    def fail_gas_load():
        raise RuntimeError("test gas datapack failure")

    monkeypatch.setattr(openimcc, "load_gas_datapack", fail_gas_load)
    handle = open_battery_engine("openimcc")
    assert handle.available, handle.unavailable_reason
    assert "engine_binding_identity" not in handle.identity
    assert "condensate_table_digest" not in handle.identity
    assert handle.identity["gas_load_failure"] == (
        "RuntimeError: test gas datapack failure"
    )

    context, _experiment, reference, _prediction = _case(
        Engine.OPENIMCC,
        (),
    )
    residual, candidate = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=context,
        handles={"openimcc": handle},
    )

    _assert_unverified_basis(residual, candidate, raw_predictions[0].value, {
        "reason": "openimcc_feo_gas_datapack_load_failed_condensate_identity_missing",
        "gas_load_failure": "RuntimeError: test gas datapack failure",
        "missing_identity": "condensate_table_digest",
    })


@pytest.fixture(scope="module")
def distin_migration():
    root = Path(REPO_ROOT)
    migrator = Migrator(root=root)
    for name in (
        "holzheid-1997-feo-nio-coo-activity-metal-saturated",
        "distin-1971-ferrous-silicate-melts",
    ):
        migrator._migrate_extract(root / "data/literature/extracts" / f"{name}.yaml")
    migrator.finalize()
    return migrator.result


@pytest.fixture(scope="module")
def janaf_redox_pack():
    from openimcc import redox
    from openimcc.redox_pack import load_redox_pack

    return load_redox_pack(Path(redox.__file__).parent / "data/packs/openimcc-redox-v1.json")


def test_redox_fe019_parent_skips_the_default_melt_shift(monkeypatch, janaf_redox_pack):
    from openimcc import profiles

    default = profiles.load_profile("openimcc")
    monkeypatch.setattr(type(default), "redox_pack", property(lambda self: janaf_redox_pack))
    sources = (
        f"openimcc-redox-pack:sha256:{janaf_redox_pack.canonical_digest}",
        f"openimcc-condensate-table:sha256:{_CONDENSATE_DIGEST}",
    )
    _, _, _, prediction = _case(Engine.OPENIMCC, sources)
    converted, refusal = score_module._canonicalize_activity_prediction(prediction)
    assert refusal is None
    assert converted.value == prediction.value
    assert any("Fe-019 to JANAF Fe-019" in n.reason for n in converted.notices)


def _score_distin(distin_migration):
    observation = next(
        row
        for row in distin_migration.observations.values()
        if row.source_id == "distin-1971-ferrous-silicate-melts"
        and row.observation_id.endswith("distin1971_t1_1880_1_4")
    )
    context = ScoreContext(
        works=distin_migration.works,
        experiments=distin_migration.experiments,
        observations=distin_migration.observations,
        benches=distin_migration.benches,
        root=Path(REPO_ROOT),
    )
    return compile_residual(
        observation,
        Engine.OPENIMCC,
        context=context,
        comparison_ids={observation.observation_id},
    )


# engine_cache_off: force the auxiliary gas lookup after the closed redox solve.
@pytest.mark.engine_cache_off
def test_closed_redox_preserves_produced_feo_without_auxiliary_table(
    distin_migration, monkeypatch, raw_predictions,
):
    import openimcc

    def missing_table():
        raise FileNotFoundError("missing condensates")

    monkeypatch.setattr(openimcc, "load_gas_datapack", missing_table)
    residual, candidate = _score_distin(distin_migration)
    _assert_unverified_basis(residual, candidate, raw_predictions[0].value, {
        "reason": "openimcc_feo_gas_datapack_load_failed_condensate_identity_missing",
        "gas_load_failure": "FileNotFoundError: missing condensates",
        "missing_identity": "condensate_table_digest",
    })


def test_distin_closed_redox_residual_pins_converted_value_and_serialized_line(
    distin_migration, janaf_redox_pack, raw_predictions,
) -> None:
    from openimcc import profiles, redox

    residual, candidate = _score_distin(distin_migration)
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.numeric.value == _DISTIN_1880_RESIDUAL_DEX
    assert candidate is not None
    assert (
        residual.numeric.operation.value,
        residual.numeric.unit,
        residual.numeric.value.as_tuple(),
        residual.numeric.decision_band,
        residual.numeric.metric_uncertainty,
        residual.numeric.verdict,
    ) == (
        "dex",
        "dimensionless",
        _DISTIN_1880_RESIDUAL_DEX.as_tuple(),
        None,
        None,
        None,
    )
    assert candidate.provenance == {
        "selected_oxygen_condition": {
            "fo2_tier": 3,
            "physics_rung": None,
            "route": "openimcc_closed_fe_metal_saturation",
            "value_Pa": "0.02022084627693526699090953590",
        }
    }
    # Fe(metal) + 1/2 O2 = FeO(l), with unit metal activity, gives
    # ln a_FeO = ln K_Fe + 1/2 ln(fO2/bar) on each row's own basis.
    producer = profiles.load_profile("openimcc").redox_pack
    raw, = raw_predictions
    assert f"openimcc-redox-pack:sha256:{producer.canonical_digest}" in raw.coefficient_sources
    temperature = float(score_module.temperature_of(candidate.identity))
    assert temperature == 2153.15
    condition = candidate.provenance["selected_oxygen_condition"]
    fo2_bar = float(condition["value_Pa"]) / score_module.PA_PER_BAR
    for pack, activity in ((producer, raw.value), (janaf_redox_pack, candidate.value.point)):
        assert math.log(float(activity)) == pytest.approx(
            redox._ln_k_fe(pack, temperature) + 0.5 * math.log(fo2_bar), abs=1e-10
        )
    serialized = dumps_residual_line(residual, candidate).encode("utf-8")
    assert sha256(serialized).hexdigest() == _DISTIN_1880_RESIDUAL_SHA256


@pytest.mark.parametrize("pack_name", [
    "published-core", "published-ext", "d066-ext", "d066-kca-sensitivity",
])
@pytest.mark.parametrize("parent", ["SiO2", "FeO"])
def test_alternate_pack_activity_uses_its_declared_janaf_standard(pack_name, parent):
    import openimcc
    from simulator.melt_backend import openimcc_bridge

    melt = openimcc_bridge.evaluate(
        composition_mol={"FeO": 0.2, "SiO2": 0.8}, temperature_K=1800.0,
        pack=pack_name,
    )
    activity = Decimal(str(melt.parent_oxide_activities[parent]))
    assert activity > 0
    sources = _openimcc_sources(
        pack_version=melt.pack_version,
        pack_digest=melt.pack_digest,
        condensate_digest=openimcc.load_gas_datapack().condensate_table_digest,
    )
    context, _, reference, prediction = _case(
        Engine.OPENIMCC, sources, temperature_K=Decimal(1800), formula=parent,
    )
    residual, candidate = compile_residual(
        reference, Engine.OPENIMCC, context=context,
        prediction=replace(prediction, value=activity),
    )
    # These packs declare O-038 and Fe-019. Neither takes the default
    # D066 v4 shift, even when the battery uses the default gas table.
    assert residual.refusal is None
    assert residual.numeric is not None
    assert candidate.value.point == activity


def test_nondefault_openimcc_profile_flags_an_undeclared_feo_standard() -> None:
    sources = _openimcc_sources(
        pack_version="1.0.3-d066-ext-v1",
        pack_digest="b" * 64,
        condensate_digest=_CONDENSATE_DIGEST,
    )
    context, _experiment, reference, prediction = _case(Engine.OPENIMCC, sources)

    residual, candidate = compile_residual(
        reference, Engine.OPENIMCC, context=context, prediction=prediction
    )

    _assert_unverified_basis(residual, candidate, prediction.value, {
        "reason": "feo_activity_standard_not_declared",
        "engine": Engine.OPENIMCC.value,
        "profile": "1.0.3-d066-ext-v1",
        "actual_pack_digest": "b" * 64,
    })


def test_nonzero_feo_standard_conversion_matches_hand_value() -> None:
    converter = getattr(score_module, "_canonical_log10_activity", None)
    assert callable(converter)

    canonical = converter(
        Decimal("0"),
        Decimal("1649.15"),
        Decimal("9701.7"),
    )

    # Hand calculation from the ruling: 9701.7 J/mol / (R T ln 10) = 0.3073 dex.
    # Hand calculation from the ruling: 9701.7 J/mol at 1649.15 K is 0.3073 dex.
    assert float(canonical) == pytest.approx(0.3073, abs=0.00005)


def test_compile_residual_applies_nonzero_standard_conversion_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context, _experiment, reference, prediction = _case(
        Engine.INTERNAL_ANALYTICAL,
        ("nasa-cea-thermo",),
        temperature_K=Decimal("1649.15"),
    )
    monkeypatch.setattr(
        score_module,
        "_resolve_activity_standard",
        lambda _engine, _sources, *_args: (
            score_module._ActivityStandard(
                name="hand-value test",
                offset_j_mol=Decimal("9701.7"),
            ),
            None,
        ),
    )

    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        prediction=prediction,
    )

    assert residual.numeric is not None
    assert residual.numeric.operation.value == "dex"
    assert float(residual.numeric.value) == pytest.approx(0.3073, abs=0.00005)


@pytest.mark.parametrize("temperature", ["1950", "2000", "2200"])
@pytest.mark.parametrize("parent", ["FeO", "Na2O", "SiO2"])
def test_vapour_range_scorer_offset_matches_shipped_liquid_pair(parent, temperature):
    from openimcc.liquid_reference import parent_liquid_standard_offset

    sources = _openimcc_sources(
        pack_version=_OPENIMCC_DEFAULT_VERSION,
        pack_digest=_OPENIMCC_DEFAULT_PACK_DIGEST,
        condensate_digest=_CONDENSATE_DIGEST,
    )
    standard, refusal = score_module._resolve_activity_standard(
        Engine.OPENIMCC, sources, parent, Decimal(temperature), Quantity.ACTIVITY
    )
    assert refusal is None
    expected = parent_liquid_standard_offset(parent, float(temperature))
    assert standard.offset_j_mol == Decimal(str(expected.value_J_per_mol))


@pytest.mark.parametrize("engine, shift", [
    (Engine.INTERNAL_ANALYTICAL, -0.1882),
    (Engine.OPENIMCC, 0.0140),
])
def test_basu_oxygen_equilibrium_sets_prediction_frame(engine, shift):
    # Basu p.449 [1] + Drain p.1 (5) gives -148.523 kJ/mol at 1873 K.
    # Fe-019 interpolates to -155.270, DG46-MASSON65 adds 0.202 dex.
    sources = _openimcc_sources(
        pack_version=_OPENIMCC_DEFAULT_VERSION,
        pack_digest=_OPENIMCC_DEFAULT_PACK_DIGEST,
        condensate_digest=_CONDENSATE_DIGEST,
    ) if engine is Engine.OPENIMCC else ()
    context, _, reference, prediction = _case(engine, sources, temperature_K=Decimal(1873))
    extract = score_module.load_yaml(
        REPO_ROOT / "data/literature/extracts/basu-2008-feo-steelmaking.yaml"
    )
    reference = replace(reference, provenance=extract["provenance"])
    residual, _ = compile_residual(reference, engine, context=context, prediction=prediction)
    assert float(residual.numeric.value) == pytest.approx(shift, abs=0.001)


def test_doyle_store_keeps_measured_activity_and_converts_prediction_once(tmp_path):
    for directory in ("extracts", "extracts-v2"):
        path = Path("data/literature") / directory / "doyle-1988-feo-activity-multicomponent-magma.yaml"
        (tmp_path / path).parent.mkdir(parents=True)
        shutil.copyfile(REPO_ROOT / path, tmp_path / path)
    store = score_module.load_score_context(tmp_path)
    row = next(
        o for o in store.observations.values()
        if o.observation_id.endswith("doyle_1988_activity_p004_t01_r10_c1")
    )
    context, _, reference, prediction = _case(
        Engine.INTERNAL_ANALYTICAL, (), temperature_K=Decimal(1600)
    )
    identity = replace(reference.identity, reference_state=row.identity.reference_state)
    reference = replace(reference, identity=identity, provenance=row.provenance)
    residual, _ = compile_residual(
        reference, prediction.engine, context=context,
        predict=lambda engine, obs, **kwargs: replace(prediction, identity=obs.identity),
    )
    # Doyle (5) at 1600 K gives -161.047 kJ/mol vs -168.512 in Fe-019.
    assert float(residual.numeric.value) == pytest.approx(-0.2437, abs=0.0001)


def test_unverified_engine_keeps_native_activity_with_source_reference():
    sources = _openimcc_sources(
        pack_version=_OPENIMCC_DEFAULT_VERSION,
        pack_digest=_OPENIMCC_DEFAULT_PACK_DIGEST,
        condensate_digest="a" * 64,
    )
    context, _, row, prediction = _case(Engine.OPENIMCC, sources)
    doc = score_module.load_yaml(
        REPO_ROOT / "data/literature/extracts/basu-2008-feo-steelmaking.yaml"
    )
    residual, candidate = compile_residual(
        replace(row, provenance=doc["provenance"]), prediction.engine,
        context=context, prediction=prediction,
    )
    assert candidate.value.point == prediction.value
    assert residual.numeric.value == 0
    assert any(n.stated_default and n.stated_default.original_reason == "basis_unverified"
               for n in residual.notices)


@pytest.mark.parametrize("declaration", [
    {}, None, "invalid",
    {"equation": "unknown", "coefficients": [1, 2]},
    {"equation": "formation_J_mol"},
    {"equation": "formation_J_mol", "coefficients": [1, 2], "pressure_coefficients": [1, 2, 3]},
])
def test_unusable_declaration_predicts_and_flags(declaration):
    context, _, row, prediction = _case(Engine.INTERNAL_ANALYTICAL, ())
    if isinstance(declaration, dict) and "pressure_coefficients" in declaration:
        row = replace(row, identity=replace(row.identity, total_pressure_Pa=None))
    row = replace(row, provenance={"feo_activity_reference": declaration})
    residual, _ = compile_residual(
        row, prediction.engine, context=context,
        predict=lambda engine, obs, **kwargs: replace(prediction, identity=obs.identity),
    )
    assert residual.numeric.value == 0
    assert any(n.kind is score_module.NoticeKind.STATED_DEFAULT and n.stated_default
               and n.stated_default.original_reason == "feo_reference_unavailable"
               for n in residual.notices)


def _direct_context(source):
    migrator = Migrator(root=REPO_ROOT)
    migrator._migrate_extract(REPO_ROOT / f"data/literature/extracts/{source}.yaml")
    migrator.finalize()
    result = migrator.result
    return ScoreContext(works=result.works, experiments=result.experiments,
                        observations=result.observations, benches=result.benches)


@pytest.mark.parametrize("source,engine,shift", [
    ("banya-chiba-hikosaka-1980-feto-binary-solid-iron", Engine.INTERNAL_ANALYTICAL, -0.2748),
    ("banya-chiba-hikosaka-1980-feto-binary-solid-iron", Engine.OPENIMCC, 0.0199),
    ("doyle-1988-feo-activity-multicomponent-magma", Engine.INTERNAL_ANALYTICAL, -0.2437),
])
def test_diagnostic_scores_printed_activity_once(monkeypatch, source, engine, shift):
    from simulator.battery.score_run import _prepare_score_run

    context = _direct_context(source)
    row = next(o for o in context.observations.values()
               if (o.provenance or {}).get("feo_activity_reference")
               and score_module.temperature_of(o.identity) in (Decimal("1673.15"), Decimal(1600))
               and score_module.fusion_comparison_reference(o) is not o)
    diagnostic_context = replace(context, observations={row.observation_id: row})
    # Force selection through the diagnostic conversion pass alone.
    monkeypatch.setattr(score_module, "comparison_candidates", lambda context: ())
    monkeypatch.setattr(score_module, "diagnostic_references", lambda context: ())
    run = _prepare_score_run(diagnostic_context, engines=(engine,), rail=None, work_id=None,
                             limit=None, include_diagnostics=True, measured_only=False)
    selected, = run.refs
    assert selected == row
    predict = score_module._score_predict_with_engine
    native = []

    def capture(engine, obs, **kwargs):
        assert obs.value == row.value
        prediction = predict(engine, obs, **kwargs)
        native.append(prediction.value)
        return prediction

    monkeypatch.setattr(score_module, "_score_predict_with_engine", capture)
    residual, candidate = compile_residual(selected, engine, context=context)
    assert residual.numeric is not None, residual.refusal
    assert float((candidate.value.point / native[0]).log10()) == pytest.approx(shift, abs=0.0001)
    expected = float((native[0] / row.value.point).log10()) + shift
    assert float(residual.numeric.value) == pytest.approx(expected, abs=0.0001)


def test_plante_series_points_inherit_activity_reference():
    source = "kems-021-plante-1992-feo"
    rows = _direct_context(source).observations.values()
    points = [row for row in rows if "::T=1973:" in row.observation_id
              and score_module.quantity_token(row.identity) is Quantity.ACTIVITY]
    assert len(points) == 9
    assert all(row.provenance["feo_activity_reference"]["equation"] == "iron_boundary"
               for row in points)
    assert all("feo_activity_reference" not in (row.provenance or {})
               for row in rows if "::rows:" in row.observation_id)


def test_declared_coefficients_are_exact_decimals():
    """The store writes a float as text; an unquoted one would differ after a rebuild."""
    declared = 0
    for path in sorted((REPO_ROOT / "data/literature/extracts").glob("*.yaml")):
        text = path.read_text(encoding="utf-8")
        if "feo_activity_reference:" not in text and "fe2o3_activity_reference:" not in text:
            continue
        provenance = score_module.load_yaml(path)["provenance"]
        for key in ("feo_activity_reference", "fe2o3_activity_reference"):
            record = provenance.get(key)
            if record is None:
                continue
            declared += 1
            for field in ("coefficients", "pressure_coefficients"):
                assert all(type(x) in (int, str) for x in record.get(field, ())), (path.name, key)
    assert declared >= 12


def test_hayashi_direct_and_store_scope_reference_to_feo(tmp_path):
    source = "hayashi-2025-ca-fe-silicate-redox-activities"
    for directory in ("extracts", "extracts-v2"):
        path = Path("data/literature") / directory / f"{source}.yaml"
        (tmp_path / path).parent.mkdir(parents=True)
        shutil.copyfile(REPO_ROOT / path, tmp_path / path)
    stored = score_module.load_score_context(tmp_path).observations
    direct = _direct_context(source).observations
    # The overlay serves a store older than the extract, so only the ids and the
    # declaration have to agree here; notices follow at the next store rebuild.
    key = "feo_activity_reference"
    assert {
        oid: (row.provenance or {}).get(key) for oid, row in direct.items()
    } == {oid: (row.provenance or {}).get(key) for oid, row in stored.items()}
    for row in direct.values():
        matches = (
            isinstance(row.identity, score_module.Identity)
            and score_module.quantity_token(row.identity) is Quantity.ACTIVITY
            and row.identity.species.formula == "FeO"
        )
        assert ("feo_activity_reference" in (row.provenance or {})) == matches


@pytest.mark.parametrize("source,shift", [
    ("basu-2008-feo-steelmaking", -0.1882),
    ("shornikov-2008-redox-oxide-evaporation", 0.0),
])
def test_diagnostic_only_source_probes_engine(monkeypatch, source, shift):
    engine = Engine.INTERNAL_ANALYTICAL
    context, _, row, prediction = _case(engine, (), temperature_K=Decimal(1873))
    doc = score_module.load_yaml(REPO_ROOT / f"data/literature/extracts/{source}.yaml")
    row = replace(row, provenance=doc["provenance"])
    context = replace(context, observations={row.observation_id: row})
    monkeypatch.setattr(score_module, "comparison_candidates", lambda context: ())
    monkeypatch.setattr(score_module, "diagnostic_references", lambda context: (row,))
    calls = []

    def probe(engine, obs, **kwargs):
        calls.append(obs.value)
        return replace(prediction, identity=obs.identity)

    monkeypatch.setattr(score_module, "_score_predict_with_engine", probe)
    residuals, _ = score_module.score_store(context, engines=(engine,), include_diagnostics=True)
    # The internal engine scores both shared-ladder and intrinsic oxygen fugacity.
    assert calls == [row.value, row.value]
    assert len(residuals) == 2
    for residual in residuals:
        assert float(residual.numeric.value) == pytest.approx(shift, abs=0.0001)


@pytest.mark.parametrize("source,temperature,shift", [
    ("di-donato-granati-2000", "1873.15", -0.1688),
    ("kems-021-plante-1992-feo", "1973", -0.1347),
])
def test_iron_boundary_proxy_flags_extrapolation(source, temperature, shift):
    engine = Engine.INTERNAL_ANALYTICAL
    context, _, row, prediction = _case(engine, (), temperature_K=Decimal(temperature))
    doc = score_module.load_yaml(REPO_ROOT / f"data/literature/extracts/{source}.yaml")
    residual, _ = compile_residual(
        replace(row, provenance=doc["provenance"]), engine, context=context, prediction=prediction,
    )
    assert float(residual.numeric.value) == pytest.approx(shift, abs=0.0001)
    assert score_module.FLAGGED_STRATUM_OUT_OF_CERTIFIED_BAND in score_module.flagged_strata(
        residual.notices
    )
