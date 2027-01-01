"""Compilation tier: series cells as points, engine thermo, separate headline.

Printed anchors are JANAF Na-014 Na2O(l) at 2200 K: ΔfG° = −3.886 kJ/mol,
log10 Kf = 0.092. The Ellingham segment at that temperature is
4 Na(g)+O2 → 2 Na2O(l), dG = −7.4056 kJ/mol O2.
"""

from __future__ import annotations

import functools
import json
import re
import signal
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest
from tests._plugins.time_isolation import patch_module_time

from simulator.battery.compilation_tier import (
    _parse_product,
    _iter_compilation_series_cells,
    compilation_family,
    nasa9_fit_outcome,
    predict_thermo_attempt,
)
from simulator.battery.enums import (
    AdmissionStatus,
    AssetRole,
    AmountBasis,
    Authority,
    Engine,
    EvidenceClass,
    ExecutionState,
    IdentityEqualKind,
    MetricOperation,
    NoticeKind,
    PerBasis,
    Phase,
    Polymorph,
    Quantity,
    QUANTITY_UNITS,
    RefusalReason,
    ResidualStatus,
    residual_status_bucket,
    SourceRelation,
    UncertaintyKind,
    ValueKind,
)
from simulator.battery.identity import (
    assumed_gas_entropy_standard_pressure_Pa,
    assumed_crystal_standard_pressure_Pa,
    bar_to_pa,
    identity_equal,
    ideal_gas_entropy_pressure_shift_J_per_mol_K,
    log10K_from_delta_fG_kJ_mol,
    quantity_token,
    standard_pressure_delta_g_kJ_per_mol,
)
from simulator.battery.records import (
    Composition,
    Reaction,
    ReactionTerm,
    SourceFile,
    SourceFiles,
    Species,
    State,
    Uncertainty,
    Value,
)
from simulator.battery.score import (
    EnginePrediction,
    ScoreContext,
    compile_residual,
    comparison_candidates,
    decision_band_for,
    flagged_strata,
    headline_rows,
    predict_with_engine,
    render_score_report,
)
from simulator.chemistry.ellingham_thermo import (
    ELLINGHAM_FIT_SEGMENTS,
    ellingham_same_phase_extension,
)
from tests.battery import factories as F
from tests.engine_availability import (
    magemin_binary_available,
    thermoengine_registration,
)

_PRINTED_DFG = Decimal("-3.886")
_PRINTED_LOGK = Decimal("0.092")
_T = Decimal("2200")


def test_nasa9_fit_outcome_refuses_missing_value_key() -> None:
    row = {
        "comparison_channel": "nasa9_fit:internal-analytical",
        "quantity": Quantity.CP.value,
        "status": ResidualStatus.MATCH.value,
    }

    assert "value" not in row
    assert nasa9_fit_outcome(row) == (
        ResidualStatus.REFUSED.value,
        RefusalReason.NOT_PROBED.value,
    )


def _element_identity(
    formula: str,
    element: str,
    phase: Phase,
    quantity: Quantity,
    temperature_K: Decimal,
):
    species = Species(formula, phase)
    return replace(
        F.o2_identity(temperature_K),
        quantity=quantity,
        species=species,
        reaction=State.of(
            Reaction(
                (
                    ReactionTerm(species, Fraction(1)),
                    ReactionTerm(species, Fraction(-1)),
                )
            )
        ),
        formation_elements=State.of(((element, species),)),
    )


def _na2o_liquid(quantity: Quantity = Quantity.DELTA_FG):
    identity = F.oxide_identity(
        "Na2O",
        Phase.L,
        T_K=_T,
        per=PerBasis.MOL_SPECIES,
        metal_formula="Na",
        # 2200 K segment is 4 Na(g) + O2 -> 2 Na2O(l). Liquid Na is a
        # different element basis and must not receive this number.
        metal_phase=Phase.G,
        nu_metal=Fraction(4),
        nu_o2=Fraction(1),
    )
    if quantity is not Quantity.DELTA_FG:
        identity = replace(identity, quantity=quantity)
    return identity


def _pure_phase_identity(
    quantity: Quantity = Quantity.CP,
    *,
    polymorph: str | None = Polymorph.PERICLASE.value,
):
    identity = F.oxide_identity(
        "MgO",
        Phase.CR,
        T_K=Decimal("1000"),
        per=PerBasis.MOL_SPECIES,
        metal_formula="Mg",
        polymorph=(
            Polymorph.PERICLASE.value if polymorph is None else polymorph
        ),
    )
    if polymorph is None:
        identity = replace(
            identity,
            species=replace(
                identity.species,
                polymorph=State.unknown("printed polymorph unknown"),
            ),
        )
    return _pure_standard_identity(identity, quantity)


def _pure_standard_identity(identity, quantity: Quantity):
    return replace(
        identity,
        quantity=quantity,
        reaction=State.not_applicable("not a formation quantity"),
        formation_elements=State.not_applicable("not a formation quantity"),
    )


def _fusion_identity(
    quantity: Quantity,
    temperature: Decimal,
    *,
    formula: str = "MgO",
    polymorph: Polymorph = Polymorph.PERICLASE,
    phase: Phase = Phase.CR,
):
    identity = F.oxide_identity(
        formula,
        phase,
        T_K=temperature,
        per=PerBasis.MOL_SPECIES,
        polymorph=polymorph.value,
    )
    return replace(
        identity,
        quantity=quantity,
        per=State.not_applicable("not a fusion basis"),
        standard_pressure_Pa=State.not_applicable("not a pressure-dependent property"),
        reaction=State.not_applicable("not a formation quantity"),
        formation_elements=State.not_applicable("not a formation quantity"),
        subtype=State.of("solid_to_liquid"),
    )


def test_fusion_predictor_selects_the_stated_silica_polymorph_table() -> None:
    from simulator.battery.score import predict_with_engine

    experiment = F.tabulation_experiment()
    for polymorph, solid_table in (
        (Polymorph.QUARTZ, "O-037"),
        (Polymorph.CRISTOBALITE_HIGH, "O-035"),
    ):
        identity = _fusion_identity(
            Quantity.ENTHALPY_OF_FUSION,
            Decimal("1986"),
            formula="SiO2",
            polymorph=polymorph,
        )
        observation = F.observation(
            f"silica-fusion-{polymorph.value}",
            experiment.experiment_id,
            identity,
            Decimal("9.4"),
        )
        attempt = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, observation)
        assert attempt.value is not None
        assert attempt.coefficient_sources == (solid_table, "O-038")
        assert f"janaf-fusion:{solid_table}/O-038:" in attempt.call_evidence
        prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, observation)
        assert prediction.coefficient_sources == (solid_table, "O-038")


def test_fusion_predictor_refuses_unavailable_stated_polymorph() -> None:
    from simulator.battery.compilation_tier import _prediction_from_attempt
    from simulator.battery.score import predict_with_engine

    experiment = F.tabulation_experiment()
    identity = _fusion_identity(
        Quantity.ENTHALPY_OF_FUSION,
        Decimal("1986"),
        formula="SiO2",
        polymorph=Polymorph.TRIDYMITE,
    )
    observation = F.observation(
        "silica-fusion-tridymite",
        experiment.experiment_id,
        identity,
        Decimal("9.4"),
    )
    attempt = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, observation)
    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.IDENTITY_MISMATCH
    assert attempt.coefficient_sources == ()
    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, observation)
    assert prediction.coefficient_sources == ()
    predictions = []

    def predict_with_tier(engine, row, **_kwargs):
        prediction = _prediction_from_attempt(engine, row, attempt)
        predictions.append(prediction)
        return prediction

    residual, _ = compile_residual(
        observation,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(observation),
        comparison_ids=set(),
        predict=predict_with_tier,
    )
    assert residual.status is ResidualStatus.REFUSED
    assert predictions[0].coefficient_sources == ()


def test_fusion_predictor_refuses_a_stated_polymorph_on_an_unlisted_table(
    monkeypatch,
) -> None:
    from simulator.battery.generators import janaf
    from simulator.battery.score import predict_with_engine

    key = ("SiO2", "Tridymite")
    monkeypatch.setitem(janaf.JANAF_CRYSTAL_TABLE_IDS, key, ("O-999",))
    monkeypatch.setitem(janaf.JANAF_CRYSTAL_DICTIONARY, key, Polymorph.TRIDYMITE)

    experiment = F.tabulation_experiment()
    identity = _fusion_identity(
        Quantity.ENTHALPY_OF_FUSION,
        Decimal("1986"),
        formula="SiO2",
        polymorph=Polymorph.TRIDYMITE,
    )
    observation = F.observation(
        "silica-fusion-unlisted-table",
        experiment.experiment_id,
        identity,
        Decimal("9.4"),
    )
    attempt = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, observation)
    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.IDENTITY_MISMATCH
    assert predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, observation
    ).coefficient_sources == ()


def test_fusion_predictor_flags_an_unstated_polymorph_from_stable_tables() -> None:
    experiment = F.tabulation_experiment()
    identity = _fusion_identity(
        Quantity.ENTHALPY_OF_FUSION,
        Decimal("1986"),
        formula="SiO2",
        polymorph=Polymorph.CRISTOBALITE_HIGH,
    )
    identity = replace(
        identity,
        species=replace(
            identity.species,
            polymorph=State.unknown("printed polymorph unknown"),
        ),
    )
    observation = F.observation(
        "silica-fusion-unstated",
        experiment.experiment_id,
        identity,
        Decimal("9.4"),
    )
    attempt = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, observation)
    assert attempt.value is not None
    assert attempt.refusal_reason is None
    assert attempt.notices[0].kind is NoticeKind.DERIVATION_USES_COMPILATION
    assert "predictor used O-035 (cristobalite_high)" in attempt.notices[0].reason
    assert "alternatives: quartz" in attempt.notices[0].reason


def test_fusion_predictor_refuses_a_noncrystalline_solid_identity() -> None:
    experiment = F.tabulation_experiment()
    identity = _fusion_identity(
        Quantity.ENTHALPY_OF_FUSION,
        Decimal("3000"),
        phase=Phase.L,
    )
    observation = F.observation(
        "fusion-liquid-identity",
        experiment.experiment_id,
        identity,
        Decimal("77.028"),
    )
    attempt = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, observation)
    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.IDENTITY_MISMATCH


_VAPOROCK_GAS_TABLE = {
    "K": "K-005",
    "Fe": "Fe-008",
    "O2": "O-029",
    "Co": "Co-005",
}


def _require_registered_vaporock() -> None:
    from simulator.battery.compilation_tier import _registered_vaporock

    if _registered_vaporock() is None:
        pytest.skip("no registered VapoRock installation")


def _gas_thermo(
    formula: str = "K",
    quantity: Quantity = Quantity.CP,
    temperature_K: Decimal = Decimal("1200"),
):
    identity = F.o2_identity(temperature_K)
    identity = replace(
        identity,
        quantity=quantity,
        species=Species(formula, Phase.G),
        reaction=State.not_applicable("pure standard-state thermo"),
        formation_elements=State.not_applicable("not a formation quantity"),
    )
    return identity


def _same_table_gas(
    observation_id: str,
    formula: str,
    quantity: Quantity,
    temperature_K: Decimal,
    value: Decimal,
    **kwargs,
):
    """JANAF gas-thermo observation whose locator is that species' gas table."""

    from simulator.battery.records import Locator

    table_id = _VAPOROCK_GAS_TABLE[formula]
    return replace(
        F.observation(
            observation_id,
            "exp-1",
            _gas_thermo(formula, quantity, temperature_K),
            value,
            **kwargs,
        ),
        locator=Locator(table=table_id, record=table_id),
    )


def _context(*observations, works=None, experiments=None, origins=None):
    work = replace(
        F.work(),
        source_ids=("work-1", "janaf-4th", "nist-webbook", "nasa-glenn"),
    )
    experiment = F.tabulation_experiment()
    return ScoreContext(
        works=works or {work.work_id: work},
        experiments=experiments or {experiment.experiment_id: experiment},
        observations={obs.observation_id: obs for obs in observations},
        origins=origins or {},
        extract_review={obs.source_id or "": None for obs in observations},
        hostname="test",
    )


@pytest.mark.parametrize(
    ("formula", "element", "phase", "quantity", "temperature_K", "engine"),
    [
        (
            "O2", "O", Phase.G, Quantity.DELTA_FG, Decimal("298.15"),
            Engine.NASA_CEA_9,
        ),
        (
            "W", "W", Phase.CR, Quantity.LOG10_KF, Decimal("298.15"),
            Engine.INTERNAL_ANALYTICAL,
        ),
    ],
    ids=("o2_g_delta_fg", "w_cr_log10_kf"),
)
def test_definitional_elemental_formation_is_a_typed_exclusion(
    formula, element, phase, quantity, temperature_K, engine
):
    from simulator.battery.enums import ResidualExclusionKind

    identity = _element_identity(
        formula, element, phase, quantity, temperature_K
    )
    observation = F.observation(
        f"defzero-{formula}-{quantity.value}", "exp-1", identity, Decimal(0)
    )
    attempt = predict_thermo_attempt(engine, observation)
    assert attempt.exclusion is not None
    assert attempt.exclusion.kind is ResidualExclusionKind.DEFINITIONAL_IDENTITY
    assert attempt.exclusion.reaction == (
        f"{formula}({phase.value}) -> {formula}({phase.value})"
    )
    assert "reference state" in attempt.exclusion.reason

    residual, _ = compile_residual(
        observation,
        engine,
        context=_context(observation),
        comparison_ids=set(),
    )
    assert residual.status is ResidualStatus.EXCLUDED
    assert residual.exclusion == attempt.exclusion
    assert residual.numeric is None
    assert residual.refusal is None
    from simulator.battery.migrate import to_plain

    payload = to_plain(residual)
    assert isinstance(payload, dict)
    assert payload["status"] == ResidualStatus.EXCLUDED.value
    exclusion_payload = payload.get("exclusion")
    assert isinstance(exclusion_payload, dict)
    assert exclusion_payload["kind"] == "definitional-identity"
    assert exclusion_payload["reaction"] == attempt.exclusion.reaction


@pytest.mark.parametrize(
    (
        "formula",
        "element",
        "phase",
        "temperature_K",
        "element_reference",
        "reference_coefficient",
    ),
    [
        (
            "Na", "Na", Phase.G, Decimal("1000"), Species("Na", Phase.L),
            Fraction(-1),
        ),
        (
            "O", "O", Phase.G, Decimal("298.15"), Species("O2", Phase.G),
            Fraction(-1, 2),
        ),
    ],
    ids=("na_g_below_boiling", "o_g_atom"),
)
def test_nonreference_elemental_phase_is_not_definitional(
    formula,
    element,
    phase,
    temperature_K,
    element_reference,
    reference_coefficient,
):
    identity = _element_identity(
        formula, element, phase, Quantity.DELTA_FG, temperature_K
    )
    target = identity.species
    identity = replace(
        identity,
        reaction=State.of(
            Reaction(
                (
                    ReactionTerm(target, Fraction(1)),
                    ReactionTerm(element_reference, reference_coefficient),
                )
            )
        ),
    )
    observation = F.observation(
        f"not-defzero-{formula}", "exp-1", identity, Decimal(0)
    )
    attempt = predict_thermo_attempt(Engine.NASA_CEA_9, observation)
    assert attempt.exclusion is None
    assert attempt.value is not None
    observation = replace(observation, value=Value.point_of(attempt.value))
    residual, _ = compile_residual(
        observation,
        Engine.NASA_CEA_9,
        context=_context(observation),
        comparison_ids=set(),
    )
    assert residual.numeric is not None
    assert residual.status is not ResidualStatus.EXCLUDED


def test_same_element_reaction_with_different_phase_is_not_definitional():
    identity = _element_identity(
        "W", "W", Phase.CR, Quantity.DELTA_FG, Decimal("298.15")
    )
    target = identity.species
    identity = replace(
        identity,
        reaction=State.of(
            Reaction(
                (
                    ReactionTerm(target, Fraction(1)),
                    ReactionTerm(Species("W", Phase.L), Fraction(-1)),
                )
            )
        ),
    )
    observation = F.observation(
        "w-cr-from-liquid-is-not-definitional",
        "exp-1",
        identity,
        Decimal(0),
    )
    attempt = predict_thermo_attempt(Engine.NASA_CEA_9, observation)
    assert attempt.exclusion is None
    assert attempt.value is not None


def test_nonreference_crystal_allotrope_is_not_definitional():
    """Ca-003 beta at 298.15 K is not the alpha reference species."""

    from simulator.battery.compilation_tier import _reaction_label
    from simulator.battery.enums import ResidualExclusionKind
    from simulator.battery.generators.janaf import (
        _element_reference_state,
        _formation_basis_at_temperature,
    )
    from simulator.battery.migrate import make_species
    from simulator.battery.records import polymorph_token

    temperature = Decimal("298.15")
    reference_state, _count, _locator, _note, _convention = (
        _element_reference_state("Ca", temperature)[:5]
    )
    assert reference_state.is_value
    reference = reference_state.value
    assert polymorph_token(reference) is Polymorph.ALPHA
    beta = make_species("Ca", State.of(Phase.CR), State.of(Polymorph.BETA))
    basis = _formation_basis_at_temperature("Ca", beta, temperature)
    assert basis.reaction.is_value
    label = _reaction_label(basis.reaction.value)
    assert label != "Ca(cr) -> Ca(cr)"
    assert "Ca(cr,alpha)" in label
    assert "Ca(cr,beta)" in label
    identity = replace(
        F.o2_identity(temperature),
        quantity=Quantity.DELTA_FH,
        species=beta,
        reaction=basis.reaction,
        formation_elements=basis.formation_elements,
    )
    observation = F.observation(
        "ca-003-beta-298",
        "exp-1",
        identity,
        Decimal("1.056"),
    )
    attempt = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, observation)
    assert attempt.exclusion is None

    control = replace(
        identity,
        species=reference,
        reaction=State.of(
            Reaction(
                (
                    ReactionTerm(reference, Fraction(1)),
                    ReactionTerm(reference, Fraction(-1)),
                )
            )
        ),
    )
    control_observation = F.observation(
        "ca-alpha-identity-298",
        "exp-1",
        control,
        Decimal(0),
    )
    control_attempt = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL, control_observation
    )
    assert control_attempt.exclusion is not None
    assert (
        control_attempt.exclusion.kind
        is ResidualExclusionKind.DEFINITIONAL_IDENTITY
    )
    assert control_attempt.exclusion.reaction != "Ca(cr) -> Ca(cr)"
    assert "Ca(cr,alpha)" in control_attempt.exclusion.reaction
    assert "beta" not in control_attempt.exclusion.reaction


_OBS_V2 = (
    Path(__file__).resolve().parents[2] / "data" / "literature" / "observations-v2"
)


def _stored_point(relative, *, quantity, temperature, formula, point=None):
    """One stored observation. The predicate then sees that identity unchanged."""

    from simulator.battery.migrate import load_yaml, observation_from_plain

    payload = load_yaml(_OBS_V2 / relative)
    temperature_text = format(temperature, "f") if isinstance(temperature, Decimal) else str(temperature)
    for item in payload["observations"]:
        identity = item["identity"]
        if identity["quantity"]["value"] != quantity:
            continue
        if identity["species"]["formula"] != formula:
            continue
        if str(identity["temperature_K"].get("value")) != temperature_text:
            continue
        if point is not None and str(item["value"].get("point")) != str(point):
            continue
        return observation_from_plain(item)
    raise AssertionError(f"no stored point in {relative}")


def _exclusion(observation):
    from simulator.battery.compilation_tier import (
        _definitional_identity_exclusion,
        _explicit_reaction,
    )

    identity = observation.identity
    return _definitional_identity_exclusion(
        identity,
        _explicit_reaction(identity),
        identity.temperature_K.value,
        source_id=observation.source_id,
    )


def test_canonical_allotrope_and_source_schedule_are_definitional():
    """Reference-species identity, including a printed nonzero that resolves."""

    from simulator.battery.compilation_tier import _point_is_definitional
    from simulator.battery.enums import ResidualExclusionKind
    from simulator.battery.generators.janaf import _element_reference_state
    from simulator.battery.migrate import make_species
    from simulator.battery.polymorph_dictionary import canonical_element_allotrope
    from simulator.battery.records import polymorph_token

    assert canonical_element_allotrope("B", "beta") == "beta_rhombohedral"
    assert (
        canonical_element_allotrope("B", "beta_rhombohedral") == "beta_rhombohedral"
    )
    assert canonical_element_allotrope("Ca", "beta") == "beta"
    assert canonical_element_allotrope("P", "red_iv") == "red_iv"
    assert canonical_element_allotrope("P", "red_v") == "red_v"
    assert canonical_element_allotrope("P", "black") == "black"
    assert canonical_element_allotrope("C", "graphite") == "graphite"
    assert canonical_element_allotrope("C", "diamond") == "diamond"
    assert canonical_element_allotrope("C", "graphite") != canonical_element_allotrope(
        "C", "diamond"
    )

    def assert_definitional(observation, fragment):
        exclusion = _exclusion(observation)
        assert exclusion is not None
        assert exclusion.kind is ResidualExclusionKind.DEFINITIONAL_IDENTITY
        assert fragment in exclusion.reason
        assert _point_is_definitional(
            observation.identity, source_id=observation.source_id
        )
        attempt = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, observation)
        assert attempt.exclusion == exclusion
        assert attempt.value is None
        assert attempt.refusal_reason is None

    sodium = _stored_point(
        "compilations-robie-waldbaum-1968-usgs-b1259/b1259-ht-0031-sodium-reference-state.yaml",
        quantity="delta_fG",
        temperature="298.15",
        formula="Na",
        point="0",
    )
    assert polymorph_token(sodium.identity.species) is Polymorph.BCC
    assert sodium.value.point == Decimal("0")
    assert_definitional(sodium, "Na(cr,bcc)")

    aluminum = _stored_point(
        "compilations-robie-waldbaum-1968-usgs-b1259/b1259-298k-0003-aluminum.yaml",
        quantity="delta_fG",
        temperature="298.15",
        formula="Al",
        point="0",
    )
    assert polymorph_token(aluminum.identity.species) is None
    assert_definitional(aluminum, "Al(cr)")

    calcium = _stored_point(
        "compilations-robie-waldbaum-1968-usgs-b1259/b1259-298k-0018-calcium.yaml",
        quantity="delta_fG",
        temperature="298.15",
        formula="Ca",
        point="0",
    )
    assert polymorph_token(calcium.identity.species) is None
    assert_definitional(calcium, "Ca(cr,alpha)")

    phosphorus = _stored_point(
        "compilations-robie-waldbaum-1968-usgs-b1259/b1259-298k-0061-phosphorus.yaml",
        quantity="delta_fG",
        temperature="298.15",
        formula="P",
    )
    assert polymorph_token(phosphorus.identity.species) is Polymorph.RED
    assert phosphorus.value.point == Decimal("0")
    assert_definitional(phosphorus, "P(cr,red)")
    janaf_phosphorus = replace(phosphorus, source_id="nist-janaf-4th")
    assert _exclusion(janaf_phosphorus) is None

    reference_state, _count, _locator, _note, _convention = _element_reference_state(
        "B", Decimal("298.15")
    )[:5]
    assert reference_state.is_value
    beta = reference_state.value
    assert polymorph_token(beta) is Polymorph.BETA
    beta_rhombohedral = make_species(
        "B", State.of(Phase.CR), State.of(Polymorph.BETA_RHOMBOHEDRAL)
    )
    boron = replace(
        F.o2_identity(Decimal("298.15")),
        quantity=Quantity.DELTA_FH,
        species=beta_rhombohedral,
        reaction=State.of(
            Reaction(
                (
                    ReactionTerm(beta_rhombohedral, Fraction(1)),
                    ReactionTerm(beta, Fraction(-1)),
                )
            )
        ),
        formation_elements=State.of((("B", beta),)),
    )
    for temperature in (
        Decimal("100"),
        Decimal("200"),
        Decimal("250"),
        Decimal("298.15"),
        Decimal("300"),
        Decimal("350"),
        Decimal("400"),
        Decimal("450"),
        Decimal("500"),
    ):
        boron_at = replace(boron, temperature_K=State.of(temperature))
        observation = F.observation(
            "nist-janaf-4th:B-002:delta_fH",
            "exp-1",
            boron_at,
            Decimal("0"),
            source_id="nist-janaf-4th",
        )
        exclusion = _exclusion(observation)
        assert exclusion is not None
        assert exclusion.kind is ResidualExclusionKind.DEFINITIONAL_IDENTITY
        assert "B(cr,beta_rhombohedral)" in exclusion.reason
        assert "B(cr,beta)" in exclusion.reaction
        assert "B(cr,beta_rhombohedral)" in exclusion.reaction
    liquid_range = replace(boron, temperature_K=State.of(Decimal("2400")))
    assert _exclusion(
        F.observation(
            "nist-janaf-4th:B-002:delta_fH:liquid-range",
            "exp-1",
            liquid_range,
            Decimal("0"),
            source_id="nist-janaf-4th",
        )
    ) is None

    cobalt = _stored_point(
        "compilations-robie-hemingway-fisher-1978-usgs-b1452/robie-hemingway-fisher-1978-usgs-b1452-0020.yaml",
        quantity="log10_Kf",
        temperature="700",
        formula="Co",
        point="0.0011",
    )
    assert cobalt.value.point == Decimal("0.0011")
    assert polymorph_token(cobalt.identity.species) is Polymorph.REFERENCE
    # JANAF Co-001 at 700 K is crystal alpha, below the transition row that
    # brackets the upper series. The printed 0.0011 is not the input.
    assert_definitional(cobalt, "Co(cr,alpha)")


def test_unresolved_or_other_allotrope_stays_scored():
    """A different allotrope stays scored. An unresolved lookup is not an exclusion."""

    from simulator.battery.compilation_tier import _point_is_definitional
    from simulator.battery.generators.janaf import (
        _element_reference_state,
        _formation_basis_at_temperature,
    )
    from simulator.battery.migrate import make_species
    from simulator.battery.records import phase_token, polymorph_token

    def assert_scored(observation):
        assert _exclusion(observation) is None
        assert not _point_is_definitional(
            observation.identity, source_id=observation.source_id
        )

    diamond = _stored_point(
        "compilations-robie-waldbaum-1968-usgs-b1259/b1259-298k-0017-diamond.yaml",
        quantity="delta_fG",
        temperature="298.15",
        formula="C",
        point="2.899512",
    )
    assert diamond.value.point == Decimal("2.899512")
    assert "as_published='693'" in diamond.locator.note
    assert polymorph_token(diamond.identity.species) is Polymorph.DIAMOND
    carbon, _count, _locator, _note, _convention = _element_reference_state(
        "C", Decimal("298.15")
    )[:5]
    assert carbon.is_value
    assert phase_token(carbon.value) is Phase.CR
    assert polymorph_token(carbon.value) is Polymorph.GRAPHITE
    assert_scored(diamond)

    graphite_product = _stored_point(
        "compilations-robie-waldbaum-1968-usgs-b1259/b1259-298k-0016-graphite.yaml",
        quantity="delta_fG",
        temperature="298.15",
        formula="C",
        point="0",
    )
    assert polymorph_token(graphite_product.identity.species) is None
    graphite_exclusion = _exclusion(graphite_product)
    assert graphite_exclusion is not None
    assert "C(cr,graphite)" in graphite_exclusion.reason
    assert _point_is_definitional(
        graphite_product.identity, source_id=graphite_product.source_id
    )

    carbon_reference = _stored_point(
        "compilations-robie-waldbaum-1968-usgs-b1259/b1259-ht-0010-carbon-reference-state.yaml",
        quantity="delta_fG",
        temperature="298.15",
        formula="C",
        point="0",
    )
    assert polymorph_token(carbon_reference.identity.species) is Polymorph.REFERENCE
    reference_exclusion = _exclusion(carbon_reference)
    assert reference_exclusion is not None
    assert "C(cr,graphite)" in reference_exclusion.reason
    assert _point_is_definitional(
        carbon_reference.identity, source_id=carbon_reference.source_id
    )

    bulletin_diamond = _stored_point(
        "compilations-robie-hemingway-fisher-1978-usgs-b1452/robie-hemingway-fisher-1978-usgs-b1452-0015.yaml",
        quantity="delta_fG",
        temperature="298.15",
        formula="C",
        point="2.9",
    )
    assert bulletin_diamond.value.point == Decimal("2.9")
    assert polymorph_token(bulletin_diamond.identity.species) is Polymorph.DIAMOND
    assert_scored(bulletin_diamond)

    from simulator.battery.migrate import _b677_element_reactant

    bulletin = _b677_element_reactant("C", Decimal("298.15"))
    assert bulletin is not None and bulletin.species is not None
    assert polymorph_token(bulletin.species) is Polymorph.GRAPHITE
    monoxide = _formation_basis_at_temperature(
        "CO", Species("CO", Phase.G), Decimal("298.15")
    )
    assert monoxide.reaction.is_value
    monoxide_carbon = next(
        term.species
        for term in monoxide.reaction.value.terms
        if term.species.formula == "C"
    )
    assert polymorph_token(monoxide_carbon) is Polymorph.GRAPHITE

    monoclinic = _stored_point(
        "compilations-robie-waldbaum-1968-usgs-b1259/b1259-298k-0067-monoclinic-sulfur.yaml",
        quantity="delta_fG",
        temperature="298.15",
        formula="S",
        point="0.108784",
    )
    assert monoclinic.value.point == Decimal("0.108784")
    assert polymorph_token(monoclinic.identity.species) is Polymorph.MONOCLINIC
    assert_scored(monoclinic)

    red_iv = make_species("P", State.of(Phase.CR), State.of(Polymorph.RED_IV))
    basis = _formation_basis_at_temperature("P", red_iv, Decimal("298.15"))
    assert basis.reaction.is_value
    reactant = next(
        term.species
        for term in basis.reaction.value.terms
        if term.coefficient < 0
    )
    assert polymorph_token(reactant) is Polymorph.BETA
    p005 = F.observation(
        "nist-janaf-4th:P-005",
        "exp-1",
        replace(
            F.o2_identity(Decimal("298.15")),
            quantity=Quantity.DELTA_FH,
            species=red_iv,
            reaction=basis.reaction,
            formation_elements=basis.formation_elements,
        ),
        Decimal("-10.714"),
        source_id="nist-janaf-4th",
    )
    assert p005.value.point == Decimal("-10.714")
    assert_scored(p005)

    disulfur = _stored_point(
        "compilations-robie-hemingway-fisher-1978-usgs-b1452/robie-hemingway-fisher-1978-usgs-b1452-0068.yaml",
        quantity="delta_fG",
        temperature="298.15",
        formula="S2",
        point="79.453",
    )
    octa = _stored_point(
        "compilations-robie-hemingway-fisher-1978-usgs-b1452/robie-hemingway-fisher-1978-usgs-b1452-0069.yaml",
        quantity="delta_fG",
        temperature="298.15",
        formula="S8",
        point="48.836",
    )
    assert disulfur.value.point == Decimal("79.453")
    assert octa.value.point == Decimal("48.836")
    assert phase_token(disulfur.identity.species) is Phase.G
    assert phase_token(octa.identity.species) is Phase.G
    assert_scored(disulfur)
    assert_scored(octa)


@pytest.mark.parametrize("quantity", (Quantity.CP, Quantity.S))
def test_definitional_species_nonformation_thermo_remains_scored(quantity):
    species = Species("O2", Phase.G)
    legal = replace(_gas_thermo("O2", quantity, Decimal("298.15")), species=species)
    # Cp and S permit reaction only as not_applicable. The formation gate
    # still has to see the identity reaction; stripping it would skip the gate.
    identity = replace(
        legal,
        reaction=State.of(
            Reaction(
                (
                    ReactionTerm(species, Fraction(1)),
                    ReactionTerm(species, Fraction(-1)),
                )
            )
        ),
    )
    predicted = F.observation(
        f"o2-{quantity.value}-298", "exp-1", identity, Decimal(0)
    )
    attempt = predict_thermo_attempt(Engine.NASA_CEA_9, predicted)
    assert attempt.exclusion is None
    assert attempt.value is not None
    observation = replace(
        F.observation(f"o2-{quantity.value}-298-scored", "exp-1", legal, Decimal(0)),
        value=Value.point_of(attempt.value),
    )
    residual, _ = compile_residual(
        observation,
        Engine.NASA_CEA_9,
        context=_context(observation),
        comparison_ids=set(),
    )
    assert residual.numeric is not None
    assert residual.status is not ResidualStatus.EXCLUDED


def test_definitional_count_is_out_of_per_rail_headline_denominator():
    observation = F.observation(
        "defzero-o2-headline",
        "exp-1",
        _element_identity(
            "O2", "O", Phase.G, Quantity.DELTA_FG, Decimal("298.15")
        ),
        Decimal(0),
    )
    context = _context(observation)
    residual, _ = compile_residual(
        observation,
        Engine.NASA_CEA_9,
        context=context,
        comparison_ids=set(),
    )
    matching = [
        row
        for row in headline_rows(
            (residual,),
            context=context,
            tier="compilation",
            engines=(Engine.NASA_CEA_9,),
        )
        if row["rail"] == residual.rail.value
        and row["engine"] == Engine.NASA_CEA_9.value
    ]
    assert matching
    assert sum(row["n_definitional"] for row in matching) == 1
    assert sum(row["n_candidates"] for row in matching) == 0
    assert sum(row["n_refused"] for row in matching) == 0
    assert sum(row["n_scored"] for row in matching) == 0


def test_residual_status_bucket_exhaustively_classifies_every_status():
    from simulator.battery.score import _legacy_bucket, numeric_comparison_available

    expected = {
        ResidualStatus.CONSISTENT_WITH_BOUND: "numeric",
        ResidualStatus.MATCH: "numeric",
        ResidualStatus.MISMATCH: "numeric",
        ResidualStatus.NO_BAND: "numeric",
        ResidualStatus.REFUSED: "refused",
        ResidualStatus.EXCLUDED: "excluded",
    }
    assert set(expected) == set(ResidualStatus)
    assert {
        status: residual_status_bucket(status) for status in ResidualStatus
    } == expected
    assert not numeric_comparison_available(ResidualStatus.EXCLUDED)
    assert _legacy_bucket(
        {
            "status": ResidualStatus.EXCLUDED.value,
            "score_eligible": True,
            "numeric": {"value": "0"},
        }
    ) == "excluded"


def test_nasa9_fit_definitional_counts_are_not_refusals():
    from simulator.battery.score_report_data import nasa9_fit_comparison_report_data

    data = nasa9_fit_comparison_report_data(
        (
            {
                "comparison_channel": "nasa9_fit:nasa-cea-9",
                "quantity": Quantity.DELTA_FG.value,
                "status": ResidualStatus.EXCLUDED.value,
                "value": None,
                "exclusion": {"kind": "definitional-identity"},
            },
            {
                "comparison_channel": "nasa9_fit:nasa-cea-9",
                "quantity": Quantity.DELTA_FG.value,
                "status": ResidualStatus.REFUSED.value,
                "value": None,
                "refusal_reason": "unsupported",
            },
        )
    )
    assert data.counts == (("nasa-cea-9", "delta_fG", 2, 0, 1, 1),)
    assert len(data.refusals) == 1


def test_legacy_residual_serialization_omits_optional_exclusion():
    from simulator.battery.migrate import to_plain

    residual = F.residual(
        "legacy-residual", "legacy-observation", status=ResidualStatus.MATCH
    )
    payload = to_plain(residual)
    assert isinstance(payload, dict)
    assert "exclusion" not in payload


class _CpuTimerProbeBackend:
    def __init__(self, marker_path: str) -> None:
        self.marker_path = Path(marker_path)

    def equilibrate(self, **_kwargs):
        remaining_s, _interval_s = signal.getitimer(signal.ITIMER_PROF)
        with self.marker_path.open("a", encoding="utf-8") as marker:
            marker.write(f"{remaining_s:.9f}\n")
        from simulator.melt_backend.base import EquilibriumResult

        return EquilibriumResult(
            liquid_fraction=1.0,
            phase_compositions={"liquid": {"SiO2": 50.0}},
            vapor_pressures_Pa={"Na": 1.0, "Al2O": 1.0},
        )


def _bootstrap_ia_timer_probe(
    engine: str,
    engine_settings=None,
    *,
    marker_path: str,
):
    from simulator.diagnostic_helpers.binary_pot_battery import (
        EngineHandle,
        _IsolatedCellEngine,
    )

    handle = EngineHandle(
        name=engine,
        backend=_CpuTimerProbeBackend(marker_path),
        available=True,
        unavailable_reason=None,
        takes_fo2=False,
        supports_intrinsic_fo2=False,
    )
    return _IsolatedCellEngine(handle, engine_settings), "cpu-timer-probe"


def test_compilation_census_isolates_each_ia_row_with_cpu_timer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from simulator.battery.compilation_tier import compilation_tier_census
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.battery.validity import GateOutcome
    import simulator.battery.score as score_module

    experiment = F.kems_experiment()
    composition = Composition(
        basis="ordered_complete_mole_inventory",
        components=(("SiO2", Decimal("0.5")), ("Na2O", Decimal("0.5"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )
    identity = replace(
        F.activity_identity(
            formula="SiO2",
            component_basis="SiO2",
            composition=composition,
        ),
        quantity=State.of(Quantity.P_PARTIAL),
        species=Species("Na", Phase.G),
        reservoir=State.not_applicable("mixture partial pressure"),
    )
    rows = tuple(
        F.observation(
            f"ia-compilation-census-{index}",
            experiment.experiment_id,
            identity,
            Decimal("0.5"),
            evidence=EvidenceClass.COMPILATION_ASSESSED,
            source_id="janaf-4th",
        )
        for index in range(2)
    )
    context = _context(*rows, experiments={experiment.experiment_id: experiment})
    monkeypatch.setattr(
        score_module, "run_validity_gates", lambda *args, **kwargs: GateOutcome(True)
    )
    timer_markers = tmp_path / "ia-census-timers.txt"
    battery._close_isolated_cell_workers()
    monkeypatch.setattr(
        battery,
        "_bootstrap_isolated_cell_engine",
        functools.partial(
            _bootstrap_ia_timer_probe,
            marker_path=str(timer_markers),
        ),
    )
    isolated_timeouts: list[float] = []
    run_isolated = battery._run_cell_in_subprocess

    def capture_isolated_call(*args, **kwargs):
        isolated_timeouts.append(kwargs["timeout_s"])
        return run_isolated(*args, **kwargs)

    monkeypatch.setattr(battery, "_run_cell_in_subprocess", capture_isolated_call)
    try:
        compilation_tier_census(
            context,
            engines=(Engine.INTERNAL_ANALYTICAL,),
            audit_compile_residual=False,
        )
    finally:
        battery._close_isolated_cell_workers()

    assert isolated_timeouts == [
        battery._ENGINE_OUTER_TIMEOUT_S["internal-analytical"]
    ] * len(rows)
    timer_values = [float(line) for line in timer_markers.read_text().splitlines()]
    assert len(timer_values) == len(rows)
    assert all(
        0.0 < remaining_s <= battery._INTERNAL_ANALYTICAL_CPU_BUDGET_S
        for remaining_s in timer_values
    )


def test_compile_residual_keeps_custom_predictor_keyword_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.score as score_module
    from simulator.battery.records import Execution
    from simulator.battery.validity import GateOutcome

    experiment = F.tabulation_experiment()
    observation = F.observation(
        "custom-score-predictor",
        experiment.experiment_id,
        _na2o_liquid(Quantity.CP),
        Decimal("10"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    context = _context(
        observation,
        experiments={experiment.experiment_id: experiment},
    )
    monkeypatch.setattr(
        score_module, "run_validity_gates", lambda *args, **kwargs: GateOutcome(True)
    )
    received: list[str] = []

    def fixed_signature_predictor(engine, point, *, handles, experiment):
        received.append(point.observation_id)
        return EnginePrediction(
            engine=engine,
            channel=score_module.ENGINE_CHANNELS[engine],
            execution=Execution(ExecutionState.NOT_PROBED),
            coefficient_sources=score_module.ENGINE_COEFFICIENT_SOURCES[engine],
            lineage_complete=False,
            refusal_reason=RefusalReason.UNSUPPORTED,
            identity=point.identity,
        )

    monkeypatch.setattr(
        score_module, "predict_with_engine", fixed_signature_predictor
    )
    score_module.compile_residual(
        observation,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        handles={},
    )

    assert received == [observation.observation_id]


def test_compilation_no_band_label_uses_source_band_owners_reason() -> None:
    from simulator.battery.score import (
        _compilation_band_value_fields,
        _source_band_catalog,
    )

    experiment = F.tabulation_experiment()
    identity = replace(
        _na2o_liquid(Quantity.CP),
        reaction=State.not_applicable("not a formation quantity"),
        formation_elements=State.not_applicable("not a formation quantity"),
    )
    observations = tuple(
        F.observation(
            f"source-band-{index}",
            experiment.experiment_id,
            identity,
            Decimal(value),
            evidence=EvidenceClass.COMPILATION_ASSESSED,
            source_id=f"source-{index}",
        )
        for index, value in enumerate(("9", "10", "11"))
    )
    bands, _records, reasons = _source_band_catalog(_context(*observations), {})
    assert len(bands) == 1
    assert "n_sources=3" in next(iter(bands.values())).rule
    assert reasons == {}
    # The report probe has no emitted row band despite the owner's valid
    # three-source band. Rendering must use the owner's reason, not row count.
    assert _compilation_band_value_fields([], [], ())[
        "no_band_reason"
    ] is None

    _bands, _records, insufficient = _source_band_catalog(
        _context(observations[0]), {}
    )
    reason = next(iter(insufficient.values()))
    assert reason == "derived_band_insufficient_sources"
    assert _compilation_band_value_fields([], [], (reason,))[
        "no_band_reason"
    ] == reason


def _mgo_janaf_observation():
    experiment = F.tabulation_experiment()
    identity = F.oxide_identity(
        "MgO",
        Phase.CR,
        T_K=Decimal("1100"),
        per=PerBasis.MOL_SPECIES,
        polymorph=Polymorph.PERICLASE.value,
        metal_formula="Mg",
        nu_metal=Fraction(1),
        nu_o2=Fraction(1, 2),
    )
    return F.observation(
        "janaf-4th::Mg-008:T=1100",
        experiment.experiment_id,
        identity,
        Decimal("-481.399"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="janaf-4th",
    )


def _nasa9_fit_test_case():
    from simulator.battery.compilation_tier import _nasa9_fit_phase_label
    from simulator.battery.generators.compilation_thermo_fits import load_sidecar
    from simulator.battery.generators.janaf import generate_table
    from simulator.reference_data.janaf import TABLES_DIR, load_table_document

    table_id = "O-037"
    record = next(
        row
        for row in load_sidecar()
        if row["source_record_id"] == table_id
        and row["status"] == "accepted"
        and row["phase"] == "cr:beta"
        and row["residual_summary"][Quantity.CP.value]["max_abs"]
        <= row["residual_summary"][Quantity.CP.value]["gate_tolerance"]
    )
    table_path = TABLES_DIR / f"{table_id}.yaml"
    accepted_owner = generate_table(
        load_table_document(table_path), source_path=str(table_path)
    )
    observation = next(
        observation
        for observation in accepted_owner.observations
        if observation.locator is not None
        and observation.locator.record == table_id
        and observation.identity.quantity.is_value
        and observation.identity.quantity.value is Quantity.CP
        and _nasa9_fit_phase_label(observation.identity) == record["phase"]
    )
    experiment = replace(
        F.tabulation_experiment(), experiment_id=observation.experiment_id
    )
    context = _context(
        observation,
        experiments={experiment.experiment_id: experiment},
    )
    point = next(
        point
        for point in _iter_compilation_series_cells(observation)
        if point.identity.temperature_K.is_value
        and record["validity"]["T_min_K"]
        <= float(point.identity.temperature_K.value)
        <= record["validity"]["T_max_K"]
    )
    return record, context, point


def test_nasa9_fit_grid_uses_declared_endpoints_and_density_cap() -> None:
    from simulator.battery.compilation_tier import _nasa9_fit_temperature_grid

    sparse = _nasa9_fit_temperature_grid(Decimal("200"), Decimal("1000"))
    assert sparse == tuple(Decimal(value) for value in range(200, 1001, 100))

    dense = _nasa9_fit_temperature_grid(Decimal("200"), Decimal("2000"))
    assert len(dense) == 11
    assert dense[0] == Decimal("200")
    assert dense[-1] == Decimal("2000")
    assert len(set(b - a for a, b in zip(dense, dense[1:]))) == 1
    assert all(
        Decimal("200") <= temperature <= Decimal("2000") for temperature in dense
    )


def test_nasa9_formation_fit_grid_rebinds_janaf_frame_at_each_temperature(
    monkeypatch,
) -> None:
    import simulator.battery.compilation_tier as compilation_tier
    import simulator.battery.score as score
    from simulator.battery.compilation_tier import (
        ThermoAttempt,
        _nasa9_fit_comparisons,
        _nasa9_fit_temperature_grid,
    )
    from simulator.battery.enums import QUANTITY_UNITS
    from simulator.battery.generators.compilation_thermo_fits import load_sidecar
    from simulator.battery.generators.janaf import (
        _formation_basis_at_temperature,
        generate_table,
    )
    from simulator.reference_data.janaf import TABLES_DIR, load_table_document

    fit_records = load_sidecar()
    record = next(
        row
        for row in fit_records
        if row.get("record_id") == "nist-janaf-4th:Al-004:l:1000:3000"
        and row.get("status") == "accepted"
    )
    formation_records = [
        fit_record
        for fit_record in fit_records
        if fit_record.get("status") == "accepted"
        and fit_record.get("formation_capable")
        and isinstance(fit_record.get("printed_formation_cells"), list)
    ]
    table_ids = sorted(
        {
            str(reference["table_id"])
            for fit_record in formation_records
            for reference in fit_record["printed_formation_cells"]
            if isinstance(reference, dict) and reference.get("table_id")
        }
    )
    source_observations = tuple(
        observation
        for table_id in table_ids
        for observation in generate_table(
            load_table_document(TABLES_DIR / f"{table_id}.yaml"),
            source_path=str(TABLES_DIR / f"{table_id}.yaml"),
        ).observations
    )
    source_observations = tuple(
        observation
        for observation in source_observations
        if observation.identity.quantity.is_value
        and observation.identity.quantity.value
        in {Quantity.DELTA_FH, Quantity.DELTA_FG}
    )
    experiments = {
        experiment_id: replace(
            F.tabulation_experiment(), experiment_id=experiment_id
        )
        for experiment_id in {obs.experiment_id for obs in source_observations}
    }
    context = _context(
        *source_observations,
        experiments=experiments,
    )
    source_by_id = {obs.observation_id: obs for obs in source_observations}

    lineage_by_reference = {}
    compile_with_lineage = score._compile_residual_with_lineage

    def capture_lineage(reference, *args, **kwargs):
        result = compile_with_lineage(reference, *args, **kwargs)
        if reference.observation_id.startswith("nasa9-fit::"):
            lineage_by_reference[reference.observation_id] = kwargs[
                "lineage_observation_id"
            ]
        return result

    monkeypatch.setattr(score, "_compile_residual_with_lineage", capture_lineage)

    def echo_fit(_engine, observation, **_kwargs):
        quantity = observation.identity.quantity.value
        return ThermoAttempt(
            value=observation.value.point,
            unit=QUANTITY_UNITS[quantity],
            authority=Authority.BRIDGE,
            notices=(),
            refusal_reason=None,
            refusal_detail={},
            call_evidence="formation-frame-test",
            coefficient_sources=(),
        )

    monkeypatch.setattr(compilation_tier, "predict_thermo_attempt", echo_fit)
    comparisons = _nasa9_fit_comparisons(
        context,
        engines=(Engine.NASA_CEA_9,),
        invoke_pure_phase=False,
        fit_records=fit_records,
    )
    formation_comparisons = [
        item
        for item in comparisons
        if item.quantity in {Quantity.DELTA_FH, Quantity.DELTA_FG}
    ]
    al_delta_fh = [
        item
        for item in formation_comparisons
        if item.quantity is Quantity.DELTA_FH
        and item.record["record_id"] == record["record_id"]
    ]
    expected_grid = _nasa9_fit_temperature_grid(
        Decimal(str(record["validity"]["T_min_K"])),
        Decimal(str(record["validity"]["T_max_K"])),
    )
    assert [item.temperature_K for item in al_delta_fh] == list(expected_grid)

    product = next(
        observation.identity.species
        for observation in source_observations
        if (
            observation.locator is not None
            and observation.locator.record == "Al-004"
            and observation.identity.quantity.value is Quantity.DELTA_FH
            and observation.identity.species is not None
            and observation.identity.species.phase.is_value
            and observation.identity.species.phase.value is Phase.L
        )
    )
    al_bases = [
        _formation_basis_at_temperature(str(record["formula"]), product, temperature)
        for temperature in expected_grid
    ]
    assert al_bases[0].reaction != al_bases[-1].reaction

    for item in formation_comparisons:
        basis = _formation_basis_at_temperature(
            str(item.record["formula"]),
            item.reference.identity.species,
            item.temperature_K,
        )
        assert item.reference.identity.reaction == basis.reaction
        assert item.reference.identity.formation_elements == basis.formation_elements
        assert item.reference.observation_id.rsplit("#", 1)[0] == (
            f"nasa9-fit::{item.record['record_id']}::{item.quantity.value}"
        )
        assert item.reference.locator is not None
        assert basis.locator_note in item.reference.locator.note
        lineage_id = lineage_by_reference[item.reference.observation_id]
        lineage_source = source_by_id[lineage_id]
        assert lineage_source.identity.reaction == basis.reaction
        assert lineage_source.identity.formation_elements == basis.formation_elements
        assert lineage_source.locator is not None
        assert basis.locator_note in lineage_source.locator.note
    assert lineage_by_reference[al_delta_fh[0].reference.observation_id] != (
        lineage_by_reference[al_delta_fh[-1].reference.observation_id]
    )


def test_nasa9_fit_channel_uses_accepted_cells_and_shared_residuals(
    tmp_path, monkeypatch
) -> None:
    import simulator.battery.compilation_tier as compilation_tier
    import simulator.battery.generators.compilation_thermo_fits as fit_generator
    import simulator.battery.score as score
    from simulator.battery.compilation_tier import (
        ThermoAttempt,
        _nasa9_fit_comparisons,
        _nasa9_fit_temperature_grid,
        iter_compilation_comparisons_jsonl,
        write_compilation_comparisons_jsonl,
    )
    from simulator.battery.enums import QUANTITY_UNITS
    from simulator.battery.generators.compilation_thermo_fits import (
        sidecar_element_reference_curves,
    )

    record, context, printed_cell = _nasa9_fit_test_case()
    temperature = printed_cell.identity.temperature_K.value
    fit_value, reason = fit_generator.evaluate_sidecar_fit(
        record,
        Quantity.CP,
        float(temperature),
        reference_curves=sidecar_element_reference_curves([record]),
    )
    assert reason is None and fit_value is not None
    gate_tolerance = record["residual_summary"][Quantity.CP.value]["gate_tolerance"]
    assert abs(fit_value - float(printed_cell.value.point)) <= gate_tolerance

    def echo_fit(engine, observation, **_kwargs):
        return ThermoAttempt(
            value=observation.value.point,
            unit=QUANTITY_UNITS[Quantity.CP],
            authority=Authority.BRIDGE,
            notices=(),
            refusal_reason=None,
            refusal_detail={},
            call_evidence="pinned-fit-test",
            coefficient_sources=(),
        )

    monkeypatch.setattr(compilation_tier, "predict_thermo_attempt", echo_fit)
    comparisons = _nasa9_fit_comparisons(
        context,
        engines=(Engine.THERMOENGINE,),
        invoke_pure_phase=False,
        fit_records=(record,),
    )
    cp_comparisons = [
        item for item in comparisons if item.quantity is Quantity.CP
    ]
    expected_grid = _nasa9_fit_temperature_grid(
        Decimal(str(record["validity"]["T_min_K"])),
        Decimal(str(record["validity"]["T_max_K"])),
    )
    assert [item.temperature_K for item in cp_comparisons] == list(expected_grid)
    assert all(
        item.reference.observation_id.rsplit("#", 1)[0]
        == f"nasa9-fit::{record['record_id']}::{Quantity.CP.value}"
        for item in cp_comparisons
    )
    scored = cp_comparisons[0]
    assert scored.residual.numeric is not None
    assert scored.residual.numeric.value == 0
    fit_notices = [
        next(
            notice
            for notice in item.residual.notices
            if notice.kind is NoticeKind.EVALUATED_FROM_FIT_ON_DECLARED_GRID
        )
        for item in cp_comparisons
    ]
    assert all(record["record_id"] in notice.reason for notice in fit_notices)
    assert all("validity_range_K=" in notice.reason for notice in fit_notices)
    assert all("grid_rule=" in notice.reason for notice in fit_notices)
    assert all(
        record["validity"]["T_min_K"] <= float(item.temperature_K)
        <= record["validity"]["T_max_K"]
        for item in cp_comparisons
    )

    monkeypatch.setattr(fit_generator, "load_sidecar", lambda: [record])
    monkeypatch.setattr(score, "SCORE_ENGINE_SET", (Engine.THERMOENGINE,))
    original_iter_cells = compilation_tier._iter_compilation_series_cells
    expanded_observations = []

    def count_cell_expansions(observation, origin=None):
        expanded_observations.append(observation.observation_id)
        yield from original_iter_cells(observation, origin)

    monkeypatch.setattr(
        compilation_tier, "_iter_compilation_series_cells", count_cell_expansions
    )
    output_path = tmp_path / "compilation-comparisons.jsonl"
    assert write_compilation_comparisons_jsonl(context, output_path) == len(comparisons)
    import hashlib
    assert hashlib.sha256(output_path.read_bytes()).hexdigest() == (
        "7b06411df5c2b35d42ac076dfbcae47c79ffa2ea2ccb0d23a9b210921ea60a38"
    )
    source_observation_id = next(iter(context.observations))
    fit_series_id = (
        f"nasa9-fit::{record['record_id']}::{Quantity.CP.value}"
    )
    assert expanded_observations.count(source_observation_id) == 1
    assert expanded_observations.count(fit_series_id) == 1
    assert len(expanded_observations) == len(context.observations) + 1
    written = tuple(iter_compilation_comparisons_jsonl(output_path))
    fit_row = next(
        row
        for row in written
        if str(row["comparison_channel"]).startswith("nasa9_fit:")
    )
    assert fit_row["comparison_channel"] == (
        f"nasa9_fit:{Engine.THERMOENGINE.value}"
    )
    assert fit_row["reference_id"].startswith("nasa9-fit::")
    assert set(fit_row) == {
        "reference_id",
        "quantity",
        "comparison_channel",
        "comparison_key",
        "comparison_quantity",
        "status",
        "value",
        "band",
        "refusal_reason",
        "refusal_detail",
        "notices",
    }
    assert fit_row["refusal_reason"] is None
    assert fit_row["refusal_detail"] == {}
    assert any(
        notice["kind"] == NoticeKind.EVALUATED_FROM_FIT_ON_DECLARED_GRID.value
        for notice in fit_row["notices"]
    )


def test_nasa9_fit_duplicate_records_preserve_comparison_order(monkeypatch) -> None:
    import simulator.battery.compilation_tier as compilation_tier
    import simulator.battery.generators.compilation_thermo_fits as fit_generator
    from simulator.battery.compilation_tier import ThermoAttempt, _nasa9_fit_comparisons
    from simulator.battery.enums import QUANTITY_UNITS

    record, context, _printed_cell = _nasa9_fit_test_case()

    def echo_fit(engine, observation, **_kwargs):
        return ThermoAttempt(
            value=observation.value.point,
            unit=QUANTITY_UNITS[Quantity.CP],
            authority=Authority.BRIDGE,
            notices=(),
            refusal_reason=None,
            refusal_detail={},
            call_evidence="duplicate-fit-pin",
            coefficient_sources=(),
        )

    monkeypatch.setattr(compilation_tier, "predict_thermo_attempt", echo_fit)
    original_evaluate = fit_generator.evaluate_sidecar_fit
    evaluations = []

    def count_evaluation(*args, **kwargs):
        evaluations.append((args[1], args[2]))
        return original_evaluate(*args, **kwargs)

    monkeypatch.setattr(fit_generator, "evaluate_sidecar_fit", count_evaluation)
    single = _nasa9_fit_comparisons(
        context,
        engines=(Engine.THERMOENGINE,),
        invoke_pure_phase=False,
        fit_records=(record,),
    )
    single_evaluations = len(evaluations)
    evaluations.clear()
    repeated = _nasa9_fit_comparisons(
        context,
        engines=(Engine.THERMOENGINE,),
        invoke_pure_phase=False,
        fit_records=(record, record),
    )

    assert single
    assert repeated == [*single, *single]
    assert single_evaluations > 0
    assert len(evaluations) == single_evaluations


def test_nasa9_fit_does_not_reuse_values_for_a_different_coefficient_set(
    monkeypatch,
) -> None:
    from copy import deepcopy

    import simulator.battery.generators.compilation_thermo_fits as fit_generator
    from simulator.battery.compilation_tier import _nasa9_fit_comparisons

    record, context, _printed_cell = _nasa9_fit_test_case()
    changed_record = deepcopy(record)
    first_segment = changed_record["thermo_record"]["segments"][0]
    first_segment["a_coefficients"][0] = (
        float(first_segment["a_coefficients"][0]) + 1e-6
    )
    original_evaluate = fit_generator.evaluate_sidecar_fit
    coefficient_sets = []

    def record_coefficient_set(record_arg, *args, **kwargs):
        coefficient_sets.append(
            tuple(
                tuple(segment["a_coefficients"])
                for segment in record_arg["thermo_record"]["segments"]
            )
        )
        return original_evaluate(record_arg, *args, **kwargs)

    monkeypatch.setattr(
        fit_generator, "evaluate_sidecar_fit", record_coefficient_set
    )
    _nasa9_fit_comparisons(
        context,
        engines=(),
        invoke_pure_phase=False,
        fit_records=(record, changed_record),
    )

    assert coefficient_sets
    assert len(set(coefficient_sets)) == 2


def test_nasa9_fit_cache_validates_before_parsing_later_segment() -> None:
    from copy import deepcopy

    from simulator.battery.compilation_tier import _nasa9_fit_comparisons
    from simulator.vapour_rail.nasa_cea import NasaCeaSegmentError

    record, context, _printed_cell = _nasa9_fit_test_case()
    malformed = deepcopy(record)
    malformed["is_element_reference"] = False
    first_segment = deepcopy(malformed["thermo_record"]["segments"][0])
    second_segment = deepcopy(first_segment)
    first_segment["T_min_K"] = -1.0
    del second_segment["b2"]
    malformed["thermo_record"]["segments"] = [first_segment, second_segment]

    with pytest.raises(NasaCeaSegmentError) as exc_info:
        _nasa9_fit_comparisons(
            context,
            engines=(),
            invoke_pure_phase=False,
            fit_records=(malformed,),
        )

    assert str(exc_info.value) == (
        "NASA-9 segment requires T_min_K > 0 K; got -1.0"
    )


def test_compilation_thermo_routes_by_phase_and_engine_quantity_capability() -> None:
    from simulator.battery.compilation_tier import _compilation_engines_for_pair
    from simulator.battery.score import SCORE_ENGINE_SET

    gas_cp = _gas_thermo("H2O", Quantity.CP, Decimal("298.15"))
    liquid_cp = replace(gas_cp, species=Species("H2O", Phase.L))
    crystal_cp = _pure_phase_identity()
    liquid_delta_fg = _na2o_liquid()
    fusion = _fusion_identity(Quantity.ENTHALPY_OF_FUSION, Decimal("3000"))
    unknown_phase_cp = replace(
        gas_cp,
        species=Species("H2O", State.unknown("phase unresolved")),
    )
    unsupported_ellingham = replace(gas_cp, quantity=Quantity.DELTA_FG)

    assert _compilation_engines_for_pair(
        SCORE_ENGINE_SET,
        replace(gas_cp, quantity=Quantity.DELTA_FH),
    ) == (Engine.NASA_CEA_9,)
    assert _compilation_engines_for_pair(
        SCORE_ENGINE_SET, gas_cp
    ) == (Engine.VAPOROCK, Engine.NASA_CEA_9)
    assert _compilation_engines_for_pair(
        SCORE_ENGINE_SET, crystal_cp
    ) == (Engine.THERMOENGINE, Engine.MAGEMIN, Engine.NASA_CEA_9)
    assert _compilation_engines_for_pair(
        SCORE_ENGINE_SET, liquid_cp
    ) == (Engine.NASA_CEA_9,)
    assert Engine.INTERNAL_ANALYTICAL in _compilation_engines_for_pair(
        SCORE_ENGINE_SET, liquid_delta_fg
    )
    assert Engine.INTERNAL_ANALYTICAL not in _compilation_engines_for_pair(
        SCORE_ENGINE_SET, unsupported_ellingham
    )
    assert _compilation_engines_for_pair(
        SCORE_ENGINE_SET, fusion
    ) == (Engine.INTERNAL_ANALYTICAL,)
    assert Engine.NASA_CEA_9 in _compilation_engines_for_pair(
        SCORE_ENGINE_SET, unknown_phase_cp
    )
    assert _compilation_engines_for_pair(
        SCORE_ENGINE_SET,
        replace(liquid_cp, quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION),
    ) == tuple(SCORE_ENGINE_SET)
    assert _compilation_engines_for_pair(
        SCORE_ENGINE_SET,
        replace(gas_cp, quantity=Quantity.P_PARTIAL),
    ) == tuple(engine for engine in SCORE_ENGINE_SET if engine is not Engine.MAGEMIN)
    assert Engine.MAGEMIN not in _compilation_engines_for_pair(
        SCORE_ENGINE_SET, replace(liquid_delta_fg, quantity=Quantity.FE3_FE2_RATIO)
    )
    assert Engine.VAPOROCK not in _compilation_engines_for_pair(
        SCORE_ENGINE_SET, replace(gas_cp, quantity=Quantity.FE3_FE2_RATIO)
    )


def _assert_measured_phase_rows_refuse_non_assemblage_engines(
    quantity: Quantity,
) -> None:
    from simulator.battery.score import score_store

    observation = F.observation(
        f"measured-phase-routing-{quantity.value}",
        "exp-1",
        replace(_na2o_liquid(quantity), subtype=State.of("wt_percent")),
        Decimal("50"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=f"measured-phase-routing-{quantity.value}",
    )
    residuals, _candidates = score_store(
        _context(observation),
        engines=(Engine.VAPOROCK, Engine.INTERNAL_ANALYTICAL),
    )
    matched = [
        row for row in residuals if row.reference == observation.observation_id
    ]
    assert matched, "production scoring dropped non-assemblage phase engines"
    assert {
        (row.candidate_request.engine, row.refusal.reason) for row in matched
    } == {
        (Engine.VAPOROCK, RefusalReason.ENGINE_DOES_NOT_REPORT_PHASE_COMPOSITION),
        (
            Engine.INTERNAL_ANALYTICAL,
            RefusalReason.ENGINE_DOES_NOT_REPORT_PHASE_COMPOSITION,
        ),
    }


def _assert_phase_routes_share_the_owner(quantity: Quantity) -> None:
    from simulator.battery.compilation_tier import (
        _compilation_engines_for_pair,
        _compilation_engines_for_scoring,
    )
    from simulator.battery.score import SCORE_ENGINE_SET

    observation = F.observation(
        f"measured-phase-routing-candidate-{quantity.value}",
        "exp-1",
        replace(_na2o_liquid(quantity), subtype=State.of("wt_percent")),
        Decimal("50"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=f"measured-phase-routing-candidate-{quantity.value}",
    )
    scoring = _compilation_engines_for_scoring(
        SCORE_ENGINE_SET,
        observation,
        None,
        production_scoring=True,
    )
    paired = _compilation_engines_for_pair(SCORE_ENGINE_SET, observation.identity)
    assert scoring == tuple(SCORE_ENGINE_SET), (
        "phase route owner dropped non-assemblage engines"
    )
    assert paired == scoring, "phase route callers disagree"


@pytest.mark.parametrize(
    "quantity",
    (Quantity.EQUILIBRIUM_PHASE_COMPOSITION, Quantity.DISTRIBUTION_RATIO),
    ids=("phase-composition", "distribution-ratio"),
)
def test_measured_phase_rows_attempt_every_requested_engine(
    quantity: Quantity,
) -> None:
    _assert_phase_routes_share_the_owner(quantity)


@pytest.mark.parametrize(
    "quantity",
    (Quantity.EQUILIBRIUM_PHASE_COMPOSITION, Quantity.DISTRIBUTION_RATIO),
    ids=("phase-composition", "distribution-ratio"),
)
def test_measured_phase_routing_mutation_reaches_production_consumer(
    quantity: Quantity, monkeypatch
) -> None:
    import simulator.battery.compilation_tier as compilation_tier
    from simulator.battery.score import MELTS_ENGINES

    _assert_measured_phase_rows_refuse_non_assemblage_engines(quantity)

    def melts_only(engines, _observation, _origin, *, production_scoring):
        if not production_scoring:
            return tuple(engines)
        return tuple(engine for engine in engines if engine in MELTS_ENGINES)

    with monkeypatch.context() as mutation:
        mutation.setattr(
            compilation_tier,
            "_compilation_engines_for_scoring",
            melts_only,
        )
        with pytest.raises(
            AssertionError,
            match="production scoring dropped non-assemblage phase engines",
        ):
            _assert_measured_phase_rows_refuse_non_assemblage_engines(quantity)


def test_phase_assemblage_owner_mutation_restores_the_melts_filter(
    monkeypatch,
) -> None:
    """The MELTS filter on the shared owner hides non-assemblage engines."""

    import simulator.battery.compilation_tier as compilation_tier
    from simulator.battery.score import MELTS_ENGINES

    for quantity in (
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        Quantity.DISTRIBUTION_RATIO,
    ):
        _assert_phase_routes_share_the_owner(quantity)
    original = compilation_tier._compilation_engines_for_pair

    def melts_only(engines, identity, *args, **kwargs):
        if quantity_token(identity) in compilation_tier._PHASE_ASSEMBLAGE_QUANTITIES:
            return tuple(engine for engine in engines if engine in MELTS_ENGINES)
        return original(engines, identity, *args, **kwargs)

    monkeypatch.setattr(
        compilation_tier, "_compilation_engines_for_pair", melts_only
    )
    with pytest.raises(
        AssertionError, match="phase route owner dropped non-assemblage engines"
    ):
        _assert_phase_routes_share_the_owner(Quantity.EQUILIBRIUM_PHASE_COMPOSITION)


@pytest.mark.parametrize(
    ("formula", "cea_formula", "cea_name"),
    (
        ("BClF2", "BF2Cl", "BF2CL"),
        ("HS", "SH", "SH"),
        ("AlF4−", "AlF4E", "ALF4-"),
        ("(AlCl3)2", "Al2Cl6", "AL2CL6"),
    ),
    ids=("BClF2", "HS", "AlF4-anion", "AlCl3-dimer"),
)
def test_nasa9_composition_match_routes_and_survives_in_residual(
    formula: str, cea_formula: str, cea_name: str
) -> None:
    from simulator.battery.compilation_tier import _compilation_engines_for_pair

    experiment = F.tabulation_experiment()
    identity = _gas_thermo(formula, Quantity.CP, Decimal("298.15"))
    observation = F.observation(
        f"nasa9-composition-{formula}",
        experiment.experiment_id,
        identity,
        Decimal("1"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )

    assert Engine.NASA_CEA_9 in _compilation_engines_for_pair(
        (Engine.NASA_CEA_9,), identity
    )
    attempt = predict_thermo_attempt(Engine.NASA_CEA_9, observation)
    assert attempt.value is not None, attempt.refusal_detail
    composition_notice = next(
        notice
        for notice in attempt.notices
        if notice.kind is NoticeKind.SPECIES_IDENTIFIED_BY_COMPOSITION
    )
    assert formula in composition_notice.reason
    assert f"CEA record='{cea_name}' ({cea_formula};" in composition_notice.reason
    assert "candidates=[" in composition_notice.reason
    assert "size=" in composition_notice.reason
    if formula == "AlF4−":
        assert "printed_string='AlF4−'" in composition_notice.reason

    context = _context(
        observation,
        experiments={experiment.experiment_id: experiment},
    )
    from simulator.battery.score import score_store

    residuals, _ = score_store(context, engines=(Engine.NASA_CEA_9,))
    residual = next(
        row for row in residuals if row.reference == observation.observation_id
    )
    assert residual.numeric is not None
    assert any(
        notice.kind is NoticeKind.SPECIES_IDENTIFIED_BY_COMPOSITION
        for notice in residual.notices
    )
    assert "nasa-cea-species-identity-inferred" in flagged_strata(
        residual.notices
    )
    import simulator.battery.score as score_module

    assert score_module._compilation_residuals(residuals, context) == []


@pytest.mark.parametrize(
    ("formula", "table_id", "notice_kind", "record_id"),
    (
        ("AlOH", None, NoticeKind.ISOMER_SELECTED_BY_FORMULA_ORDER, "NG-0048"),
        ("FSSF", None, NoticeKind.ISOMER_SELECTED_BY_FORMULA_ORDER, "NG-0570"),
        ("FNNF", None, NoticeKind.ISOMER_DEFAULT_GROUND_STATE, "NG-0871"),
        ("FNNF", "F-079", NoticeKind.SPECIES_IDENTIFIED_BY_COMPOSITION, "NG-0871"),
        ("FNNF", "F-080", NoticeKind.ISOMER_MISMATCH, "NG-0871"),
        ("HONO", "H-028", NoticeKind.ISOMER_MISMATCH, "NG-0661"),
        ("HONO", "H-029", NoticeKind.SPECIES_IDENTIFIED_BY_COMPOSITION, "NG-0661"),
    ),
    ids=(
        "AlOH-formula-order",
        "FSSF-formula-order",
        "FNNF-ground-state",
        "FNNF-cis",
        "FNNF-trans",
        "cis-HONO",
        "trans-HONO",
    ),
)
def test_nasa9_isomer_resolution_is_flagged_and_excluded_from_clean_compilation(
    formula: str,
    table_id: str | None,
    notice_kind: NoticeKind,
    record_id: str | None,
) -> None:
    from simulator.battery.compilation_tier import _compilation_engines_for_pair
    from simulator.battery.records import Locator

    experiment = F.tabulation_experiment()
    identity = _gas_thermo(formula, Quantity.CP, Decimal("298.15"))
    observation = F.observation(
        f"nasa9-isomer-resolution-{formula}-{table_id or 'unlocated'}",
        experiment.experiment_id,
        identity,
        Decimal("1"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    if table_id is not None:
        observation = replace(
            observation,
            locator=Locator(table=table_id, record=table_id),
        )
    assert Engine.NASA_CEA_9 in _compilation_engines_for_pair(
        (Engine.NASA_CEA_9,), identity
    )
    context = _context(
        observation,
        experiments={experiment.experiment_id: experiment},
    )
    from simulator.battery.score import score_store

    residuals, _ = score_store(context, engines=(Engine.NASA_CEA_9,))
    residual = next(
        row for row in residuals if row.reference == observation.observation_id
    )
    assert residual.numeric is not None
    notice = next(
        notice for notice in residual.notices if notice.kind is notice_kind
    )
    assert "printed_string=" in notice.reason
    assert "CEA record=" in notice.reason
    assert "candidates=[" in notice.reason
    assert "size=" in notice.reason
    if record_id is not None:
        assert record_id in notice.reason
    if notice_kind is NoticeKind.ISOMER_MISMATCH:
        assert "size=unsized" in notice.reason
        assert "JANAF-printed ΔfH298 gap=" in notice.reason
    assert "nasa-cea-species-identity-inferred" in flagged_strata(
        residual.notices
    )
    import simulator.battery.score as score_module

    assert score_module._compilation_residuals(residuals, context) == []


@pytest.mark.parametrize(
    ("formula", "known_charge", "record_id", "expected_size"),
    (
        ("HOOH", None, "NG-0679", None),
        ("ClSSCl", None, "NG-1078", None),
        ("HNNH", None, "NG-0873", None),
        ("C2H2", 0, "NG-0347", "186588.368 J/mol"),
        ("C2H4O", 0, "NG-0365", "113555.28 J/mol"),
        ("C2N", 0, "NG-0376", "119681.913 J/mol"),
        ("FO2", 0, "NG-0565", "353200.0 J/mol"),
    ),
    ids=(
        "HOOH",
        "ClSSCl",
        "HNNH",
        "C2H2-Hill",
        "C2H4O-Hill",
        "C2N-Hill",
        "FO2-Hill",
    ),
)
def test_nasa9_ground_state_default_is_flagged(
    formula: str,
    known_charge: int | None,
    record_id: str,
    expected_size: str | None,
) -> None:
    from simulator.battery.score import score_store

    experiment = F.tabulation_experiment()
    identity = _gas_thermo(formula, Quantity.CP, Decimal("298.15"))
    if known_charge is not None:
        identity = replace(
            identity,
            species=Species(
                formula,
                Phase.G,
                charge=State.of(known_charge),
            ),
        )
    observation = F.observation(
        f"nasa9-ground-state-default-{formula}",
        experiment.experiment_id,
        identity,
        Decimal("1"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    context = _context(
        observation,
        experiments={experiment.experiment_id: experiment},
    )
    residuals, _ = score_store(context, engines=(Engine.NASA_CEA_9,))
    residual = next(
        row for row in residuals if row.reference == observation.observation_id
    )
    assert residual.numeric is not None
    notice = next(
        notice
        for notice in residual.notices
        if notice.kind is NoticeKind.ISOMER_DEFAULT_GROUND_STATE
    )
    if expected_size is None:
        assert "size=unsized" in notice.reason
    else:
        assert f"size={expected_size}" in notice.reason
    assert "CEA record=" in notice.reason
    assert "candidates=[" in notice.reason
    assert record_id in notice.reason
    import simulator.battery.score as score_module

    assert score_module._compilation_residuals(residuals, context) == []


def test_unrouted_summary_resolves_each_selected_cell_once(monkeypatch) -> None:
    import simulator.battery.compilation_tier as compilation_tier
    from simulator.battery.score import SCORE_ENGINE_SET

    experiment = F.tabulation_experiment()
    observation = F.observation(
        "selected-na2o-dfg",
        experiment.experiment_id,
        _na2o_liquid(),
        Decimal("-3.886"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    real_attempt = compilation_tier._ellingham_attempt
    calls = []

    def count_attempt(*args, **kwargs):
        calls.append(args[0])
        return real_attempt(*args, **kwargs)

    monkeypatch.setattr(compilation_tier, "_ellingham_attempt", count_attempt)
    lines = compilation_tier.unrouted_compilation_summary_lines(
        {observation.observation_id: observation},
        {},
        SCORE_ENGINE_SET,
        {observation.observation_id},
    )

    assert lines
    assert len(calls) == 1


def test_unrouted_summary_uses_filtered_population_for_all_report_paths(
    tmp_path: Path,
) -> None:
    import simulator.battery.score as score_module
    from simulator.battery.score import SCORE_ENGINE_SET

    experiment = F.tabulation_experiment()
    water = F.observation(
        "a-water-liquid-cp",
        experiment.experiment_id,
        replace(
            _gas_thermo("H2O", Quantity.CP, Decimal("298.15")),
            species=Species("H2O", Phase.L),
        ),
        Decimal("75"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    crystal = F.observation(
        "z-unselected-crystal-cp",
        experiment.experiment_id,
        _pure_phase_identity(),
        Decimal("55"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    context = _context(water, crystal)
    engines = SCORE_ENGINE_SET
    selection = {
        "engines": engines,
        "species_formulas": ("H2O",),
        "limit": 1,
        "include_diagnostics": True,
    }

    residuals, _candidates, _strata = score_module._score_store_with_decisions(
        context, **selection
    )
    assert {row.reference for row in residuals} == {water.observation_id}
    direct_report = score_module.render_score_report(
        residuals, context=context, engines=engines
    )

    residuals_path = tmp_path / "residuals.jsonl"
    _count, metadata = score_module._score_store_to_jsonl(
        context, residuals_path, **selection
    )
    partial_path = residuals_path.with_name(residuals_path.name + ".partial")
    streamed_rows = score_module._ResidualJsonlRows(
        partial_path, metadata=metadata
    )
    assert {
        row["reference"] for row in score_module.load_residuals_jsonl(partial_path)
    } == {water.observation_id}
    streamed_report = score_module._render_score_report_from_payloads_legacy(
        streamed_rows,
        context=context,
        engines=engines,
        _aggregate=metadata.aggregate,
    )
    payload_report = score_module.render_score_report_from_payloads(
        score_module._ResidualJsonlRows(partial_path, metadata=metadata),
        engines=engines,
        hostname=context.hostname,
        observations=context.observations,
        origins=context.origins,
    )

    for report in (direct_report, streamed_report, payload_report):
        assert "| internal-analytical | cp | l | 1 |" in report
        assert "| internal-analytical | cp | cr |" not in report
        assert "| nasa_cea_9 | cp | cr |" not in report


def test_unrouted_thermochemistry_refusal_stays_in_the_census(
    tmp_path: Path,
) -> None:
    """A selected thermo cell with no callable engine is a typed refusal.

    The unrouted-pair census still lists the skipped engine. The cell is
    not absent from both the numeric and refusal outputs.
    """

    import simulator.battery.score as score_module

    experiment = F.tabulation_experiment()
    observation = F.observation(
        "selected-mgo-cr-cp-no-residual",
        experiment.experiment_id,
        _pure_phase_identity(),
        Decimal("55"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    context = _context(observation)
    engines = (Engine.INTERNAL_ANALYTICAL,)

    residuals, _candidates, _strata = score_module._score_store_with_decisions(
        context, engines=engines
    )
    assert len(residuals) == 1
    assert residuals[0].reference == observation.observation_id
    assert residuals[0].numeric is None
    assert residuals[0].refusal is not None
    assert (
        residuals[0].refusal.detail.get("reason")
        == "compilation-thermo-unrouted"
    )
    assert residuals.selected == {observation.observation_id}
    direct_report = score_module.render_score_report(
        residuals, context=context, engines=engines
    )

    residuals_path = tmp_path / "residuals.jsonl"
    residual_count, metadata = score_module._score_store_to_jsonl(
        context, residuals_path, engines=engines
    )
    partial_path = residuals_path.with_name(residuals_path.name + ".partial")
    assert residual_count == 1
    assert metadata.selected_reference_ids == {observation.observation_id}
    streamed_report = score_module._render_score_report_from_payloads_legacy(
        score_module._ResidualJsonlRows(partial_path, metadata=metadata),
        context=context,
        engines=engines,
        _aggregate=metadata.aggregate,
    )
    payload_rows = score_module._ResidualJsonlRows(partial_path, metadata=metadata)
    payload_report = score_module.render_score_report_from_payloads(
        payload_rows,
        engines=engines,
        hostname=context.hostname,
        observations=context.observations,
        origins=context.origins,
    )

    census_row = "| internal-analytical | cp | cr | 1 |"
    for report in (direct_report, streamed_report, payload_report):
        assert census_row in report


def _assert_compilation_routing_retains_numeric_residuals() -> None:
    from simulator.battery.score import flagged_strata, score_store

    experiment = F.tabulation_experiment()
    na2o = F.observation(
        "route-na2o-liquid-delta-fg",
        experiment.experiment_id,
        _na2o_liquid(),
        Decimal("-3.886"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    fusion = F.observation(
        "route-mgo-fusion-3000",
        experiment.experiment_id,
        _fusion_identity(Quantity.ENTHALPY_OF_FUSION, Decimal("3000")),
        Decimal("77.028"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    water_liquid_identity = replace(
        _gas_thermo("H2O", Quantity.CP, Decimal("298.15")),
        species=Species("H2O", Phase.L),
    )
    water_liquid = F.observation(
        "route-h2o-liquid-cp-298",
        experiment.experiment_id,
        water_liquid_identity,
        Decimal("75"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    cases = (
        (
            na2o,
            Engine.INTERNAL_ANALYTICAL,
            # b-959: the analytical Na2O(l) path interpolates the printed JANAF
            # liquid rows, so the 2200 K residual is float noise (was +0.1832
            # kJ/mol under the old unconstrained fit). The pin still proves the
            # routed residual equals the direct one; the near-zero value is not
            # independent evidence (scoring an engine against the table it
            # interpolates; see the scoring-independence ticket).
            Decimal("-2.4E-14"),
            "kJ_per_declared_mol_basis",
        ),
        (
            fusion,
            Engine.INTERNAL_ANALYTICAL,
            Decimal("0.000"),
            "kJ_per_declared_mol_basis",
        ),
        (
            water_liquid,
            Engine.NASA_CEA_9,
            Decimal("0.35055745293062"),
            "J_per_declared_mol_basis_per_K",
        ),
    )
    expected_pairs = frozenset(
        (observation.observation_id, engine) for observation, engine, *_ in cases
    )
    assert expected_pairs
    numeric_pairs = set()
    for observation, engine, value, unit in cases:
        context = _context(
            observation,
            experiments={experiment.experiment_id: experiment},
        )
        direct, _ = compile_residual(
            observation,
            engine,
            context=context,
            comparison_ids={observation.observation_id},
        )
        assert direct.numeric is not None, direct.refusal
        assert direct.numeric.value == value
        assert direct.numeric.unit == unit

        routed_residuals, _ = score_store(context, engines=(engine,))
        routed = next(
            (
                row
                for row in routed_residuals
                if row.reference == observation.observation_id
            ),
            None,
        )
        assert routed is not None, observation.observation_id
        assert routed.numeric is not None, routed.refusal
        assert routed.numeric.value == value
        assert routed.numeric.unit == unit
        assert routed.status is ResidualStatus.NO_BAND
        assert flagged_strata(routed.notices) == ()
        numeric_pairs.add((routed.reference, engine))
    assert numeric_pairs == expected_pairs


def test_compilation_routing_reduces_refusals_without_changing_routed_residuals() -> None:
    _assert_compilation_routing_retains_numeric_residuals()


def test_compilation_routing_numeric_pin_detects_suppression_mutation(monkeypatch) -> None:
    import simulator.battery.compilation_tier as compilation_tier

    monkeypatch.setattr(
        compilation_tier,
        "_compilation_engines_for_pair",
        lambda _engines, _identity, **_kwargs: (),
    )
    with pytest.raises(AssertionError, match="route-na2o-liquid-delta-fg"):
        _assert_compilation_routing_retains_numeric_residuals()


def test_compilation_scoring_defaults_unresolved_nasa_phase_with_typed_flag() -> None:
    from simulator.battery.compilation_tier import (
        _nasa_cea_phase_alternatives,
        _resolve_symbol,
    )
    from simulator.battery.score import score_store

    experiment = F.tabulation_experiment()
    unknown_phase_identity = replace(
        _gas_thermo("H2O", Quantity.CP, Decimal("298.15")),
        species=Species("H2O", State.unknown("source phase unresolved")),
    )
    observation = F.observation(
        "route-h2o-unresolved-phase-cp-298",
        experiment.experiment_id,
        unknown_phase_identity,
        Decimal("75"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    context = _context(
        observation,
        experiments={experiment.experiment_id: experiment},
    )

    residuals, _ = score_store(context, engines=(Engine.NASA_CEA_9,))
    residual = next(
        row for row in residuals if row.reference == observation.observation_id
    )
    assert residual.numeric is not None
    phase_notice = next(
        notice
        for notice in residual.notices
        if notice.kind is NoticeKind.STATED_DEFAULT
    )
    assert phase_notice.stated_default is not None
    assert phase_notice.stated_default.axis == "phase"
    assert phase_notice.stated_default.assumed_value == Phase.L.value
    phase_resolution = _resolve_symbol(
        Engine.NASA_CEA_9,
        unknown_phase_identity,
        origin=observation.observation_id,
        temperature_K=Decimal("298.15"),
        alternatives=_nasa_cea_phase_alternatives(
            unknown_phase_identity.species, Decimal("298.15")
        ),
    )
    attempt = predict_thermo_attempt(Engine.NASA_CEA_9, observation)
    assert phase_resolution.phase is Phase.L
    assert phase_resolution.symbol == "NG-1523"
    assert phase_notice.stated_default.basis == phase_resolution.basis
    assert "NG-1523" in attempt.call_evidence
    from simulator.battery.score import FLAGGED_STRATUM_STATED_DEFAULT

    assert FLAGGED_STRATUM_STATED_DEFAULT in flagged_strata(residual.notices)


def test_nasa9_delta_fh_residual_uses_glenn_fit_and_janaf_cell() -> None:
    from simulator.battery.identity import Reaction, ReactionTerm
    from simulator.battery.compilation_tier import (
        _iter_compilation_series_cells,
        predict_thermo_attempt,
    )
    from simulator.battery.generators.janaf import generate_table
    from simulator.reference_data.janaf import TABLES_DIR, load_table_document
    from simulator.battery.score import compile_residual, score_store

    table_path = TABLES_DIR / "H-064.yaml"
    source = generate_table(
        load_table_document(table_path), source_path=str(table_path)
    )
    cell = next(
        point
        for item in source.observations
        for point in _iter_compilation_series_cells(item)
        if point.identity.quantity.is_value
        and point.identity.quantity.value is Quantity.DELTA_FH
        and point.identity.species is not None
        and point.identity.species.phase.is_value
        and point.identity.species.phase.value is Phase.G
        and point.identity.temperature_K.is_value
        and point.identity.temperature_K.value == Decimal("298.15")
    )
    water_g = cell.identity.species
    hydrogen_g = Species("H2", Phase.G)
    oxygen_g = Species("O2", Phase.G)
    formation_identity = replace(
        cell.identity,
        reaction=State.of(
            Reaction(
                (
                    ReactionTerm(water_g, Fraction(1)),
                    ReactionTerm(hydrogen_g, Fraction(-1)),
                    ReactionTerm(oxygen_g, Fraction(-1, 2)),
                )
            )
        ),
        formation_elements=State.of((('H', hydrogen_g), ('O', oxygen_g))),
    )
    observation = replace(
        cell.parent,
        observation_id=cell.observation_id,
        identity=formation_identity,
        value=Value.point_of(cell.value.point),
    )
    experiment = replace(
        F.tabulation_experiment(), experiment_id=observation.experiment_id
    )
    context = _context(
        observation,
        experiments={experiment.experiment_id: experiment},
    )
    prediction = predict_thermo_attempt(Engine.NASA_CEA_9, observation)
    assert prediction.value == Decimal("-241.82462223370027")
    residual, _candidate = compile_residual(
        observation,
        Engine.NASA_CEA_9,
        context=context,
        comparison_ids=set(),
    )
    assert residual.numeric is not None, residual.refusal
    # NASA-9 evaluates NG-0677 at 298.15 K to -241.82462223370027 kJ/mol;
    # JANAF H-064 prints -241.826 kJ/mol. Thus the signed energy residual is
    # -241.82462223370027 - (-241.826) = 0.00137776629973 kJ/mol.
    assert residual.numeric.operation is MetricOperation.ABSOLUTE
    assert residual.numeric.value == Decimal("0.00137776629973")
    assert residual.numeric.unit == QUANTITY_UNITS[Quantity.DELTA_FH]

    routed_residuals, _ = score_store(context, engines=(Engine.NASA_CEA_9,))
    routed = next(
        row for row in routed_residuals if row.reference == observation.observation_id
    )
    assert routed.numeric is not None, routed.refusal
    assert routed.numeric.value == residual.numeric.value
    assert routed.numeric.unit == residual.numeric.unit


@pytest.mark.parametrize(
    ("phase", "temperature"),
    (
        (Phase.G, Decimal("298.15")),
        (Phase.L, Decimal("298.15")),
        (Phase.CR, Decimal("250")),
    ),
)
def test_nasa9_cp_evaluator_and_router_follow_gas_liquid_crystal_records(
    phase: Phase, temperature: Decimal
) -> None:
    from simulator.battery.compilation_tier import _compilation_engines_for_pair

    identity = replace(
        _gas_thermo("H2O", Quantity.CP, temperature),
        species=Species("H2O", phase),
    )
    observation = F.observation(
        f"nasa9-h2o-{phase.value}-cp-{temperature}",
        "exp-1",
        identity,
        Decimal("0"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )

    attempt = predict_thermo_attempt(Engine.NASA_CEA_9, observation)
    assert attempt.value is not None, attempt.refusal_detail
    assert attempt.unit == QUANTITY_UNITS[Quantity.CP]
    assert Engine.NASA_CEA_9 in _compilation_engines_for_pair(
        (Engine.NASA_CEA_9,), identity
    )


def test_nasa9_fit_writer_serializes_typed_refusal_fields(tmp_path, monkeypatch) -> None:
    import simulator.battery.compilation_tier as compilation_tier
    import simulator.battery.generators.compilation_thermo_fits as fit_generator
    from simulator.battery.compilation_tier import (
        ThermoAttempt,
        _write_compilation_comparisons_jsonl,
        iter_compilation_comparisons_jsonl,
    )

    record, context, _printed_cell = _nasa9_fit_test_case()
    detail = {"reason": "fit-test-refusal", "engine": Engine.THERMOENGINE.value}

    def refuse_fit(_engine, _observation, **_kwargs):
        return ThermoAttempt(
            value=None,
            unit=None,
            authority=Authority.REFUSED,
            notices=(),
            refusal_reason=RefusalReason.UNSUPPORTED,
            refusal_detail=detail,
            call_evidence="fit-refusal-test",
            coefficient_sources=(),
        )

    monkeypatch.setattr(compilation_tier, "predict_thermo_attempt", refuse_fit)
    monkeypatch.setattr(fit_generator, "load_sidecar", lambda: [record])
    path = tmp_path / "refused-compilation-comparisons.jsonl"
    assert _write_compilation_comparisons_jsonl(
        context,
        path,
        engines=(Engine.THERMOENGINE,),
        invoke_pure_phase=False,
    ) > 0
    fit_row = next(
        row
        for row in iter_compilation_comparisons_jsonl(path)
        if str(row["comparison_channel"]).startswith("nasa9_fit:")
    )
    assert fit_row["status"] == ResidualStatus.REFUSED.value
    assert fit_row["refusal_reason"] == RefusalReason.UNSUPPORTED.value
    assert fit_row["refusal_detail"] == detail


def test_nasa9_fit_writer_respects_selected_engines_and_policy(tmp_path, monkeypatch) -> None:
    import simulator.battery.compilation_tier as compilation_tier
    import simulator.battery.generators.compilation_thermo_fits as fit_generator
    from simulator.battery.compilation_tier import (
        ThermoAttempt,
        _write_compilation_comparisons_jsonl,
        iter_compilation_comparisons_jsonl,
    )
    from simulator.battery.enums import QUANTITY_UNITS

    record, context, _printed_cell = _nasa9_fit_test_case()
    calls = []

    def score_selected(engine, observation, **kwargs):
        calls.append((engine, kwargs["invoke_pure_phase"]))
        assert engine is Engine.THERMOENGINE
        assert kwargs["invoke_pure_phase"] is False
        return ThermoAttempt(
            value=observation.value.point,
            unit=QUANTITY_UNITS[Quantity.CP],
            authority=Authority.BRIDGE,
            notices=(),
            refusal_reason=None,
            refusal_detail={},
            call_evidence="selected-fit-test",
            coefficient_sources=(),
        )

    monkeypatch.setattr(compilation_tier, "predict_thermo_attempt", score_selected)
    monkeypatch.setattr(fit_generator, "load_sidecar", lambda: [record])
    path = tmp_path / "selected-compilation-comparisons.jsonl"

    assert _write_compilation_comparisons_jsonl(
        context,
        path,
        engines=(Engine.THERMOENGINE,),
        invoke_pure_phase=False,
    ) > 0

    fit_rows = tuple(
        row
        for row in iter_compilation_comparisons_jsonl(path)
        if str(row["comparison_channel"]).startswith("nasa9_fit:")
    )
    assert fit_rows
    assert {row["comparison_channel"] for row in fit_rows} == {
        f"nasa9_fit:{Engine.THERMOENGINE.value}"
    }
    assert calls and set(calls) == {(Engine.THERMOENGINE, False)}


@pytest.mark.parametrize("mutation", ("outside_validity", "rejected"))
def test_nasa9_fit_mutations_produce_no_comparison(mutation, monkeypatch) -> None:
    from copy import deepcopy

    import simulator.battery.compilation_tier as compilation_tier

    record, context, _printed_cell = _nasa9_fit_test_case()
    mutated = deepcopy(record)
    if mutation == "outside_validity":
        mutated["validity"] = {"T_min_K": 10000.0, "T_max_K": 11000.0}
    else:
        mutated["status"] = "rejected"

    def no_engine_call(*_args, **_kwargs):
        pytest.fail("a fit mutation outside the accepted domain reached scoring")

    monkeypatch.setattr(compilation_tier, "predict_thermo_attempt", no_engine_call)
    assert (
        compilation_tier._nasa9_fit_comparisons(
            context,
            engines=(Engine.THERMOENGINE,),
            invoke_pure_phase=False,
            fit_records=(mutated,),
        )
        == []
    )


def test_al091_h_minus_h298_fit_restores_all_qualified_comparisons() -> None:
    from simulator.battery.compilation_tier import (
        _nasa9_fit_comparisons,
        _nasa9_fit_temperature_grid,
    )
    from simulator.battery.generators.compilation_thermo_fits import load_sidecar
    from simulator.battery.generators.janaf import generate_table
    from simulator.reference_data.janaf import TABLES_DIR, load_table_document

    record = next(
        item
        for item in load_sidecar()
        if item["record_id"] == "nist-janaf-4th:Al-091:l:2500:4000"
    )
    table_path = TABLES_DIR / "Al-091.yaml"
    source = generate_table(
        load_table_document(table_path), source_path=str(table_path)
    )
    observations = tuple(
        observation
        for observation in source.observations
        if observation.locator is not None
        and observation.locator.record == "Al-091"
        and observation.identity.quantity.is_value
        and observation.identity.quantity.value
        in {Quantity.H_MINUS_H298, Quantity.DELTA_FH}
    )
    experiments = {
        observation.experiment_id: replace(
            F.tabulation_experiment(), experiment_id=observation.experiment_id
        )
        for observation in observations
    }
    context = _context(*observations, experiments=experiments)

    comparisons = _nasa9_fit_comparisons(
        context,
        engines=(Engine.NASA_CEA_9,),
        invoke_pure_phase=False,
        fit_records=(record,),
    )

    h_comparisons = [
        comparison
        for comparison in comparisons
        if comparison.quantity is Quantity.H_MINUS_H298
    ]
    # Preserve the merged capability routing: liquid H−H298 goes through
    # NASA-CEA-9, not the crystal-only JANAF evaluators.
    expected_grid = _nasa9_fit_temperature_grid(
        Decimal(str(record["validity"]["T_min_K"])),
        Decimal(str(record["validity"]["T_max_K"])),
    )
    assert len(h_comparisons) == len(expected_grid)
    assert [comparison.temperature_K for comparison in h_comparisons] == list(
        expected_grid
    )
    assert {comparison.engine for comparison in h_comparisons} == {
        Engine.NASA_CEA_9
    }

    internal_comparisons = _nasa9_fit_comparisons(
        context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        invoke_pure_phase=False,
        fit_records=(record,),
    )
    internal_h_comparisons = [
        comparison
        for comparison in internal_comparisons
        if comparison.quantity is Quantity.H_MINUS_H298
    ]
    # Liquid H−H298 is not routed to the crystal-only JANAF evaluators.
    assert internal_h_comparisons == []


def test_nasa9_fit_census_is_separate_and_lists_regolith_species() -> None:
    from simulator.battery.compilation_tier import compilation_tier_census

    record, context, _printed_cell = _nasa9_fit_test_case()
    census = compilation_tier_census(
        context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        invoke_pure_phase=False,
        audit_compile_residual=False,
    )
    # Crystal Cp is not an internal analytical comparison capability.
    assert not any(
        row["formula"] == record["formula"]
        and row["phase"] == record["phase"]
        and row["quantity"] == Quantity.CP.value
        and row["engine"] == Engine.INTERNAL_ANALYTICAL.value
        for row in census["fit_rows"]
    )


def test_compilation_comparison_sidecar_is_additive_and_streamed(tmp_path) -> None:
    import hashlib
    from pathlib import Path

    from simulator.battery.compilation_tier import (
        iter_compilation_comparisons_jsonl,
        write_compilation_comparisons_jsonl,
    )
    from simulator.battery.score import (
        render_score_report,
        score_store,
        write_headline_summary_json,
        write_residuals_jsonl,
    )
    from simulator.battery.pins import PinBandRecord, pin_failures
    from simulator.diagnostic_helpers.species_rail_differential import (
        KeyedTablePoint,
        PHASE_SOLID,
        score_cea_point,
        score_ellingham_point,
    )

    observation = _mgo_janaf_observation()
    context = _context(observation)
    engines = (Engine.INTERNAL_ANALYTICAL,)
    residuals, candidates = score_store(context, engines=engines)
    residuals_path = tmp_path / "residuals.jsonl"
    summary_path = tmp_path / "score-summary.json"
    report_path = tmp_path / "score-report.md"
    comparison_path = tmp_path / "compilation-comparisons.jsonl"
    root = Path(__file__).resolve().parents[2]
    write_residuals_jsonl(residuals, candidates, residuals_path, root=root)
    write_headline_summary_json(
        residuals,
        summary_path,
        context=context,
        engines=engines,
        root=root,
    )
    legacy_pin = PinBandRecord(
        key=(
            f"{observation.observation_id}::delta_fG::thermochemistry::"
            "nasa_cea_9"
        ),
        expected_outcome="match",
        evidence="fixture",
        centre=Decimal("-481.399"),
        pin_band_value=Decimal("0.05"),
    )
    legacy_pin_failures = pin_failures(
        residuals, (legacy_pin,), observations=context.observations
    )
    report_path.write_text(
        render_score_report(
            residuals,
            context=context,
            engines=engines,
            root=root,
            pin_failures=legacy_pin_failures,
        ),
        encoding="utf-8",
    )
    outputs = (residuals_path, summary_path, report_path)
    before = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in outputs
    }

    assert write_compilation_comparisons_jsonl(context, comparison_path) == 2

    rows = tuple(iter_compilation_comparisons_jsonl(comparison_path))
    point = KeyedTablePoint(
        compilation_id="janaf",
        record_id="Mg-008:T=1100",
        formula="MgO",
        phase="cr",
        phase_kind=PHASE_SOLID,
        T_K=1100.0,
        delta_fG_kJ_mol=-481.399,
        log10_Kf=None,
        log10_Kf_as_published=None,
        printed_page=None,
        note="JANAF compilation point",
    )
    expected_scores = (score_cea_point(point), score_ellingham_point(point))
    assert [
        (row["comparison_channel"], row["value"], row["status"], row["band"])
        for row in rows
    ] == [
        ("nasa_cea_9", "-0.5409627066909479", "match", "0.05"),
        ("ellingham", "0.0006669999999076026", "match", "0.05"),
    ]
    assert [row["reference_id"] for row in rows] == [observation.observation_id] * 2
    assert [row["comparison_channel"] for row in rows] == [
        score.engine_channel for score in expected_scores if score is not None
    ]
    assert [row["value"] for row in rows] == [
        str(score.residual_kJ_mol) for score in expected_scores if score is not None
    ]
    assert [row["status"] for row in rows] == [
        score.status for score in expected_scores if score is not None
    ]
    assert [row["band"] for row in rows] == [
        str(score.band_kJ_mol) for score in expected_scores if score is not None
    ]
    nasa, ellingham = rows
    pins = (
        PinBandRecord(
            key=(
                f"{observation.observation_id}::delta_fG::thermochemistry::"
                "nasa_cea_9"
            ),
            expected_outcome="match",
            evidence="fixture",
            centre=Decimal(str(nasa["value"])),
            pin_band_value=Decimal("0.05"),
        ),
        PinBandRecord(
            key=(
                f"{observation.observation_id}::delta_fG::thermochemistry::"
                "ellingham"
            ),
            expected_outcome="match",
            evidence="fixture",
            centre=Decimal(str(ellingham["value"])) + Decimal("1"),
            pin_band_value=Decimal("0.05"),
        ),
    )
    compared: list[dict[str, str]] = []
    failures = pin_failures(
        [],
        pins,
        compilation_comparisons=rows,
        observations=context.observations,
        comparisons=compared,
    )
    assert len(compared) == 2
    assert [row["within_pin_band"] for row in compared] == ["true", "false"]
    assert [failure["reason"] for failure in failures] == ["outside_pin_band"]
    assert failures[0]["source"] == "ellingham"
    after = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in outputs
    }
    assert after == before


def test_janaf_comparison_writer_streams_series_cell_references(tmp_path) -> None:
    from simulator.battery.compilation_tier import (
        iter_compilation_comparisons_jsonl,
        write_compilation_comparisons_jsonl,
    )

    parent = _mgo_janaf_observation()
    series = replace(
        parent,
        identity=replace(parent.identity, temperature_K=State.unknown("series")),
        value=Value(
            ValueKind.SERIES,
            series=((Decimal("1100"), Decimal("-481.399")),),
        ),
    )
    path = tmp_path / "series-comparisons.jsonl"

    assert write_compilation_comparisons_jsonl(_context(series), path) == 2
    rows = tuple(iter_compilation_comparisons_jsonl(path))
    assert [row["reference_id"] for row in rows] == [
        "janaf-4th::Mg-008:T=1100#t1100v-481.399"
    ] * 2


def test_real_janaf_rows_join_real_compilation_pins(tmp_path) -> None:
    from pathlib import Path

    from simulator.battery.compilation_tier import (
        iter_compilation_comparisons_jsonl,
        write_compilation_comparisons_jsonl,
    )
    from simulator.battery.migrate import load_yaml, observation_from_plain
    from simulator.battery.pins import load_pins, pin_failures

    root = Path(__file__).resolve().parents[2]
    requested = {"Mg-008": {"1100", "1200"}, "Al-096": {"1100", "1200"}}
    observations = []
    origins = {}
    for element, table in (("Mg", "Mg-008"), ("Al", "Al-096")):
        relative = f"compilations-janaf/janaf-{element}.yaml"
        document = load_yaml(root / "data" / "literature" / "observations-v2" / relative)
        raw = next(
            row
            for row in document["observations"]
            if row.get("locator", {}).get("record") == table
            and row.get("identity", {}).get("quantity", {}).get("value") == "delta_fG"
            and requested[table]
            <= {temperature for temperature, _ in row.get("value", {}).get("series", ())}
        )
        observation = observation_from_plain(raw)
        observations.append(observation)
        origins[observation.observation_id] = relative

    context = _context(*observations, origins=origins)
    loaded = load_pins(root / "data" / "battery" / "pins.yaml")
    aliases = (
        f"janaf::{table}:T={temperature}::{channel}::{quantity}"
        for table in requested
        for temperature in sorted(requested[table])
        for channel, quantity in (
            ("nasa_cea_9", "delta_fG_kJ_mol"),
            ("ellingham", "delta_fG_kJ_per_mol_O2"),
        )
    )
    pins = []
    for alias in aliases:
        pin = next(
            record
            for record in loaded["pin_band_records"]
            if alias in record.aliases or record.old_key == alias
        )
        assert pin.aliases == (alias,)
        assert pin.old_key == alias
        pins.append(pin)

    sidecar = tmp_path / "compilation-comparisons.jsonl"
    assert write_compilation_comparisons_jsonl(context, sidecar) > 0
    comparisons: list[dict[str, str]] = []
    failures = pin_failures(
        [],
        pins,
        compilation_comparisons=iter_compilation_comparisons_jsonl(sidecar),
        observations=context.observations,
        comparisons=comparisons,
    )

    assert {row["key"] for row in comparisons} == {pin.key for pin in pins}
    assert len(comparisons) == len(pins)
    assert not any(
        failure["reason"]
        in {
            "no_compilation_comparison_for_reference",
            "ambiguous_compilation_comparison",
        }
        for failure in failures
    )
    target_alias = "janaf::Al-096:T=1100::nasa_cea_9::delta_fG_kJ_mol"
    target_pin = next(pin for pin in pins if target_alias in pin.aliases)
    legacy_failure = pin_failures(
        [], (target_pin,), observations=context.observations
    )
    assert len(legacy_failure) == 1
    assert legacy_failure[0]["reason"] == "no_live_residual_for_reference"
    assert legacy_failure[0]["key"] == target_pin.key
    legacy_report = render_score_report(
        [],
        context=context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        pin_failures=legacy_failure,
        root=root,
    )
    assert f"| `{target_pin.key}` | no_live_residual_for_reference |" in legacy_report
    comparison_report = render_score_report(
        [],
        context=context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        pin_failures=failures,
        root=root,
    )
    assert not any(
        line.startswith(f"| `{target_pin.key}` |")
        for line in comparison_report.splitlines()
    )


def test_real_compilation_pin_score_report_reason_before_sidecar() -> None:
    from pathlib import Path

    from simulator.battery.migrate import load_yaml, observation_from_plain
    from simulator.battery.pins import load_pins, pin_failures

    root = Path(__file__).resolve().parents[2]
    document = load_yaml(
        root
        / "data"
        / "literature"
        / "observations-v2"
        / "compilations-janaf"
        / "janaf-Al.yaml"
    )
    raw_observation = next(
        row
        for row in document["observations"]
        if row.get("locator", {}).get("record") == "Al-096"
    )
    context = _context(observation_from_plain(raw_observation))
    target_alias = "janaf::Al-096:T=1100::nasa_cea_9::delta_fG_kJ_mol"
    pin = next(
        record
        for record in load_pins(root / "data" / "battery" / "pins.yaml")[
            "pin_band_records"
        ]
        if target_alias in record.aliases
    )
    failures = pin_failures([], (pin,), observations=context.observations)
    assert len(failures) == 1
    assert failures[0]["reason"] == "no_live_residual_for_reference"
    assert failures[0]["key"] == pin.key
    report = render_score_report(
        [],
        context=context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        pin_failures=failures,
        root=root,
    )

    assert f"| `{pin.key}` | no_live_residual_for_reference |" in report


def test_compilation_pin_checker_exit_and_counts(tmp_path, monkeypatch, capsys) -> None:
    import json

    from scripts import check_compilation_pin_sidecar as checker
    from simulator.battery.pins import PinBandRecord

    key = "janaf::Al-096:T=1100::nasa_cea_9::delta_fG_kJ_mol"
    pin = PinBandRecord(
        key=f"{key}::delta_fG::thermochemistry::nasa_cea_9",
        expected_outcome="match",
        evidence="fixture",
        aliases=(key,),
        centre=Decimal("1"),
        pin_band_value=Decimal("0.05"),
    )
    monkeypatch.setattr(
        checker,
        "load_pins",
        lambda _path: {"pin_band_records": (pin,)},
    )
    monkeypatch.setattr(
        checker,
        "_load_reality_panel_observation_index",
        lambda root, sources=None: (
            {key: {"observation_id": key, "source_id": "janaf"}},
            {key: ("janaf",)},
        ),
    )
    residuals = tmp_path / "residuals.jsonl"
    residuals.write_text('{"kind":"battery_store_stamp","residual_format":2}\n', encoding="utf-8")
    sidecar = tmp_path / "compilation-comparisons.jsonl"
    args = [
        "--residuals",
        str(residuals),
        "--sidecar",
        str(sidecar),
        "--pins",
        str(tmp_path / "pins.yaml"),
    ]

    def write_comparison(value: str) -> None:
        sidecar.write_text(
            json.dumps(
                {
                    "reference_id": "nist-janaf-4th:Al-096:delta_fG:T=1100",
                    "quantity": "delta_fG",
                    "comparison_channel": "nasa_cea_9",
                    "comparison_key": key,
                    "status": "match",
                    "value": value,
                    "band": "0.05",
                }
            )
            + "\n",
            encoding="utf-8",
        )

    write_comparison("1")
    assert checker.main(args) == 0
    output = capsys.readouterr().out
    assert "pins_total=1 matched=1 in_band=1 outside_band=0 unmatched=0" in output

    write_comparison("1.1")
    assert checker.main(args) == 1
    output = capsys.readouterr().out
    assert "pins_total=1 matched=1 in_band=0 outside_band=1 unmatched=0" in output

    sidecar.write_text("", encoding="utf-8")
    assert checker.main(args) == 1
    output = capsys.readouterr().out
    assert "pins_total=1 matched=0 in_band=0 outside_band=0 unmatched=1" in output
    assert '"no_compilation_comparison_for_reference": 1' in output


def test_compilation_comparison_sidecar_failure_preserves_target(tmp_path, monkeypatch) -> None:
    import pytest

    from simulator.battery import compilation_tier
    from simulator.diagnostic_helpers import species_rail_differential

    observation = _mgo_janaf_observation()
    target = tmp_path / "compilation-comparisons.jsonl"
    target.write_bytes(b"previous sidecar\n")

    def fail(_point):
        raise RuntimeError("comparison failed")

    monkeypatch.setattr(species_rail_differential, "score_cea_point", fail)

    with pytest.raises(RuntimeError, match="comparison failed"):
        compilation_tier.write_compilation_comparisons_jsonl(
            _context(observation), target
        )

    assert target.read_bytes() == b"previous sidecar\n"
    assert list(tmp_path.iterdir()) == [target]


def test_every_ellingham_segment_names_one_product() -> None:
    for metal, segments in ELLINGHAM_FIT_SEGMENTS.items():
        for segment in segments:
            product = _parse_product(segment)
            assert product is not None, (metal, segment.phase_basis)
            assert product.formula


def test_series_cells_are_scalar_views_and_intervals_are_not_midpoints() -> None:
    from simulator.battery.records import Observation

    identity = _na2o_liquid()
    experiment = F.tabulation_experiment()
    series = F.observation(
        "na2o-series",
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
                (_T, _PRINTED_DFG),
                (Decimal("2100"), Decimal("-10")),
            ),
        ),
    )
    cells = tuple(_iter_compilation_series_cells(series, "compilations-janaf/janaf-Na.yaml"))
    assert [cell.observation_id for cell in cells] == [
        "na2o-series#t2200v-3.886",
        "na2o-series#t2100v-10",
    ]
    assert all(not isinstance(cell, Observation) for cell in cells)
    assert all(cell.parent is series for cell in cells)
    swapped = replace(
        series,
        value=Value(
            ValueKind.SERIES,
            series=(
                (Decimal("2100"), Decimal("-10")),
                (_T, _PRINTED_DFG),
            ),
        ),
    )
    assert [cell.observation_id for cell in _iter_compilation_series_cells(swapped, "compilations-janaf/janaf-Na.yaml")] == [
        "na2o-series#t2100v-10",
        "na2o-series#t2200v-3.886",
    ]
    assert cells[0].value.point == _PRINTED_DFG
    assert cells[1].value.point == Decimal("-10")
    assert cells[0].identity.temperature_K.value == _T
    # Not the mean of −3.886 and −10.
    assert cells[0].value.point != ( _PRINTED_DFG + Decimal("-10") ) / 2
    ctx = _context(series)
    assert comparison_candidates(ctx) == ()


def test_compilation_series_score_pins_cell_results_and_partial_refusal(monkeypatch) -> None:
    from simulator.battery.compilation_tier import ThermoAttempt, compilation_tier_census
    from simulator.battery.enums import QUANTITY_UNITS, MetricOperation
    from simulator.battery.records import DecisionBand, Execution
    from simulator.battery.score import ENGINE_CHANNELS, score_store

    identity = replace(_na2o_liquid(), temperature_K=State.unknown("series"))
    series = F.observation(
        "cell-pin-series",
        "exp-1",
        identity,
        Decimal("0"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    pairs = (
        *((Decimal(1000 + 100 * index), Decimal(-20 + index)) for index in range(10)),
        (Decimal("1900"), Decimal("-11")),
        (Decimal("2000"), Decimal("-10")),
    )
    series = replace(series, value=Value(ValueKind.SERIES, series=pairs))
    origin = "compilations-janaf/janaf-Na.yaml"
    ctx = _context(series, origins={series.observation_id: origin})
    offsets = {
        Decimal(1000 + 100 * index): Decimal(index + 1)
        for index in range(10)
    }

    def predict(engine, cell, **kwargs):
        del kwargs
        temperature = cell.identity.temperature_K.value
        if temperature == Decimal("2000"):
            return EnginePrediction(
                engine,
                ENGINE_CHANNELS[engine],
                Execution(state=ExecutionState.NOT_PROBED),
                coefficient_sources=("janaf-4th",),
                lineage_complete=True,
                refusal_reason=RefusalReason.UNSUPPORTED,
                refusal_detail={"reason": "synthetic-cell-unavailable"},
                identity=cell.identity,
            )
        offset = offsets[temperature]
        return EnginePrediction(
            engine,
            ENGINE_CHANNELS[engine],
            Execution(
                state=ExecutionState.PRODUCED,
                call_evidence=f"synthetic-cell-{temperature}",
            ),
            value=cell.value.point + offset,
            unit=QUANTITY_UNITS[Quantity.DELTA_FG],
            coefficient_sources=("janaf-4th",),
            lineage_complete=True,
            identity=cell.identity,
        )

    residuals, _candidates = score_store(
        ctx,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        predict=predict,
    )
    expected_references = [
        *(f"cell-pin-series#t{1000 + 100 * index}v{-20 + index}" for index in range(10)),
        "cell-pin-series#t1900v-11n1",
        "cell-pin-series#t2000v-10",
    ]
    assert [row.reference for row in residuals] == expected_references
    assert [row.status for row in residuals] == [
        *(ResidualStatus.NO_BAND for _ in range(11)),
        ResidualStatus.REFUSED,
    ]
    for index, row in enumerate(residuals[:-1], start=1):
        assert row.numeric is not None
        assert (
            row.numeric.value,
            row.numeric.unit,
            row.numeric.operation,
            row.numeric.metric_uncertainty,
            row.numeric.verdict,
            row.numeric.decision_band,
        ) == (
            Decimal(index if index <= 10 else 10),
            QUANTITY_UNITS[Quantity.DELTA_FG],
            MetricOperation.ABSOLUTE,
            None,
            None,
            None,
        )
        assert [
            (notice.kind, notice.reason, notice.origin)
            for notice in row.notices
        ] == [
            (
                NoticeKind.DERIVATION_USES_COMPILATION,
                "Do not validate an engine against a compilation it consumes. "
                "same-source compilation=nist-janaf-4th uncertainty=none",
                row.reference,
            ),
            (
                NoticeKind.ENGINE_MODEL_CAVEAT,
                "derived_band_insufficient_sources",
                "decision-band",
            ),
        ]
    refused = residuals[-1]
    assert refused.numeric is None
    assert refused.refusal is not None
    assert (
        refused.refusal.reason,
        dict(refused.refusal.detail),
        refused.candidate_request.engine,
    ) == (
        RefusalReason.UNSUPPORTED,
        {"reason": "synthetic-cell-unavailable"},
        Engine.INTERNAL_ANALYTICAL,
    )

    def attempt(engine, cell, **kwargs):
        del engine, kwargs
        temperature = cell.identity.temperature_K.value
        if temperature == Decimal("2000"):
            return ThermoAttempt(
                None,
                None,
                Authority.REFUSED,
                (),
                RefusalReason.UNSUPPORTED,
                {"reason": "synthetic-cell-unavailable"},
                "synthetic-refusal",
            )
        offset = offsets[temperature]
        return ThermoAttempt(
            cell.value.point + offset,
            QUANTITY_UNITS[Quantity.DELTA_FG],
            Authority.BRIDGE,
            (),
            None,
            {},
            f"synthetic-{temperature}",
        )

    monkeypatch.setattr(
        "simulator.battery.compilation_tier.predict_thermo_attempt", attempt
    )
    census = compilation_tier_census(
        ctx,
        engines=(Engine.MAGEMIN,),
        invoke_pure_phase=True,
        audit_compile_residual=False,
    )
    assert (
        census["reachable_points"],
        census["series_cells_expanded"],
        census["banded_series_cells_expanded"],
        census["transition_temperature_series_cells_left"],
    ) == (12, 12, 12, 0)
    row = census["rows"][0]
    assert (
        row["reachable"],
        row["engine_values"],
        row["numeric"],
        row["median_abs_residual"],
        row["refused"],
    ) == (
        12,
        11,
        11,
        "6",
        {"unsupported:synthetic-cell-unavailable": 1},
    )


def test_transition_temperature_and_empirical_series_stay_series() -> None:
    identity = _na2o_liquid(Quantity.TRANSITION_TEMPERATURE)
    experiment = F.tabulation_experiment()
    transition = F.observation(
        "transition",
        experiment.experiment_id,
        identity,
        Decimal("0"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
    )
    transition = replace(
        transition,
        value=Value(ValueKind.SERIES, series=((Decimal("1405"), Decimal("1405")),)),
    )
    assert tuple(_iter_compilation_series_cells(transition, "compilations-janaf/x.yaml")) == (
        transition,
    )
    empirical = replace(
        transition,
        observation_id="empirical-series",
        evidence=replace(
            transition.evidence, class_=State.of(EvidenceClass.MEASURED_DIRECT)
        ),
        value=Value(ValueKind.SERIES, series=((Decimal("1"), Decimal("2")), (Decimal("3"), Decimal("4")))),
    )
    assert tuple(_iter_compilation_series_cells(empirical, "kems.yaml")) == (empirical,)


def test_ellingham_na2o_matches_printed_janaf_within_fit_bound() -> None:
    identity = _na2o_liquid()
    observation = F.observation("na2o", "exp-1", identity, _PRINTED_DFG)
    attempt = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        observation,
    )
    assert attempt.value is not None
    assert attempt.unit == "kJ_per_declared_mol_basis"
    residual = attempt.value - _PRINTED_DFG
    # b-959 interpolates the printed JANAF liquid rows exactly; the former
    # unconstrained fit had a +0.1832 kJ/mol Na2O residual at this 2200 K row.
    assert abs(residual) < Decimal("0.001")
    # Retain the original per-oxide fit-error ceiling as an additional guard.
    assert abs(residual) < Decimal("0.221")
    assert attempt.refusal_reason is None

    prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, observation)
    assert prediction.value is not None
    assert float(prediction.value).hex() == float(attempt.value).hex()
    assert prediction.unit == attempt.unit


def test_ellingham_transforms_formation_values_to_printed_standard_pressure() -> None:
    temperature = Decimal("1200")
    bar_identity = F.cao_identity(
        Phase.CR,
        T_K=temperature,
        metal_phase=Phase.L,
        per=PerBasis.MOL_SPECIES,
        p_std=Decimal("100000"),
    )
    atm_identity = replace(
        bar_identity,
        standard_pressure_Pa=State.of(Decimal("101325")),
    )

    def prediction(identity, observation_id: str, quantity: Quantity) -> Decimal:
        attempt = predict_thermo_attempt(
            Engine.INTERNAL_ANALYTICAL,
            F.observation(
                observation_id,
                "exp-1",
                replace(identity, quantity=quantity),
                Decimal("0"),
            ),
        )
        assert attempt.value is not None
        assert attempt.refusal_reason is None
        return attempt.value

    bar_dfg = prediction(bar_identity, "cao-bar-dfg", Quantity.DELTA_FG)
    atm_dfg = prediction(atm_identity, "cao-atm-dfg", Quantity.DELTA_FG)
    pressure_log_ratio = (Decimal("101325") / Decimal("100000")).ln()
    expected_dfg_shift = standard_pressure_delta_g_kJ_per_mol(
        Fraction(-1, 2), temperature, Decimal("100000"), Decimal("101325")
    )
    assert abs((atm_dfg - bar_dfg) - expected_dfg_shift) < Decimal("1e-12")
    assert Decimal("-0.0657") < expected_dfg_shift < Decimal("-0.0656")

    bar_log_kf = prediction(bar_identity, "cao-bar-log-kf", Quantity.LOG10_KF)
    atm_log_kf = prediction(atm_identity, "cao-atm-log-kf", Quantity.LOG10_KF)
    expected_log_kf_shift = Decimal("0.5") * pressure_log_ratio / Decimal("10").ln()
    assert abs((atm_log_kf - bar_log_kf) - expected_log_kf_shift) < Decimal("1e-12")

    assert isinstance(bar_identity.reaction, State) and bar_identity.reaction.is_value
    reaction = bar_identity.reaction.value
    assert reaction is not None
    scaled_reaction = replace(
        reaction,
        terms=tuple(
            replace(term, coefficient=term.coefficient * 2)
            for term in reaction.terms
        ),
    )
    scaled_identity = replace(atm_identity, reaction=State.of(scaled_reaction))
    scaled_dfg = prediction(scaled_identity, "cao-atm-scaled-reaction", Quantity.DELTA_FG)
    assert scaled_dfg == atm_dfg

    o2_bar_identity = F.cao_identity(
        Phase.CR,
        T_K=temperature,
        metal_phase=Phase.L,
        per=PerBasis.MOL_O2,
        p_std=Decimal("100000"),
    )
    o2_atm_identity = replace(
        o2_bar_identity,
        standard_pressure_Pa=State.of(Decimal("101325")),
    )
    o2_bar_dfg = prediction(o2_bar_identity, "cao-o2-bar-dfg", Quantity.DELTA_FG)
    o2_atm_dfg = prediction(o2_atm_identity, "cao-o2-atm-dfg", Quantity.DELTA_FG)
    expected_o2_shift = standard_pressure_delta_g_kJ_per_mol(
        Fraction(-1), temperature, Decimal("100000"), Decimal("101325")
    )
    assert abs((o2_atm_dfg - o2_bar_dfg) - expected_o2_shift) < Decimal("1e-12")


def test_ellingham_rejects_element_reference_phase_mismatch() -> None:
    condensed = F.cao_identity(
        Phase.CR,
        T_K=Decimal("1800"),
        metal_phase=Phase.CR,
        per=PerBasis.MOL_SPECIES,
        p_std=Decimal("101325"),
    )
    refused = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation("cao-condensed-reference", "exp-1", condensed, Decimal("0")),
    )
    assert refused.value is None
    assert refused.refusal_reason is RefusalReason.IDENTITY_MISMATCH
    assert refused.refusal_detail["reason"] == "identity-mismatch-element-reference-phase"
    assert refused.refusal_detail["element"] == "Ca"
    assert refused.refusal_detail["cell_phase"] == Phase.CR.value
    assert refused.refusal_detail["segment_phase"] == Phase.G.value
    assert refused.refusal_detail["observation_element_basis"] == "Ca(cr)"
    assert refused.refusal_detail["segment_element_basis"] == "Ca(g)"

    gas_bar = F.cao_identity(
        Phase.CR,
        T_K=Decimal("1800"),
        metal_phase=Phase.G,
        per=PerBasis.MOL_SPECIES,
        p_std=Decimal("100000"),
    )
    gas_atm = replace(gas_bar, standard_pressure_Pa=State.of(Decimal("101325")))
    bar_attempt = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation("cao-gas-bar", "exp-1", gas_bar, Decimal("0")),
    )
    atm_attempt = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation("cao-gas-atm", "exp-1", gas_atm, Decimal("0")),
    )
    assert bar_attempt.value is not None
    assert atm_attempt.value is not None
    expected_shift = standard_pressure_delta_g_kJ_per_mol(
        Fraction(-3, 2), Decimal("1800"), Decimal("100000"), Decimal("101325")
    )
    assert abs((atm_attempt.value - bar_attempt.value) - expected_shift) < Decimal("1e-12")


# Fe(gamma) is the 1200 K segment allotrope, so it keeps the segment number,
# including the 1 atm shift. The mismatched bases below are refused.
_FEO_CRYSTAL_1200K = Decimal("-194.25060000000002")
_FEO_CRYSTAL_1200K_ATM = Decimal("-194.3162658956496301986338624")


def _with_reactant_basis(
    identity,
    phase: Phase,
    polymorph: Polymorph | None,
):
    """Replace the negative non-O2 reactant phase and allotrope."""

    reaction = identity.reaction.value
    assert reaction is not None

    def species_for(formula: str) -> Species:
        return Species(
            formula,
            phase,
            polymorph=None if polymorph is None else State.of(polymorph),
        )

    terms = tuple(
        replace(term, species=species_for(term.species.formula))
        if term.coefficient < 0 and term.species.formula != "O2"
        else term
        for term in reaction.terms
    )
    elements = tuple(
        (name, species_for(species.formula)) if species.formula != "O2" else (name, species)
        for name, species in identity.formation_elements.value
    )
    return replace(
        identity,
        reaction=State.of(replace(reaction, terms=terms)),
        formation_elements=State.of(elements),
    )


def _assert_ellingham_number(observation_id: str, identity, value: Decimal, evidence: str):
    attempt = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation(observation_id, "exp-1", identity, Decimal("0")),
    )
    assert attempt.refusal_reason is None
    assert attempt.refusal_detail == {}
    assert attempt.value == value
    assert attempt.call_evidence == evidence
    return attempt


def _assert_element_basis_refusal(
    observation_id: str,
    identity,
    detail: str,
    observation_basis: str,
    segment_basis: str,
    *,
    cell_phase: str,
    segment_phase: str,
):
    attempt = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation(observation_id, "exp-1", identity, Decimal("0")),
    )
    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.IDENTITY_MISMATCH
    assert attempt.refusal_detail["reason"] == detail
    assert attempt.refusal_detail["observation_element_basis"] == observation_basis
    assert attempt.refusal_detail["segment_element_basis"] == segment_basis
    assert attempt.refusal_detail["cell_phase"] == cell_phase
    assert attempt.refusal_detail["segment_phase"] == segment_phase
    return attempt


def test_ellingham_refuses_element_basis_mismatch_at_every_pressure() -> None:
    feo_liquid = F.oxide_identity(
        "FeO",
        Phase.L,
        T_K=Decimal("2000"),
        metal_formula="Fe",
        metal_phase=Phase.L,
        nu_metal=Fraction(1),
        nu_o2=Fraction(1, 2),
        per=PerBasis.MOL_SPECIES,
        p_std=Decimal("100000"),
    )
    fe_alpha_liquid = _with_reactant_basis(feo_liquid, Phase.CR, Polymorph.ALPHA)
    for observation_id, identity in (
        ("feo-alpha-liquid-1bar", fe_alpha_liquid),
        (
            "feo-alpha-liquid-missing-pressure",
            replace(
                fe_alpha_liquid,
                standard_pressure_Pa=State.unknown("pressure not printed"),
            ),
        ),
    ):
        _assert_element_basis_refusal(
            observation_id,
            identity,
            "identity-mismatch-element-reference-phase",
            "Fe(cr,alpha)",
            "Fe(l)",
            cell_phase=Phase.CR.value,
            segment_phase=Phase.L.value,
        )

    feo_crystal = F.oxide_identity(
        "FeO",
        Phase.CR,
        T_K=Decimal("1200"),
        metal_formula="Fe",
        metal_phase=Phase.CR,
        nu_metal=Fraction(1),
        nu_o2=Fraction(1, 2),
        per=PerBasis.MOL_SPECIES,
        p_std=Decimal("100000"),
        polymorph="crystalline",
    )
    crystal_evidence = "ellingham:Fe:s:T=1200:generic-solid"
    refused = _assert_element_basis_refusal(
        "feo-crystal-alpha-1bar",
        _with_reactant_basis(feo_crystal, Phase.CR, Polymorph.ALPHA),
        "identity-mismatch-element-reference-allotrope",
        "Fe(cr,alpha)",
        "Fe(cr,gamma)",
        cell_phase=Phase.CR.value,
        segment_phase=Phase.CR.value,
    )
    assert refused.refusal_detail["element"] == "Fe"
    assert refused.refusal_detail["cell_allotrope"] == Polymorph.ALPHA.value
    assert refused.refusal_detail["segment_allotrope"] == "gamma"
    # REFERENCE at 1200 K is gamma on Fe-003, the same allotrope as the segment.
    for name, polymorph in (
        ("gamma", Polymorph.GAMMA),
        ("omitted", None),
        ("reference", Polymorph.REFERENCE),
    ):
        answered = _assert_ellingham_number(
            f"feo-crystal-{name}-1bar",
            _with_reactant_basis(feo_crystal, Phase.CR, polymorph),
            _FEO_CRYSTAL_1200K,
            crystal_evidence,
        )
        assert not any(
            notice.reason.startswith("element-reference-state-unresolved")
            for notice in answered.notices
        )
    fe_alpha_crystal = _with_reactant_basis(feo_crystal, Phase.CR, Polymorph.ALPHA)
    _assert_element_basis_refusal(
        "feo-crystal-alpha-1atm",
        replace(fe_alpha_crystal, standard_pressure_Pa=State.of(Decimal("101325"))),
        "identity-mismatch-element-reference-allotrope",
        "Fe(cr,alpha)",
        "Fe(cr,gamma)",
        cell_phase=Phase.CR.value,
        segment_phase=Phase.CR.value,
    )
    fe_gamma_crystal = _with_reactant_basis(feo_crystal, Phase.CR, Polymorph.GAMMA)
    _assert_ellingham_number(
        "feo-crystal-gamma-1atm",
        replace(fe_gamma_crystal, standard_pressure_Pa=State.of(Decimal("101325"))),
        _FEO_CRYSTAL_1200K_ATM,
        crystal_evidence,
    )

    cao_crystal = F.cao_identity(
        Phase.CR,
        T_K=Decimal("1800"),
        metal_phase=Phase.CR,
        per=PerBasis.MOL_SPECIES,
        p_std=Decimal("100000"),
    )
    for observation_id, identity in (
        ("cao-cr-1bar", cao_crystal),
        ("cao-cr-log10-1bar", replace(cao_crystal, quantity=Quantity.LOG10_KF)),
    ):
        refused = _assert_element_basis_refusal(
            observation_id,
            identity,
            "identity-mismatch-element-reference-phase",
            "Ca(cr)",
            "Ca(g)",
            cell_phase=Phase.CR.value,
            segment_phase=Phase.G.value,
        )
        assert refused.refusal_detail["element"] == "Ca"


_MNO_CRYSTAL_1800K = Decimal("-248.185")


def _mno_identity(phase: Phase, temperature: str, metal_phase: Phase = Phase.L):
    return F.oxide_identity(
        "MnO",
        phase,
        T_K=Decimal(temperature),
        metal_formula="Mn",
        metal_phase=metal_phase,
        nu_metal=Fraction(1),
        nu_o2=Fraction(1, 2),
        per=PerBasis.MOL_SPECIES,
        p_std=Decimal("100000"),
        polymorph="crystalline" if phase is Phase.CR else None,
    )


def test_ellingham_mno_liquid_label_refuses_copied_crystal_coefficients() -> None:
    """A liquid MnO identity does not receive the crystal neighbour's dH and dS.

    The crystal neighbour at 1800 K keeps that number. Solid MnO at 2200 K
    and liquid MnO at 1800 K stay phase-incompatible. Liquid MnO above the
    label's range stays an outside-segment refusal.
    """

    liquid = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation(
            "mno-liquid-2200",
            "exp-1",
            _mno_identity(Phase.L, "2200"),
            Decimal("0"),
        ),
    )
    assert liquid.value is None
    assert liquid.refusal_reason is RefusalReason.IDENTITY_MISMATCH
    assert liquid.refusal_detail["reason"] == (
        "ellingham-liquid-label-copies-crystal-coefficients"
    )
    assert liquid.refusal_detail["observation_product_basis"] == "MnO(l)"
    assert "MnO(lit. liquid range)" in liquid.refusal_detail["segment_phase_basis"]
    assert "MnO(s)" in liquid.refusal_detail["crystal_neighbour_phase_basis"]
    assert liquid.call_evidence == "ellingham:Mn:lit. liquid range:T=2200"
    crystal = _assert_ellingham_number(
        "mno-crystal-1800",
        _mno_identity(Phase.CR, "1800"),
        _MNO_CRYSTAL_1800K,
        "ellingham:Mn:s:T=1800:generic-solid",
    )
    assert crystal.notices[0].reason == (
        "Ellingham segment (1519.0, 2058.0) authority reconstructed_limited"
    )
    for observation_id, identity in (
        ("mno-crystal-2200", _mno_identity(Phase.CR, "2200")),
        ("mno-liquid-1800", _mno_identity(Phase.L, "1800")),
    ):
        refused = predict_thermo_attempt(
            Engine.INTERNAL_ANALYTICAL,
            F.observation(observation_id, "exp-1", identity, Decimal("0")),
        )
        assert refused.value is None
        assert refused.refusal_reason is RefusalReason.UNSUPPORTED
        assert refused.refusal_detail["reason"] == (
            "ellingham-phase-or-polymorph-not-in-fit"
        )
    outside = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation(
            "mno-liquid-2700",
            "exp-1",
            _mno_identity(Phase.L, "2700"),
            Decimal("0"),
        ),
    )
    assert outside.value is None
    assert outside.refusal_detail["reason"] == "ellingham-formation-outside-segment"
    assert outside.call_evidence == "ellingham:Mn:lit. liquid range:T=2700:outside-segment"


def test_ellingham_pressure_transform_refuses_unknown_reaction_or_phase() -> None:
    # The 1200 K segment is Ca(l). The metal matches it, so an unknown
    # product phase stays the pressure transform's refusal.
    identity = F.cao_identity(
        Phase.CR,
        T_K=Decimal("1200"),
        metal_phase=Phase.L,
        per=PerBasis.MOL_SPECIES,
        p_std=Decimal("101325"),
    )
    no_reaction = replace(identity, reaction=State.unknown("not printed"))
    refused_reaction = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation("cao-no-reaction", "exp-1", no_reaction, Decimal("0")),
    )
    assert refused_reaction.value is None
    assert refused_reaction.refusal_reason is RefusalReason.IDENTITY_UNKNOWN
    assert refused_reaction.refusal_detail["reason"] == (
        "standard-pressure-transform-reaction-unknown"
    )

    assert isinstance(identity.reaction, State) and identity.reaction.is_value
    reaction = identity.reaction.value
    assert reaction is not None
    unknown_phase_term = replace(
        reaction.terms[0],
        species=replace(reaction.terms[0].species, phase=State.unknown("not printed")),
    )
    unknown_phase_reaction = replace(
        reaction,
        terms=(unknown_phase_term, *reaction.terms[1:]),
    )
    no_phase = replace(identity, reaction=State.of(unknown_phase_reaction))
    refused_phase = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation("cao-no-phase", "exp-1", no_phase, Decimal("0")),
    )
    assert refused_phase.value is None
    assert refused_phase.refusal_reason is RefusalReason.IDENTITY_UNKNOWN
    assert refused_phase.refusal_detail["reason"] == (
        "standard-pressure-transform-phase-unknown"
    )


def _with_term_phase(identity, formula: str, phase: State):
    reaction = identity.reaction.value
    assert reaction is not None
    terms = tuple(
        replace(term, species=replace(term.species, phase=phase))
        if term.species.formula == formula
        else term
        for term in reaction.terms
    )
    return replace(identity, reaction=State.of(replace(reaction, terms=terms)))


# Captured from predict_thermo_attempt on the matching element basis.
_CAO_CRYSTAL_1100K = Decimal("-520.29700025")
_NIO_CRYSTAL_1100K = Decimal("-140.6632534284")
_ZRO2_BETA_1500K = Decimal("-819.6519385441172")


def test_unknown_phase_on_one_term_does_not_skip_a_known_element_mismatch() -> None:
    """Unknown O2 does not hide Fe(cr) against the Fe(l) segment.

    The element gate refuses at 1 bar, with pressure missing, and at 1 atm
    before the pressure transform.
    """

    feo_liquid = F.oxide_identity(
        "FeO",
        Phase.L,
        T_K=Decimal("2000"),
        metal_formula="Fe",
        metal_phase=Phase.CR,
        nu_metal=Fraction(1),
        nu_o2=Fraction(1, 2),
        per=PerBasis.MOL_SPECIES,
        p_std=Decimal("100000"),
    )
    unknown_o2 = _with_term_phase(
        feo_liquid, "O2", State.unknown("O2 phase absent")
    )
    for observation_id, identity in (
        ("feo-unknown-o2-1bar", unknown_o2),
        (
            "feo-unknown-o2-missing-pressure",
            replace(unknown_o2, standard_pressure_Pa=State.unknown("pressure not printed")),
        ),
        (
            "feo-unknown-o2-1atm",
            replace(unknown_o2, standard_pressure_Pa=State.of(Decimal("101325"))),
        ),
    ):
        _assert_element_basis_refusal(
            observation_id,
            identity,
            "identity-mismatch-element-reference-phase",
            "Fe(cr)",
            "Fe(l)",
            cell_phase=Phase.CR.value,
            segment_phase=Phase.L.value,
        )


def test_declared_allotrope_against_generic_solid_uses_the_reference_table() -> None:
    """Ca(s) at 1100 K is beta on Ca-001. Ni(s) names no allotrope.

    Crystalline names no allotrope. Its answer is the omitted-allotrope
    value from this same production call.
    """

    cao = F.cao_identity(
        Phase.CR,
        T_K=Decimal("1100"),
        metal_phase=Phase.CR,
        per=PerBasis.MOL_SPECIES,
        p_std=Decimal("100000"),
    )
    evidence = "ellingham:Ca:s:T=1100:generic-solid"
    refused = _assert_element_basis_refusal(
        "cao-1100-alpha",
        _with_reactant_basis(cao, Phase.CR, Polymorph.ALPHA),
        "identity-mismatch-element-reference-allotrope",
        "Ca(cr,alpha)",
        "Ca(cr,beta)",
        cell_phase=Phase.CR.value,
        segment_phase=Phase.CR.value,
    )
    assert refused.refusal_detail["cell_allotrope"] == "alpha"
    assert refused.refusal_detail["segment_allotrope"] == "beta"
    omitted_answer = None
    for name, polymorph in (
        ("beta", Polymorph.BETA),
        ("omitted", None),
        ("reference", Polymorph.REFERENCE),
    ):
        attempt = _assert_ellingham_number(
            f"cao-1100-{name}",
            _with_reactant_basis(cao, Phase.CR, polymorph),
            _CAO_CRYSTAL_1100K,
            evidence,
        )
        if name == "omitted":
            omitted_answer = attempt.value
    assert omitted_answer is not None
    _assert_ellingham_number(
        "cao-1100-crystalline",
        _with_reactant_basis(cao, Phase.CR, Polymorph.CRYSTALLINE),
        omitted_answer,
        evidence,
    )
    nio = F.oxide_identity(
        "NiO",
        Phase.CR,
        T_K=Decimal("1100"),
        metal_formula="Ni",
        metal_phase=Phase.CR,
        nu_metal=Fraction(1),
        nu_o2=Fraction(1, 2),
        per=PerBasis.MOL_SPECIES,
        p_std=Decimal("100000"),
        polymorph="crystalline",
    )
    ni_evidence = "ellingham:Ni:s:T=1100:generic-solid"
    refused_ni = _assert_element_basis_refusal(
        "nio-1100-alpha",
        _with_reactant_basis(nio, Phase.CR, Polymorph.ALPHA),
        "identity-mismatch-element-reference-allotrope",
        "Ni(cr,alpha)",
        "Ni(cr)",
        cell_phase=Phase.CR.value,
        segment_phase=Phase.CR.value,
    )
    assert refused_ni.refusal_detail["segment_allotrope"] is None
    for name, polymorph in (("omitted", None), ("reference", Polymorph.REFERENCE)):
        _assert_ellingham_number(
            f"nio-1100-{name}",
            _with_reactant_basis(nio, Phase.CR, polymorph),
            _NIO_CRYSTAL_1100K,
            ni_evidence,
        )


def test_zr_cea_letter_is_the_janaf_allotrope() -> None:
    """CEA Zr(b) and JANAF beta are one allotrope. Alpha is the other."""

    zro2 = F.oxide_identity(
        "ZrO2",
        Phase.CR,
        T_K=Decimal("1500"),
        metal_formula="Zr",
        metal_phase=Phase.CR,
        nu_metal=Fraction(1),
        nu_o2=Fraction(1),
        per=PerBasis.MOL_SPECIES,
        p_std=Decimal("100000"),
        polymorph="ii",
    )
    evidence = "ellingham:Zr:II:T=1500"
    for name, polymorph in (("beta", Polymorph.BETA), ("omitted", None)):
        _assert_ellingham_number(
            f"zro2-{name}-1500",
            _with_reactant_basis(zro2, Phase.CR, polymorph),
            _ZRO2_BETA_1500K,
            evidence,
        )
    _assert_element_basis_refusal(
        "zro2-alpha-1500",
        _with_reactant_basis(zro2, Phase.CR, Polymorph.ALPHA),
        "identity-mismatch-element-reference-allotrope",
        "Zr(cr,alpha)",
        "Zr(cr,beta)",
        cell_phase=Phase.CR.value,
        segment_phase=Phase.CR.value,
    )


def test_log10_kf_follows_delta_fg_and_has_no_kj_band() -> None:
    identity = _na2o_liquid(Quantity.LOG10_KF)
    attempt = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation("na2o-k", "exp-1", identity, _PRINTED_LOGK),
    )
    assert attempt.value is not None
    gibbs = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation("na2o-g", "exp-1", _na2o_liquid(), _PRINTED_DFG),
    )
    assert attempt.value == log10K_from_delta_fG_kJ_mol(gibbs.value, _T)
    assert abs(attempt.value - _PRINTED_LOGK) < Decimal("0.01")
    assert decision_band_for(Quantity.LOG10_KF, SourceRelation.INDEPENDENT) is None
    assert decision_band_for(Quantity.DELTA_FG, SourceRelation.INDEPENDENT) is None
    for quantity in (
        Quantity.CP,
        Quantity.S,
        Quantity.DELTA_FH,
        Quantity.H_MINUS_H298,
    ):
        assert decision_band_for(quantity, SourceRelation.INDEPENDENT) is None
        assert decision_band_for(quantity, SourceRelation.SAME_INPUT) is None


def test_engine_prediction_mutation_cannot_create_a_source_band(
    monkeypatch,
) -> None:
    from simulator.battery import score as score_module
    from simulator.battery.records import DecisionBand, Derivation, Execution, Locator
    from simulator.battery.score import EnginePrediction, score_store
    from simulator.battery.validity import GateOutcome

    monkeypatch.setattr(
        score_module, "run_validity_gates", lambda *args, **kwargs: GateOutcome(True)
    )

    experiment = F.tabulation_experiment()
    identity = replace(
        _na2o_liquid(Quantity.CP),
        reaction=State.not_applicable("not a formation quantity"),
        formation_elements=State.not_applicable("not a formation quantity"),
    )
    offsets = ("-2", "-1", "0", "1", "10", "-2", "-1", "0", "1", "10", "0.4")
    observations = []
    origins = {}
    for index, offset in enumerate(offsets):
        observation = F.observation(
            f"cp-cell-{index}",
            experiment.experiment_id,
            identity,
            Decimal(10 + index),
            evidence=EvidenceClass.MODEL_DERIVED,
            source_id="fixture-cp",
        )
        if index == 10:
            observation = replace(
                observation,
                uncertainty=Uncertainty(
                    kind=UncertaintyKind.PRINTED, verbatim="0.1"
                ),
                locator=Locator(
                    record="printed cp cell", note="unit='J/mol·K'"
                ),
                derivation=Derivation(
                    relation="source unit normalization",
                    inputs=(observation.observation_id,),
                    parameters=(),
                    output_unit="J_per_declared_mol_basis_per_K",
                ),
            )
        observations.append(observation)
        origins[observation.observation_id] = "fixture/cp-grid.yaml"
    ctx = _context(*observations, origins=origins)
    offset_by_id = {
        observation.observation_id: Decimal(offset)
        for observation, offset in zip(observations, offsets)
    }

    def predict(engine, observation, **kwargs):
        del kwargs
        scale = Decimal("10") if engine is Engine.VAPOROCK else Decimal("1")
        return EnginePrediction(
            engine=engine,
            channel="internal-analytical",
            execution=Execution(ExecutionState.PRODUCED, "test prediction"),
            value=observation.value.point + offset_by_id[observation.observation_id] * scale,
            unit="J_per_declared_mol_basis_per_K",
            authority=Authority.CERTIFIED,
            coefficient_sources=("unmapped-test-source",),
            lineage_complete=False,
            identity=observation.identity,
        )

    residuals, _ = score_store(
        ctx,
        engines=(Engine.INTERNAL_ANALYTICAL, Engine.VAPOROCK),
        predict=predict,
    )
    by_reference = {
        (residual.reference, residual.key.rsplit("::", 1)[-1]): residual
        for residual in residuals
    }
    for observation, offset in zip(observations[:10], offsets[:10]):
        residual = by_reference[(observation.observation_id, Engine.INTERNAL_ANALYTICAL.value)]
        assert residual.source_relation is SourceRelation.UNKNOWN
        assert residual.numeric is not None
        assert residual.numeric.decision_band is None
        assert residual.status is ResidualStatus.NO_BAND
        vaporock_residual = by_reference[(observation.observation_id, Engine.VAPOROCK.value)]
        assert vaporock_residual.numeric is not None
        assert vaporock_residual.numeric.decision_band is None
        assert vaporock_residual.status is ResidualStatus.NO_BAND
    printed = by_reference[(observations[10].observation_id, Engine.INTERNAL_ANALYTICAL.value)]
    assert printed.source_relation is SourceRelation.UNKNOWN
    assert printed.numeric is not None
    assert printed.numeric.decision_band is not None
    assert printed.numeric.decision_band.rule.startswith("printed_unstated:")
    assert printed.numeric.decision_band.value == Decimal("0.1")
    assert printed.status is ResidualStatus.MISMATCH
    vaporock = by_reference[(observations[0].observation_id, Engine.VAPOROCK.value)]
    assert vaporock.numeric is not None
    assert vaporock.numeric.decision_band is None
    small_ctx = _context(
        *observations[:9],
        origins={item.observation_id: origins[item.observation_id] for item in observations[:9]},
    )
    small, _ = score_store(
        small_ctx,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        predict=predict,
    )
    assert len(small) == 9
    assert all(item.status is ResidualStatus.NO_BAND for item in small)
    assert all(item.numeric is not None and item.numeric.decision_band is None for item in small)


def test_log10_k_star_stays_typed_outside_formation_ellingham() -> None:
    attempt = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation(
            "na2o-k-star",
            "exp-1",
            _na2o_liquid(Quantity.LOG10_K_STAR),
            Decimal("-4.25"),
        ),
    )
    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.UNSUPPORTED
    assert attempt.refusal_detail["reason"] == "ellingham-emits-reaction-dg-only"


def test_zero_kelvin_row_does_not_blank_later_series_points() -> None:
    from simulator.battery.compilation_tier import compilation_tier_census

    identity = replace(
        F.o2_identity(),
        quantity=Quantity.CP,
        temperature_K=State.unknown("series"),
        reaction=State.not_applicable("not a formation quantity"),
        formation_elements=State.not_applicable("not a formation quantity"),
    )
    experiment = F.tabulation_experiment()
    series = F.observation(
        "na2o-series",
        experiment.experiment_id,
        identity,
        Decimal("0"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    series = replace(
        series,
        value=Value(
            ValueKind.SERIES,
            series=((Decimal("0"), Decimal("0")), (_T, Decimal("30"))),
        ),
    )
    out = compilation_tier_census(
        _context(series),
        engines=(Engine.NASA_CEA_9,),
        audit_compile_residual=False,
    )
    row = out["rows"][0]
    assert row["reachable"] == 2
    assert row["refused"]["identity_unknown:temperature-not-positive"] == 1
    assert row["numeric"] == 1


def test_compilation_census_counts_measured_candidates_without_a_rail() -> None:
    from simulator.battery.compilation_tier import compilation_tier_census

    identity = _na2o_liquid(Quantity.VISCOSITY)
    observation = F.observation(
        "viscosity-no-rail",
        "exp-1",
        identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )
    result = compilation_tier_census(
        _context(observation),
        engines=(Engine.MAGEMIN,),
        audit_compile_residual=False,
    )

    assert result["comparison_candidates"] == 1
    assert result["measured_candidates_by_rail"] == {"none": 1}

def test_census_keeps_unknown_relation_decision_when_band_exists(monkeypatch) -> None:
    from simulator.battery import score as score_module
    from simulator.battery.compilation_tier import compilation_tier_census
    from simulator.battery.records import Derivation, Execution, Locator

    experiment = F.tabulation_experiment()
    identity = replace(
        _na2o_liquid(Quantity.CP),
        reaction=State.not_applicable("not a formation quantity"),
        formation_elements=State.not_applicable("not a formation quantity"),
    )
    observation = F.observation(
        "unknown-census-cp",
        experiment.experiment_id,
        identity,
        Decimal("10"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="janaf-4th",
    )
    observation = replace(
        observation,
        uncertainty=Uncertainty(kind=UncertaintyKind.PRINTED, verbatim="0.1"),
        locator=Locator(record="printed cp cell", note="unit='J/mol·K'"),
        derivation=Derivation(
            relation="source unit normalization",
            inputs=(observation.observation_id,),
            parameters=(),
            output_unit="J_per_declared_mol_basis_per_K",
        ),
    )
    monkeypatch.setattr(
        score_module,
        "resolve_source_relation",
        lambda *args, **kwargs: SourceRelation.UNKNOWN,
    )
    def predict(engine, obs, **kwargs):
        del kwargs
        return EnginePrediction(
            engine=engine,
            channel=score_module.ENGINE_CHANNELS[engine],
            execution=Execution(ExecutionState.PRODUCED, "test"),
            value=obs.value.point + Decimal("1"),
            unit="J_per_declared_mol_basis_per_K",
            authority=Authority.CERTIFIED,
            coefficient_sources=("unmapped-test-source",),
            lineage_complete=False,
            identity=obs.identity,
        )

    monkeypatch.setattr(score_module, "predict_with_engine", predict)
    out = compilation_tier_census(
        _context(observation),
        engines=(Engine.INTERNAL_ANALYTICAL,),
        audit_compile_residual=False,
    )
    stratum = out["rows"][0]["decision_strata"][0]
    assert stratum["relation"] == "unknown"
    assert stratum["band_kind"] == "printed_unstated"
    assert stratum["mismatch_count"] == 1
    unprinted = replace(
        observation,
        uncertainty=Uncertainty(kind=UncertaintyKind.NONE),
        locator=None,
        derivation=None,
    )
    no_band = compilation_tier_census(
        _context(unprinted),
        engines=(Engine.INTERNAL_ANALYTICAL,),
        audit_compile_residual=False,
    )["rows"][0]["decision_strata"][0]
    assert no_band["band_kind"] == "no_band"
    assert no_band["no_band_reason"] == "derived_band_insufficient_sources"
    assert no_band["band_derived_n"] is None
    assert no_band["n"] == 1
    assert no_band["signed_median_residual"] == "1"
    assert no_band["mad"] == "0"
    assert no_band["bias_to_scatter_ratio"] is None
    assert no_band["max_abs_residual"] == "1"
    assert no_band["tail_in_count"] is None


def test_census_strata_use_scorer_pool_for_refusals_and_observation_flags(monkeypatch) -> None:
    from simulator.battery import score as score_module
    from simulator.battery.compilation_tier import ThermoAttempt, compilation_tier_census
    from simulator.battery.records import Execution, Notice
    from simulator.battery.score import score_store
    from simulator.battery.validity import GateOutcome

    monkeypatch.setattr(score_module, "run_validity_gates", lambda *args, **kwargs: GateOutcome(True))
    monkeypatch.setattr(
        "simulator.battery.validity.run_validity_gates",
        lambda *args, **kwargs: GateOutcome(True),
    )
    monkeypatch.setattr(score_module, "resolve_source_relation", lambda *args, **kwargs: SourceRelation.UNKNOWN)
    experiment = F.tabulation_experiment()
    identity = replace(
        _na2o_liquid(Quantity.CP),
        reaction=State.not_applicable("not a formation quantity"),
        formation_elements=State.not_applicable("not a formation quantity"),
    )
    offsets = [Decimal(value) for value in range(10)] + [Decimal("100"), Decimal("100")]
    observations = []
    for index, offset in enumerate(offsets):
        observation = F.observation(
            f"shared-pool-{index}",
            experiment.experiment_id,
            identity,
            Decimal(10 + index),
            evidence=EvidenceClass.COMPILATION_ASSESSED,
            source_id="janaf-4th",
        )
        if index == 11:
            observation = replace(
                observation,
                notices=(
                    Notice(
                        kind=NoticeKind.UNVERIFIED_APPARATUS,
                        affected_quantities=(Quantity.CP,),
                        reason="apparatus_unverified:test",
                        origin=observation.observation_id,
                    ),
                ),
            )
        observations.append(observation)
    context = _context(*observations)
    offset_by_id = {
        observation.observation_id: offset
        for observation, offset in zip(observations, offsets)
    }

    def predict(engine, observation, **kwargs):
        del kwargs
        candidate_identity = observation.identity
        if observation.observation_id == observations[10].observation_id:
            candidate_identity = replace(
                candidate_identity,
                species=Species("MgO", Phase.L),
            )
        return EnginePrediction(
            engine=engine,
            channel=score_module.ENGINE_CHANNELS[engine],
            execution=Execution(ExecutionState.PRODUCED, "test prediction"),
            value=observation.value.point + offset_by_id[observation.observation_id],
            unit="J_per_declared_mol_basis_per_K",
            authority=Authority.CERTIFIED,
            coefficient_sources=("unmapped-test-source",),
            lineage_complete=False,
            identity=candidate_identity,
        )

    monkeypatch.setattr(score_module, "predict_with_engine", predict)
    monkeypatch.setattr(
        "simulator.battery.compilation_tier.predict_thermo_attempt",
        lambda engine, obs, **kwargs: ThermoAttempt(
            value=obs.value.point + offset_by_id[obs.observation_id],
            unit="J_per_declared_mol_basis_per_K",
            authority=Authority.CERTIFIED,
            notices=(),
            refusal_reason=None,
            refusal_detail={},
            call_evidence="test",
        ),
    )
    residuals, _ = score_store(
        context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        predict=predict,
    )
    identity_refusal = next(
        residual for residual in residuals if residual.reference == observations[10].observation_id
    )
    flagged = next(
        residual for residual in residuals if residual.reference == observations[11].observation_id
    )
    assert identity_refusal.status is ResidualStatus.REFUSED
    assert flagged.status is ResidualStatus.NO_BAND
    assert any(notice.kind is NoticeKind.UNVERIFIED_APPARATUS for notice in flagged.notices)
    scorer_stratum = score_module._compilation_decision_strata(residuals, context)[0]

    census = compilation_tier_census(
        context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        audit_compile_residual=False,
    )
    census_stratum = census["rows"][0]["decision_strata"][0]
    for key in (
        "n",
        "signed_median_residual",
        "band_value",
        "bias_to_scatter_ratio",
        "match_count",
    ):
        assert census_stratum[key] == scorer_stratum[key]
    assert census_stratum["n"] == 10
    assert census_stratum["signed_median_residual"] == "4.5"
    assert census_stratum["bias_to_scatter_ratio"] == "1.8"
    assert census_stratum["band_value"] == []
    assert census_stratum["band_kind"] == "no_band"
    assert census_stratum["band_derived_n"] is None
    assert census_stratum["match_count"] == 0
    assert census_stratum["no_band_count"] == 10


def test_census_decision_counters_partition_same_source_no_band_rows(monkeypatch) -> None:
    from simulator.battery import score as score_module
    from simulator.battery.compilation_tier import compilation_tier_census
    from simulator.battery.records import Execution
    from simulator.battery.validity import GateOutcome

    monkeypatch.setattr(score_module, "run_validity_gates", lambda *args, **kwargs: GateOutcome(True))
    monkeypatch.setattr(score_module, "resolve_source_relation", lambda *args, **kwargs: SourceRelation.SAME_INPUT)
    experiment = F.tabulation_experiment()
    identity = replace(
        _na2o_liquid(Quantity.CP),
        reaction=State.not_applicable("not a formation quantity"),
        formation_elements=State.not_applicable("not a formation quantity"),
    )
    observation = F.observation(
        "same-source-no-band",
        experiment.experiment_id,
        identity,
        Decimal("10"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="janaf-4th",
    )

    def predict(engine, reference, **kwargs):
        del kwargs
        return EnginePrediction(
            engine=engine,
            channel=score_module.ENGINE_CHANNELS[engine],
            execution=Execution(ExecutionState.PRODUCED, "test prediction"),
            value=reference.value.point + Decimal("1"),
            unit="J_per_declared_mol_basis_per_K",
            authority=Authority.CERTIFIED,
            coefficient_sources=("unmapped-test-source",),
            lineage_complete=False,
            identity=reference.identity,
        )

    monkeypatch.setattr(score_module, "predict_with_engine", predict)
    row = compilation_tier_census(
        _context(observation),
        engines=(Engine.INTERNAL_ANALYTICAL,),
        audit_compile_residual=False,
    )["rows"][0]
    assert row["numeric"] == 1
    assert row["no_band"] == 1
    assert row["same_source"] == 0
    assert row["independent"] == 0
    assert row["unknown"] == 0
    assert row["no_band"] + row["same_source"] + row["independent"] + row["unknown"] == row["numeric"]
    stratum = row["decision_strata"][0]
    assert stratum["n"] == 1
    assert stratum["no_band_count"] + stratum["match_count"] + stratum["mismatch_count"] == stratum["n"]


def test_headline_decision_strata_are_scoped_to_each_rail() -> None:
    from simulator.battery.enums import MetricOperation, Rail
    from simulator.battery.records import DecisionBand, ResidualNumeric
    from simulator.battery.score import headline_payload_records, residual_to_plain

    experiment = F.tabulation_experiment()
    cp = replace(
        _na2o_liquid(Quantity.CP),
        reaction=State.not_applicable("not a formation quantity"),
        formation_elements=State.not_applicable("not a formation quantity"),
    )
    cp_observation = F.observation(
        "headline-cp-compilation",
        experiment.experiment_id,
        cp,
        Decimal("100"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="janaf-4th",
    )
    psat_observation = F.observation(
        "headline-psat-compilation",
        experiment.experiment_id,
        F.psat_identity("Na"),
        Decimal("101325"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="janaf-4th",
    )
    context = _context(cp_observation, psat_observation)
    cp_residual = F.residual(
        "cp::thermochemistry::internal-analytical",
        cp_observation.observation_id,
        candidate="engine-cp",
        status=ResidualStatus.MATCH,
        rail=Rail.THERMOCHEMISTRY,
        quantity=Quantity.CP,
        numeric=ResidualNumeric(
            operation=MetricOperation.ABSOLUTE,
            unit="J_per_declared_mol_basis_per_K",
            value=Decimal("1"),
            decision_band=DecisionBand(
                Decimal("2"),
                "J_per_declared_mol_basis_per_K",
                "derived_scatter: source-only sigma=1.4826×MAD; n_sources=10; mad=1",
            ),
        ),
    )
    psat_residual = F.residual(
        "psat::vapour::internal-analytical",
        psat_observation.observation_id,
        candidate="engine-psat",
        status=ResidualStatus.MATCH,
        rail=Rail.VAPOUR,
        quantity=Quantity.P_SAT,
        numeric=ResidualNumeric(
            operation=MetricOperation.ABSOLUTE,
            unit="Pa",
            value=Decimal("1"),
            decision_band=DecisionBand(
                Decimal("2"), "Pa", "derived_scatter: source-only sigma=1.4826×MAD; n_sources=10; mad=1"
            ),
        ),
    )
    residuals = (cp_residual, psat_residual)
    headlines = headline_rows(
        residuals,
        context=context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        tier="compilation",
    )
    by_rail = {
        row["rail"]: {stratum["quantity"] for stratum in row["decision_strata"]}
        for row in headlines
        if row["engine"] == Engine.INTERNAL_ANALYTICAL.value
    }
    assert by_rail[Rail.THERMOCHEMISTRY.value] == {Quantity.CP.value}
    assert by_rail[Rail.VAPOUR.value] == {Quantity.P_SAT.value}

    payload_rows = [residual_to_plain(residual) for residual in residuals]
    payload_headlines = headline_payload_records(
        payload_rows,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        observations=context.observations,
        origins=context.origins,
    )
    payload_by_rail = {
        row["rail"]: {stratum["quantity"] for stratum in row["decision_strata"]}
        for row in payload_headlines
        if row["engine"] == Engine.INTERNAL_ANALYTICAL.value
        and row["tier"] == "compilation"
    }
    assert payload_by_rail[Rail.THERMOCHEMISTRY.value] == {Quantity.CP.value}
    assert payload_by_rail[Rail.VAPOUR.value] == {Quantity.P_SAT.value}


def test_non_positive_temperature_is_a_refusal_not_an_exception() -> None:
    identity = replace(_na2o_liquid(), temperature_K=State.of(Decimal("0")))
    attempt = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation("na2o-0", "exp-1", identity, _PRINTED_DFG),
    )
    assert attempt.value is None
    assert attempt.refusal_detail["reason"] == "temperature-not-positive"


def test_ellingham_does_not_emit_zero_for_cp_or_uncovered_formula() -> None:
    cp = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation("na2o-cp", "exp-1", _na2o_liquid(Quantity.CP), Decimal("104.6")),
    )
    assert cp.value is None
    assert cp.refusal_detail["reason"] == "ellingham-emits-reaction-dg-only"
    argon = replace(
        _na2o_liquid(),
        species=Species("Ar", Phase.G),
    )
    missing = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation("ar", "exp-1", argon, Decimal("0")),
    )
    assert missing.value is None
    assert missing.value != Decimal("0")
    assert missing.refusal_detail["reason"] == "engine-thermo-does-not-emit"


def test_melt_engines_refuse_apparent_gibbs_as_delta_fg() -> None:
    attempt = predict_thermo_attempt(
        Engine.MAGEMIN,
        F.observation("na2o", "exp-1", _na2o_liquid(), _PRINTED_DFG),
    )
    assert attempt.value is None
    assert attempt.refusal_detail["reason"] == "apparent-gibbs-is-not-delta-fG"
    vaporock = predict_thermo_attempt(
        Engine.VAPOROCK,
        F.observation("na2o", "exp-1", _na2o_liquid(), _PRINTED_DFG),
    )
    assert vaporock.value is None
    assert vaporock.refusal_detail["reason"] == "engine-thermo-does-not-emit"


def test_pure_phase_enthalpy_increment_uses_injected_accessor() -> None:
    identity = F.oxide_identity(
        "MgO",
        Phase.CR,
        T_K=Decimal("1000"),
        per=PerBasis.MOL_SPECIES,
        metal_formula="Mg",
        polymorph=Polymorph.PERICLASE.value,
    )
    identity = replace(
        identity,
        quantity=Quantity.H_MINUS_H298,
        subtype=State.of("H(T)-H(298.15 K)"),
    )

    class _Props:
        def __init__(self, enthalpy):
            self.formula = "MgO"
            self.H_J_mol = enthalpy
            self.Cp_J_K_mol = 40.0
            self.S_J_K_mol = 30.0
            self.absences = ()

    calls = []

    def pure_phase(_engine, _symbol, temperature_K, _pressure_bar):
        calls.append(temperature_K)
        if abs(temperature_K - 298.15) < 1e-6:
            return _Props(1000.0)
        return _Props(5000.0)

    attempt = predict_thermo_attempt(
        Engine.MAGEMIN,
        F.observation("mgo", "exp-1", identity, Decimal("4")),
        pure_phase=pure_phase,
    )
    assert attempt.value == Decimal("4")
    assert attempt.unit == "kJ_per_declared_mol_basis"
    assert attempt.refusal_reason is None
    assert calls == [1000.0, 298.15]

    calls.clear()
    refused = predict_thermo_attempt(
        Engine.MAGEMIN,
        F.observation("mgo", "exp-1", identity, Decimal("4")),
        invoke_pure_phase=False,
        pure_phase=pure_phase,
    )
    assert refused.refusal_detail["reason"] == "pure-phase-call-required"
    assert calls == []


def test_unrequested_phase_nan_reaches_the_scored_residual(monkeypatch) -> None:
    """The ignored-token sentence is a scoring notice, including the anchor."""
    from simulator.battery import compilation_tier

    diagnostic = (
        "ignored non-finite MAGEMin gbase value in an unrequested phase: "
        "phase bi, field tbi, raw token 'nan'"
    )
    anchor_diagnostic = (
        "ignored non-finite MAGEMin gbase value in an unrequested phase: "
        "phase bi, field eas, raw token 'nan'"
    )
    stencil = (
        "S/Cp/H are central differences of the pure-endmember gbase "
        "(delta=10 K)"
    )

    class _Props:
        def __init__(self, enthalpy, warnings):
            self.formula = "MgO"
            self.H_J_mol = enthalpy
            self.Cp_J_K_mol = 40.0
            self.S_J_K_mol = 30.0
            self.absences = ()
            self.warnings = warnings

    def pure_phase(_engine, _symbol, temperature_K, _pressure_bar):
        if abs(temperature_K - 298.15) < 1e-6:
            return _Props(1000.0, (anchor_diagnostic, stencil))
        return _Props(5000.0, (diagnostic, stencil))

    monkeypatch.setattr(compilation_tier, "default_pure_phase", pure_phase)

    cp_identity = _pure_phase_identity()
    cp_observation = F.observation(
        "mgo-cp-unrequested-nan",
        "exp-1",
        cp_identity,
        Decimal("40"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    cp_attempt = predict_thermo_attempt(Engine.MAGEMIN, cp_observation)
    assert cp_attempt.value is not None
    assert [notice.reason for notice in cp_attempt.notices] == [diagnostic]
    assert cp_attempt.notices[0].kind is NoticeKind.UNREQUESTED_PHASE_NONFINITE
    assert flagged_strata(cp_attempt.notices) == ()
    cp_residual, _ = compile_residual(
        cp_observation,
        Engine.MAGEMIN,
        context=_context(cp_observation),
        comparison_ids=set(),
    )
    assert cp_residual.refusal is None
    assert cp_residual.numeric is not None
    assert any(
        notice.kind is NoticeKind.UNREQUESTED_PHASE_NONFINITE
        and notice.reason == diagnostic
        for notice in cp_residual.notices
    )
    assert all(stencil not in notice.reason for notice in cp_residual.notices)

    enthalpy_identity = replace(
        _pure_phase_identity(Quantity.H_MINUS_H298),
        subtype=State.of("H(T)-H(298.15 K)"),
    )
    enthalpy_observation = F.observation(
        "mgo-h-unrequested-nan",
        "exp-1",
        enthalpy_identity,
        Decimal("4"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    enthalpy_attempt = predict_thermo_attempt(Engine.MAGEMIN, enthalpy_observation)
    assert enthalpy_attempt.value is not None
    assert [notice.reason for notice in enthalpy_attempt.notices] == [
        diagnostic,
        anchor_diagnostic,
    ]
    enthalpy_residual, _ = compile_residual(
        enthalpy_observation,
        Engine.MAGEMIN,
        context=_context(enthalpy_observation),
        comparison_ids=set(),
    )
    assert enthalpy_residual.refusal is None
    assert enthalpy_residual.numeric is not None
    reasons = [
        notice.reason
        for notice in enthalpy_residual.notices
        if notice.kind is NoticeKind.UNREQUESTED_PHASE_NONFINITE
    ]
    assert reasons == [diagnostic, anchor_diagnostic]


def test_thermoengine_import_failure_is_typed_in_score_and_census(monkeypatch) -> None:
    from simulator.battery import compilation_tier

    identity = _pure_phase_identity()
    observation = F.observation(
        "mgo-cp-import-failure",
        "exp-1",
        identity,
        Decimal("40"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )

    def fail_thermoengine_import(*_args, **_kwargs):
        raise ImportError("No module named 'thermoengine'")

    monkeypatch.setattr(
        compilation_tier, "default_pure_phase", fail_thermoengine_import
    )
    residual, _ = compile_residual(
        observation,
        Engine.THERMOENGINE,
        context=_context(observation),
        comparison_ids=set(),
    )
    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.ATTEMPTED_UNAVAILABLE
    assert residual.refusal.detail["reason"] == "pure-phase-unavailable"

    census = compilation_tier.compilation_tier_census(
        _context(observation),
        engines=(Engine.THERMOENGINE,),
        invoke_pure_phase=True,
        audit_compile_residual=False,
    )
    row = next(row for row in census["rows"] if row["quantity"] == Quantity.CP.value)
    assert row["numeric"] == 0
    assert row["refused"]["attempted_unavailable:pure-phase-unavailable"] == 1


def test_compilation_census_calls_only_resolved_pure_phases(monkeypatch) -> None:
    from simulator.battery.compilation_tier import compilation_tier_census

    identity = _pure_phase_identity()
    crystal = F.observation(
        "mgo-cp",
        "exp-1",
        identity,
        Decimal("40"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    liquid = F.observation(
        "na2o-cp",
        "exp-1",
        _pure_standard_identity(_na2o_liquid(Quantity.CP), Quantity.CP),
        Decimal("80"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    calls = []

    class _Props:
        formula = "MgO"
        Cp_J_K_mol = 40.0
        H_J_mol = 0.0
        S_J_K_mol = 30.0
        absences = ()

    def pure_phase(engine, symbol, temperature_K, pressure_bar):
        calls.append((engine, symbol, temperature_K, pressure_bar))
        return _Props()

    monkeypatch.setattr(
        "simulator.battery.compilation_tier.default_pure_phase", pure_phase
    )
    result = compilation_tier_census(
        _context(crystal, liquid),
        engines=(Engine.MAGEMIN,),
        invoke_pure_phase=True,
        audit_compile_residual=False,
    )

    assert len(calls) == 1
    assert calls[0][0] is Engine.MAGEMIN
    row = next(row for row in result["rows"] if row["quantity"] == Quantity.CP.value)
    assert row["numeric"] == 1
    assert row["refused"]["unsupported:pure-phase-is-crystal-only"] == 1


def test_compilation_census_does_not_call_pure_phase_by_default(monkeypatch) -> None:
    from simulator.battery import compilation_tier

    observation = F.observation(
        "mgo-cp-default-census",
        "exp-1",
        _pure_phase_identity(),
        Decimal("40"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    calls = []

    class _Props:
        formula = "MgO"
        Cp_J_K_mol = 40.0
        H_J_mol = 0.0
        S_J_K_mol = 30.0
        absences = ()

    def pure_phase(engine, symbol, temperature_K, pressure_bar):
        calls.append((engine, symbol, temperature_K, pressure_bar))
        return _Props()

    monkeypatch.setattr(compilation_tier, "default_pure_phase", pure_phase)
    result = compilation_tier.compilation_tier_census(
        _context(observation),
        engines=(Engine.MAGEMIN,),
        audit_compile_residual=False,
    )
    row = next(row for row in result["rows"] if row["quantity"] == Quantity.CP.value)

    assert calls == []
    assert row["numeric"] == 0
    assert row["refused"]["not_probed:pure-phase-call-required"] == 1


def test_compilation_census_requires_identity_equal_before_pure_phase(monkeypatch) -> None:
    from simulator.battery import compilation_tier
    from simulator.battery.enums import IdentityEqualKind
    from simulator.battery.identity import identity_equal

    identity = _pure_phase_identity(polymorph=None)
    assert identity_equal(identity, identity).kind is IdentityEqualKind.IDENTITY_UNKNOWN
    observation = F.observation(
        "mgo-cp-unknown-polymorph",
        "exp-1",
        identity,
        Decimal("40"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    calls = []

    class _Props:
        formula = "MgO"
        Cp_J_K_mol = 40.0
        H_J_mol = 0.0
        S_J_K_mol = 30.0
        absences = ()

    def pure_phase(engine, symbol, temperature_K, pressure_bar):
        calls.append((engine, symbol, temperature_K, pressure_bar))
        return _Props()

    monkeypatch.setattr(compilation_tier, "default_pure_phase", pure_phase)
    for engine in (Engine.THERMOENGINE, Engine.MAGEMIN):
        resolved = compilation_tier._resolve_symbol(engine, identity)
        symbol = resolved.symbol if hasattr(resolved, "symbol") else resolved[0]
        assert symbol is not None
        result = compilation_tier.compilation_tier_census(
            _context(observation),
            engines=(engine,),
            invoke_pure_phase=True,
            audit_compile_residual=False,
        )
        row = next(
            row for row in result["rows"] if row["quantity"] == Quantity.CP.value
        )
        assert row["numeric"] == 0
        assert row["refused"]["identity_unknown:identity_equal"] == 1
    assert calls == []


def test_vaporock_gas_shomate_values_are_janaf_fidelity_checks() -> None:
    import hashlib
    from pathlib import Path

    import pytest

    _require_registered_vaporock()

    expected = {
        Quantity.CP: (Decimal("20.787"), Decimal("0.01")),
        Quantity.S: (Decimal("189.284"), Decimal("0.3")),
        Quantity.H_MINUS_H298: (Decimal("18.746"), Decimal("0.001")),
    }
    attempts = {}
    for quantity, (printed, tolerance) in expected.items():
        attempt = predict_thermo_attempt(
            Engine.VAPOROCK,
            _same_table_gas(
                f"kgas-{quantity.value}",
                "K",
                quantity,
                Decimal("1200"),
                printed,
            ),
        )
        assert attempt.refusal_reason is None
        assert attempt.value is not None
        assert attempt.coefficient_sources is None
        assert abs(attempt.value - printed) < tolerance
        assert "implementation-fidelity" in attempt.call_evidence
        attempts[quantity] = attempt

    evidence = attempts[Quantity.CP].call_evidence
    fields = dict(
        item.split("=", 1)
        for item in evidence.split(":")
        if "=" in item
    )
    table_path = Path(fields["janaf_csv_path"])
    assert table_path.is_file()
    table_sha256 = hashlib.sha256(table_path.read_bytes()).hexdigest()
    assert fields["janaf_csv_sha256"] == table_sha256
    assert len(fields["vaporock_git_sha"]) == 40
    assert fields["vaporock_git_dirty"] in {"true", "false"}
    assert all(
        all(f"{name}=" in attempt.call_evidence for name in fields)
        for attempt in attempts.values()
    )

    assert attempts[Quantity.CP].unit == "J_per_declared_mol_basis_per_K"
    assert attempts[Quantity.S].unit == "J_per_declared_mol_basis_per_K"
    assert attempts[Quantity.H_MINUS_H298].unit == "kJ_per_declared_mol_basis"

    reference = _same_table_gas(
        "kgas-cp-janaf",
        "K",
        Quantity.CP,
        Decimal("1200"),
        Decimal("20.787"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    residual, candidate = compile_residual(
        reference,
        Engine.VAPOROCK,
        context=_context(reference),
        comparison_ids=set(),
    )
    assert candidate is not None
    assert residual.source_relation is SourceRelation.SAME_INPUT
    from simulator.battery.compilation_tier import _prediction_from_attempt

    tier_prediction = _prediction_from_attempt(
        Engine.VAPOROCK, reference, attempts[Quantity.CP]
    )
    tier_residual, tier_candidate = compile_residual(
        reference,
        Engine.VAPOROCK,
        context=_context(reference),
        comparison_ids=set(),
        predict=lambda _engine, _observation, **_kwargs: tier_prediction,
    )
    assert tier_candidate is not None
    assert candidate.engine.coefficient_sources == tier_candidate.engine.coefficient_sources
    assert tier_candidate.engine.coefficient_sources == ("janaf-4th",)
    assert tier_residual.source_relation is residual.source_relation
    assert tier_residual.notices == residual.notices
    assert all(
        f"{name}=" in residual.execution.call_evidence for name in fields
    )
    assert any(
        notice.kind is NoticeKind.DERIVATION_USES_COMPILATION
        for notice in residual.notices
    )
    assert "implementation-fidelity" in residual.execution.call_evidence
    assert decision_band_for(Quantity.CP, SourceRelation.SAME_INPUT) is None


# Exact outputs of the base in-band resolver. K at 1800 K is the join:
# T == T_max of the lower segment, so that segment owns it. K at 6000 K
# and Fe at 4000 K are the upper segment's certified interior or end.
_VAPOROCK_IN_BAND_PIN = (
    (
        "K",
        Decimal("1200"),
        {
            Quantity.CP: Decimal("20.78466702488889"),
            Quantity.S: Decimal("189.01928920321794"),
            Quantity.H_MINUS_H298: Decimal("18.746192578133332"),
        },
    ),
    (
        "K",
        Decimal("1800"),
        {
            Quantity.CP: Decimal("20.864585592395063"),
            Quantity.S: Decimal("197.45608706041142"),
            Quantity.H_MINUS_H298: Decimal("31.232321333688887"),
        },
    ),
    (
        "K",
        Decimal("6000"),
        {
            Quantity.CP: Decimal("45.086233055555525"),
            Quantity.S: Decimal("230.09770134488363"),
            Quantity.H_MINUS_H298: Decimal("155.28008366666666"),
        },
    ),
    (
        "Fe",
        Decimal("4000"),
        {
            Quantity.CP: Decimal("29.672713874999996"),
            Quantity.S: Decimal("243.52268739094387"),
            Quantity.H_MINUS_H298: Decimal("91.8760058333333"),
        },
    ),
)


def test_vaporock_gas_in_band_outputs_are_pinned() -> None:
    """In-band Shomate Cp, S, and H−H298 stay on these exact values.

    The numbers are the base resolver's outputs for the containing
    JANAF row, not a re-fit. These rows verify as subtract-H, so the
    enthalpy convention leaves them bit-identical. The locator is that
    species' gas table; the basis gate runs before the in-band return.
    A later out-of-band change must leave them bit-identical, still
    BRIDGE, and still without a notice.
    """

    import pytest

    _require_registered_vaporock()

    for formula, temperature, expected in _VAPOROCK_IN_BAND_PIN:
        for quantity, pinned in expected.items():
            attempt = predict_thermo_attempt(
                Engine.VAPOROCK,
                _same_table_gas(
                    f"pin-{formula}-{quantity.value}-{temperature}",
                    formula,
                    quantity,
                    temperature,
                    pinned,
                ),
            )
            assert attempt.refusal_reason is None
            assert attempt.value == pinned
            assert attempt.authority is Authority.BRIDGE
            assert attempt.notices == ()


def _printed_janaf_node(table_id: str, temperature: Decimal, column: str) -> Decimal:
    from simulator.reference_data.janaf import TABLES_DIR, load_table_document

    document = load_table_document(TABLES_DIR / f"{table_id}.yaml")
    for row in document["table"]["values"]:
        if Decimal(str(row["temperature"]["as_published"])) == temperature:
            return Decimal(str(row[column]["as_published"]))
    raise AssertionError(f"{table_id} has no {column} node at {temperature} K")


def _printed_janaf_bracket(
    table_id: str, temperature: Decimal, column: str
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    from simulator.reference_data.janaf import TABLES_DIR, load_table_document

    document = load_table_document(TABLES_DIR / f"{table_id}.yaml")
    points = []
    for row in document["table"]["values"]:
        cell = row[column]
        token = cell.get("as_published")
        if token in (None, ""):
            continue
        points.append(
            (
                Decimal(str(row["temperature"]["as_published"])),
                Decimal(str(token)),
            )
        )
    points.sort()
    for (left_T, left_y), (right_T, right_y) in zip(points, points[1:]):
        if left_T <= temperature <= right_T:
            return left_T, left_y, right_T, right_y
    raise AssertionError(f"{table_id} {column} does not bracket {temperature} K")


def test_janaf_tabulated_gas_thermo_matches_printed_nodes() -> None:
    """Tabulated nodes are exact. An interior point is the printed chord.

    Cr, CaO, Na2, and MgO are the rows whose Shomate continuation is
    physically invalid. 1050 K sits between CaO's printed 1000 K and
    1100 K nodes. 6500 K is past every gas table's last node. O2's
    neutral table is the reference-phase gas O-029, not a phase-g row.
    Carbon's reference table stays crystal, so the gas id is C-003.
    """

    import pytest

    from simulator.battery.generators.janaf import (
        _janaf_gas_table_ids,
        janaf_tabulated_gas_thermo,
    )

    nodes = (
        ("Cr", Decimal("500"), "Cr-005"),
        ("CaO", Decimal("1000"), "Ca-030"),
        ("Na2", Decimal("500"), "Na-011"),
        ("MgO", Decimal("100"), "Mg-011"),
    )
    for formula, temperature, table_id in nodes:
        sample = janaf_tabulated_gas_thermo(formula, temperature)
        assert sample.table_id == table_id
        assert sample.bracket_width_K == 0
        assert sample.low_K == 0
        assert sample.high_K == Decimal("6000")
        assert sample.heat_capacity == _printed_janaf_node(
            table_id, temperature, "heat_capacity"
        )
        assert sample.entropy == _printed_janaf_node(table_id, temperature, "entropy")
        assert sample.enthalpy_increment == _printed_janaf_node(
            table_id, temperature, "enthalpy_increment"
        )
        assert sample.heat_capacity > 0
        assert sample.entropy > 0
        assert sample.enthalpy_increment.is_finite()

    interior_T = Decimal("1050")
    interior = janaf_tabulated_gas_thermo("CaO", interior_T)
    left_T, left_y, right_T, right_y = _printed_janaf_bracket(
        "Ca-030", interior_T, "heat_capacity"
    )
    chord = left_y + (right_y - left_y) * (interior_T - left_T) / (right_T - left_T)
    assert left_T < interior_T < right_T
    assert interior.bracket_width_K == right_T - left_T
    assert interior.heat_capacity == chord
    assert abs(interior.heat_capacity - left_y) <= abs(right_y - left_y)

    zero = janaf_tabulated_gas_thermo("Cr", Decimal("0"))
    assert zero.heat_capacity == 0
    assert zero.entropy == 0

    oxygen = janaf_tabulated_gas_thermo("O2", Decimal("500"))
    assert oxygen.table_id == "O-029"
    assert oxygen.bracket_width_K == 0
    assert oxygen.heat_capacity == Decimal("31.091")
    assert oxygen.entropy == Decimal("220.693")
    assert oxygen.enthalpy_increment == Decimal("6.084")
    assert oxygen.heat_capacity == _printed_janaf_node(
        "O-029", Decimal("500"), "heat_capacity"
    )
    assert oxygen.entropy == _printed_janaf_node("O-029", Decimal("500"), "entropy")
    assert oxygen.enthalpy_increment == _printed_janaf_node(
        "O-029", Decimal("500"), "enthalpy_increment"
    )

    gas_ids = _janaf_gas_table_ids()
    assert gas_ids["O2"] == ("O-029",)
    assert gas_ids["C"] == ("C-003",)

    with pytest.raises(ValueError, match="outside the JANAF table range"):
        janaf_tabulated_gas_thermo("Cr", Decimal("6500"))
    with pytest.raises(ValueError, match="no JANAF gas table"):
        janaf_tabulated_gas_thermo("NiO", Decimal("500"))
    with pytest.raises(ValueError, match="ambiguous JANAF gas tables"):
        janaf_tabulated_gas_thermo("HONO", Decimal("500"))


def test_vaporock_gas_census_preserves_same_input_relation(monkeypatch) -> None:
    import pytest

    _require_registered_vaporock()

    from simulator.battery import score as score_module
    from simulator.battery.compilation_tier import compilation_tier_census

    reference = _same_table_gas(
        "kgas-cp-janaf",
        "K",
        Quantity.CP,
        Decimal("1200"),
        Decimal("20.787"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    residuals = []
    compile_with_lineage = score_module._compile_residual_with_lineage

    def capture_residual(*args, **kwargs):
        result = compile_with_lineage(*args, **kwargs)
        residuals.append(result[0])
        return result

    monkeypatch.setattr(
        score_module, "_compile_residual_with_lineage", capture_residual
    )
    census = compilation_tier_census(
        _context(reference),
        engines=(Engine.VAPOROCK,),
        audit_compile_residual=False,
    )

    row = next(
        row for row in census["rows"]
        if row["quantity"] == Quantity.CP.value
    )
    assert row["reachable"] == 1
    assert row["numeric"] == 1
    assert any(
        stratum["relation"] == SourceRelation.SAME_INPUT.value
        for stratum in row["decision_strata"]
    )
    assert row["refused"] == {}
    census_residuals = [
        residual
        for residual in residuals
        if residual.reference == reference.observation_id
    ]
    assert len(census_residuals) == 1
    assert census_residuals[0].source_relation is SourceRelation.SAME_INPUT


def test_vaporock_gas_census_score_bytes_match_compile_with_memo_modes(
    monkeypatch,
) -> None:
    import pytest

    _require_registered_vaporock()

    from simulator.battery import score as score_module

    reference = _same_table_gas(
        "kgas-cp-janaf-parity",
        "K",
        Quantity.CP,
        Decimal("1200"),
        Decimal("20.787"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    context = _context(reference)
    builtin_predict = score_module._score_predict_with_engine

    def census_fixture_predict(engine, observation, **kwargs):
        if engine is Engine.VAPOROCK:
            return builtin_predict(engine, observation, **kwargs)
        return score_module.EnginePrediction(
            engine=engine,
            channel=score_module.ENGINE_CHANNELS[engine],
            execution=score_module.Execution(
                state=score_module.ExecutionState.UNSUPPORTED
            ),
            coefficient_sources=score_module.ENGINE_COEFFICIENT_SOURCES[engine],
            lineage_complete=False,
            refusal_reason=score_module.RefusalReason.UNSUPPORTED,
            refusal_detail={
                "reason": "quantity_not_predicted",
                "quantity": Quantity.CP.value,
            },
            identity=observation.identity,
        )

    with monkeypatch.context() as memo_patch:
        memo_patch.setattr(
            score_module,
            "_score_predict_with_engine",
            census_fixture_predict,
        )
        memo_enabled_bytes = _assert_vaporock_census_fixture_parity(
            score_module,
            context,
            reference,
            census_fixture_predict,
            memo_enabled=True,
        )
    memo_disabled_bytes = _assert_vaporock_census_fixture_parity(
        score_module,
        context,
        reference,
        census_fixture_predict,
        memo_enabled=False,
    )
    assert memo_enabled_bytes == memo_disabled_bytes


def _assert_vaporock_census_fixture_parity(
    score_module,
    context,
    reference,
    fixture_predict,
    *,
    memo_enabled: bool,
) -> dict[Engine, bytes]:
    residual_bytes_by_engine = {}
    # Match the decision-band inputs that score_store derives for this point.
    ratchet_entries, _, _ = score_module._read_decision_band_ratchet(context.root)
    source_bands, _, source_band_reasons = score_module._source_band_catalog(
        context, ratchet_entries
    )
    group_key = score_module._source_alignment_group_key(
        reference, tier="compilation"
    )
    assert group_key is not None
    group_token = score_module._group_token(group_key)
    derived_band = source_bands.get(group_token)
    derived_band_reason = source_band_reasons.get(group_token)
    from simulator.battery.compilation_tier import _compilation_engines_for_pair

    routed_engines = _compilation_engines_for_pair(
        score_module.SCORE_ENGINE_SET,
        reference.identity,
    )
    for engine in routed_engines:
        predict = None if memo_enabled else fixture_predict
        scored, candidates = score_module.score_store(
            context,
            engines=(engine,),
            include_diagnostics=True,
            predict=predict,
        )
        assert scored, f"{engine.value} memo={memo_enabled} scored no rows"
        scored_for_reference = [
            row for row in scored if row.reference == reference.observation_id
        ]
        assert scored_for_reference, f"{engine.value} missed the gas reference"
        scored_residual = scored_for_reference[0]
        scored_candidate = candidates.get(scored_residual.candidate or "")
        compiled_residual, compiled_candidate = score_module.compile_residual(
            reference,
            engine,
            context=context,
            comparison_ids={reference.observation_id},
            predict=predict,
            derived_band=derived_band,
            derived_band_reason=derived_band_reason,
        )
        scored_bytes = score_module.dumps_residual_line(
            scored_residual, scored_candidate
        ).encode("utf-8")
        compiled_bytes = score_module.dumps_residual_line(
            compiled_residual, compiled_candidate
        ).encode("utf-8")
        assert scored_bytes == compiled_bytes, f"{engine.value} memo={memo_enabled}"
        if engine is Engine.VAPOROCK:
            assert scored_residual.source_relation is SourceRelation.SAME_INPUT
            assert compiled_residual.source_relation is SourceRelation.SAME_INPUT
        residual_bytes_by_engine[engine] = scored_bytes
    return residual_bytes_by_engine


def test_vaporock_gas_refuses_missing_and_charged_species() -> None:
    import pytest

    _require_registered_vaporock()

    identity = _gas_thermo()
    charged = replace(
        identity,
        species=replace(identity.species, charge=State.of(Decimal("1"))),
    )
    charged_attempt = predict_thermo_attempt(
        Engine.VAPOROCK,
        F.observation("k-plus-gas", "exp-1", charged, Decimal("0")),
    )
    assert charged_attempt.value is None
    assert charged_attempt.refusal_reason is RefusalReason.OUTSIDE_SUPPORTED_SPECIES
    assert charged_attempt.refusal_detail["reason"] == "vaporock-charged-species-not-in-janaf-table"

    missing = predict_thermo_attempt(
        Engine.VAPOROCK,
        F.observation("krypton", "exp-1", _gas_thermo("Kr"), Decimal("0")),
    )
    assert missing.value is None
    assert missing.refusal_reason is RefusalReason.OUTSIDE_SUPPORTED_SPECIES
    assert missing.refusal_detail["reason"] == "vaporock-species-not-in-janaf-table"


_OUTSIDE_SHOMATE_TABLE_CASES = (
    ("Cr", Decimal("500"), "Cr-005"),
    ("CaO", Decimal("1000"), "Ca-030"),
    ("Na2", Decimal("500"), "Na-011"),
    ("MgO", Decimal("100"), "Mg-011"),
    ("K", Decimal("1000"), "K-005"),
    ("Fe", Decimal("2200"), "Fe-008"),
    ("O2", Decimal("500"), "O-029"),
)


def test_vaporock_gas_outside_shomate_uses_janaf_table() -> None:
    """Outside the Shomate row, the attempt returns the printed gas-table node.

    Cr 500 K, CaO 1000 K, Na2 500 K, and MgO 100 K are the continuations
    that go non-positive on the polynomial. K 1000 K is 39.54 K below its
    first Shomate row. Fe 2200 K is the lunar shape, below its only row.
    O2 at 500 K is below its first coefficient row and on O-029, the
    reference-phase gas table. Each temperature is a printed JANAF node,
    so the interpolation remainder is 0.
    """

    import pytest

    _require_registered_vaporock()

    from simulator.battery.compilation_tier import _JANAF_TABLE_NOTICE
    from simulator.battery.records import Locator

    columns = {
        Quantity.CP: "heat_capacity",
        Quantity.S: "entropy",
        Quantity.H_MINUS_H298: "enthalpy_increment",
    }
    for formula, temperature, table_id in _OUTSIDE_SHOMATE_TABLE_CASES:
        for quantity, column in columns.items():
            printed = _printed_janaf_node(table_id, temperature, column)
            observation = replace(
                F.observation(
                    f"table-{formula}-{quantity.value}-{temperature}",
                    "exp-1",
                    _gas_thermo(formula, quantity, temperature),
                    printed,
                    source_id="nist-janaf-4th",
                ),
                locator=Locator(table=table_id, record=table_id),
            )
            attempt = predict_thermo_attempt(Engine.VAPOROCK, observation)
            assert attempt.refusal_reason is None
            assert attempt.value == printed
            assert attempt.authority is Authority.BRIDGE
            assert attempt.authority is not Authority.EXTRAPOLATED
            assert len(attempt.notices) == 1
            notice = attempt.notices[0]
            assert notice.kind is NoticeKind.DERIVATION_USES_COMPILATION
            assert notice.authority is Authority.BRIDGE
            assert notice.reason == f"{_JANAF_TABLE_NOTICE}; table_id={table_id}"
            assert notice.band == "[0, 6000] K"
            assert f"janaf_table_id={table_id}" in attempt.call_evidence


def test_vaporock_gas_outside_janaf_table_stays_refused() -> None:
    """Past the tabulated gas table, the refusal is the base token.

    K at 6500 K is above its Shomate end and above K-005. No continuation
    and no clamp.
    """

    import pytest

    _require_registered_vaporock()

    for quantity in (Quantity.CP, Quantity.S, Quantity.H_MINUS_H298):
        outside = predict_thermo_attempt(
            Engine.VAPOROCK,
            _same_table_gas(
                f"potassium-above-table-{quantity.value}",
                "K",
                quantity,
                Decimal("6500"),
                Decimal("0"),
            ),
        )
        assert outside.value is None
        assert outside.refusal_reason is RefusalReason.UNSUPPORTED
        assert (
            outside.refusal_detail["reason"]
            == "vaporock-temperature-outside-janaf-row"
        )


def test_tabulated_gas_attempt_refuses_nonpositive_heat_capacity(monkeypatch) -> None:
    """Cp > 0, S > 0, and a finite H are one gate for every quantity.

    The installed positive-temperature nodes of these gas tables are
    admissible. Cr-005 at 0 K is not (Cp = 0, S = 0), and a non-positive
    temperature never reaches this path. Substitute that inadmissible
    sample at a positive temperature and require Cp, S, and H−H298 all
    to refuse with no number.
    """

    from simulator.battery.compilation_tier import _vaporock_tabulated_gas_attempt
    from simulator.battery.generators import janaf as janaf_module
    from simulator.battery.generators.janaf import JANAFTabulatedGas
    from simulator.battery.records import Locator

    def nonpositive(_formula: str, _temperature: Decimal) -> JANAFTabulatedGas:
        return JANAFTabulatedGas(
            table_id="Cr-005",
            heat_capacity=Decimal("0"),
            entropy=Decimal("0"),
            enthalpy_increment=Decimal("-6.197"),
            low_K=Decimal("0"),
            high_K=Decimal("6000"),
            bracket_width_K=Decimal("0"),
        )

    monkeypatch.setattr(janaf_module, "janaf_tabulated_gas_thermo", nonpositive)
    for quantity in (Quantity.CP, Quantity.S, Quantity.H_MINUS_H298):
        observation = replace(
            F.observation(
                f"chromium-nonpositive-{quantity.value}",
                "exp-1",
                _gas_thermo("Cr", quantity, Decimal("500")),
                Decimal("0"),
                source_id="nist-janaf-4th",
            ),
            locator=Locator(table="Cr-005", record="Cr-005"),
        )
        attempt = _vaporock_tabulated_gas_attempt(
            "Cr",
            quantity,
            Decimal("500"),
            observation=observation,
            origin="chromium-nonpositive",
            species_name="Cr(g)",
            call_evidence="test",
        )
        assert attempt.value is None
        assert attempt.refusal_reason is RefusalReason.METRIC_DOMAIN
        assert (
            attempt.refusal_detail["reason"]
            == "vaporock-gas-thermo-not-admissible"
        )


def test_vaporock_gas_table_refuses_a_different_reference_basis() -> None:
    """H−H298 keeps the enthalpy zero. S and Cp do not.

    Mg-001 at 1366.104 K is the reference-state gas: published H−H298 is
    169.298, which includes vaporization. Mg-005 at that node is 22.198.
    That enthalpy still refuses. B1452 magnesium S at 1361 K declares
    100000 Pa, so S answers the gas table even though the elemental zero is
    the crystal.
    B1452 SiO has no elemental ideal-gas enthalpy reference; Cp and S
    still answer O-012, and H−H298 refuses. B1259 oxygen H−H298 and B1452
    oxygen S use the printed O-029 nodes. B1259 oxygen reference-state S
    at 298.15 K also scores against O-029.
    """

    import pytest

    _require_registered_vaporock()

    from simulator.battery.generators.janaf import janaf_tabulated_gas_thermo
    from simulator.battery.generators.usgs_b1259 import (
        STANDARD_PRESSURE_PA as b1259_pressure,
    )
    from simulator.battery.generators.usgs_b1452 import (
        STANDARD_PRESSURE_PA as b1452_pressure,
        reference_enthalpy_zero_is_ideal_gas as b1452_ideal_gas,
    )
    from simulator.battery.records import Locator

    magnesium = replace(
        F.observation(
            "mg-001-enthalpy-at-boiling",
            "exp-1",
            _gas_thermo("Mg", Quantity.H_MINUS_H298, Decimal("1366.104")),
            Decimal("169.298"),
            source_id="nist-janaf-4th",
        ),
        locator=Locator(table="Mg-001", record="Mg-001"),
    )
    attempt = predict_thermo_attempt(Engine.VAPOROCK, magnesium)
    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.IDENTITY_MISMATCH
    assert attempt.refusal_detail["reason"] == "tabulated_table_basis_mismatch"
    assert attempt.refusal_detail["observation_table"] == "Mg-001"
    assert attempt.refusal_detail["gas_table"] == "Mg-005"
    assert attempt.refusal_detail["gas_phase"] == Phase.G.value

    assert b1452_ideal_gas("Mg") is False
    near_boiling = replace(
        F.observation(
            "b1452-magnesium-near-boiling-entropy",
            "exp-1",
            replace(
                _gas_thermo("Mg", Quantity.S, Decimal("1361")),
                standard_pressure_Pa=State.of(b1452_pressure),
            ),
            Decimal("180.2"),
            source_id="robie-hemingway-fisher-1978-usgs-b1452",
        ),
        locator=Locator(table="b1452-magnesium", record="b1452-magnesium"),
    )
    near_boiling_attempt = predict_thermo_attempt(Engine.VAPOROCK, near_boiling)
    magnesium_table = janaf_tabulated_gas_thermo("Mg", Decimal("1361"))
    assert near_boiling_attempt.refusal_reason is None
    assert near_boiling_attempt.value == magnesium_table.entropy
    assert near_boiling_attempt.authority is Authority.BRIDGE
    assert len(near_boiling_attempt.notices) == 1
    assert "janaf_table_id=Mg-005" in near_boiling_attempt.call_evidence

    assert b1452_ideal_gas("SiO") is False
    for quantity, column, tolerance in (
        (Quantity.CP, "heat_capacity", Decimal("0.01")),
        (Quantity.S, "entropy", Decimal("0.001")),
    ):
        printed = _printed_janaf_node("O-012", Decimal("1500"), column)
        same_table = replace(
            F.observation(
                f"sio-012-{quantity.value}",
                "exp-1",
                _gas_thermo("SiO", quantity, Decimal("1500")),
                printed,
                source_id="nist-janaf-4th",
            ),
            locator=Locator(table="O-012", record="O-012"),
        )
        bulletin = replace(
            F.observation(
                f"b1452-sio-{quantity.value}",
                "exp-1",
                replace(
                    _gas_thermo("SiO", quantity, Decimal("1500")),
                    standard_pressure_Pa=State.of(b1452_pressure),
                ),
                printed,
                source_id="robie-hemingway-fisher-1978-usgs-b1452",
            ),
            locator=Locator(
                table="b1452-silicon-monoxide",
                record="b1452-silicon-monoxide",
            ),
        )
        same_attempt = predict_thermo_attempt(Engine.VAPOROCK, same_table)
        bulletin_attempt = predict_thermo_attempt(Engine.VAPOROCK, bulletin)
        assert same_attempt.refusal_reason is None
        assert bulletin_attempt.refusal_reason is None
        assert bulletin_attempt.value == same_attempt.value
        assert bulletin_attempt.value is not None
        assert abs(bulletin_attempt.value - printed) <= tolerance
        assert bulletin_attempt.notices == ()
    sio_enthalpy = replace(
        F.observation(
            "b1452-sio-enthalpy",
            "exp-1",
            replace(
                _gas_thermo("SiO", Quantity.H_MINUS_H298, Decimal("1500")),
                standard_pressure_Pa=State.of(b1452_pressure),
            ),
            Decimal("0"),
            source_id="robie-hemingway-fisher-1978-usgs-b1452",
        ),
        locator=Locator(
            table="b1452-silicon-monoxide",
            record="b1452-silicon-monoxide",
        ),
    )
    sio_enthalpy_attempt = predict_thermo_attempt(Engine.VAPOROCK, sio_enthalpy)
    assert sio_enthalpy_attempt.value is None
    assert sio_enthalpy_attempt.refusal_reason is RefusalReason.IDENTITY_MISMATCH
    assert (
        sio_enthalpy_attempt.refusal_detail["reason"]
        == "tabulated_table_basis_mismatch"
    )
    assert sio_enthalpy_attempt.refusal_detail["gas_table"] == "O-012"
    assert "gas_pressure_Pa" not in sio_enthalpy_attempt.refusal_detail

    oxygen_printed = _printed_janaf_node(
        "O-029", Decimal("500"), "enthalpy_increment"
    )
    # B1259's standard pressure is 1 atm. H−H298 does not depend on it.
    oxygen = replace(
        F.observation(
            "b1259-oxygen-enthalpy",
            "exp-1",
            replace(
                _gas_thermo("O2", Quantity.H_MINUS_H298, Decimal("500")),
                standard_pressure_Pa=State.of(b1259_pressure),
            ),
            oxygen_printed,
            source_id="robie-waldbaum-1968-usgs-b1259",
        ),
        locator=Locator(
            table="b1259-ht-0034-oxygen-reference-state",
            record="b1259-ht-0034-oxygen-reference-state",
        ),
    )
    oxygen_attempt = predict_thermo_attempt(Engine.VAPOROCK, oxygen)
    assert oxygen_attempt.refusal_reason is None
    assert oxygen_attempt.value == oxygen_printed
    assert oxygen_attempt.authority is Authority.BRIDGE

    oxygen_entropy = _printed_janaf_node("O-029", Decimal("298.15"), "entropy")
    # B1452's standard pressure is 1 bar, the JANAF gas-table pressure.
    b1452_oxygen = replace(
        F.observation(
            "b1452-oxygen-entropy",
            "exp-1",
            replace(
                _gas_thermo("O2", Quantity.S, Decimal("298.15")),
                standard_pressure_Pa=State.of(b1452_pressure),
            ),
            oxygen_entropy,
            source_id="robie-hemingway-fisher-1978-usgs-b1452",
        ),
        locator=Locator(table="b1452-oxygen", record="b1452-oxygen"),
    )
    b1452_attempt = predict_thermo_attempt(Engine.VAPOROCK, b1452_oxygen)
    assert b1452_attempt.refusal_reason is None
    assert b1452_attempt.value == oxygen_entropy
    assert b1452_attempt.authority is Authority.BRIDGE
    assert b1452_pressure == Decimal("100000")
    assert b1259_pressure == Decimal("101325")
    assert b1259_pressure != b1452_pressure


def test_vaporock_b1259_oxygen_298_entropy_scores_against_o029() -> None:
    """B1259 elemental O2 S scores against the same O2 gas reference."""

    import pytest

    _require_registered_vaporock()

    from pathlib import Path

    from simulator.battery.migrate import load_yaml, observation_from_plain
    from simulator.battery.records import as_decimal

    root = Path(__file__).resolve().parents[2]
    document = load_yaml(
        root
        / "data/literature/observations-v2"
        / "compilations-robie-waldbaum-1968-usgs-b1259"
        / "b1259-298k-0060-oxygen.yaml"
    )
    raw = next(
        row
        for row in document["observations"]
        if row["identity"]["quantity"]["value"] == "S"
    )
    observation = observation_from_plain(raw)
    declared = as_decimal(observation.identity.standard_pressure_Pa.value)
    assert declared == Decimal("101325")
    assert observation.value.point == Decimal("204.999264")

    attempt = predict_thermo_attempt(Engine.VAPOROCK, observation)
    assert attempt.refusal_reason is None
    assert attempt.value is not None
    assert "O-029" in attempt.call_evidence
    assert (
        attempt.value - observation.value.point
        == Decimal("0.038292840583983002276896")
    )

    printed_cp = _printed_janaf_node("O-029", Decimal("500"), "heat_capacity")
    heat_capacity = replace(
        observation,
        observation_id=f"{observation.observation_id}:cp-500",
        identity=replace(
            observation.identity,
            quantity=Quantity.CP,
            temperature_K=State.of(Decimal("500")),
        ),
        value=Value.point_of(printed_cp),
    )
    heat_attempt = predict_thermo_attempt(Engine.VAPOROCK, heat_capacity)
    assert heat_attempt.refusal_reason is None
    assert heat_attempt.value == printed_cp
    assert heat_attempt.authority is Authority.BRIDGE


def _stored_b677_observation(observation_id: str, tmp_path: Path):
    """One stored B677 series, sliced out of the observations file."""

    from simulator.battery.migrate import REPO_ROOT, load_yaml, observation_from_plain

    source = (
        REPO_ROOT
        / "data/literature/observations-v2/compilations-pankratz-1984-usbm-b677.yaml"
    )
    text = source.read_text(encoding="utf-8")
    marker = f"- observation_id: {observation_id}\n"
    start = text.index(marker)
    end = text.find("\n- observation_id:", start + len(marker))
    block = text[start:] if end < 0 else text[start:end]
    fragment = tmp_path / "stored-b677.yaml"
    fragment.write_text(block, encoding="utf-8")
    payload = load_yaml(fragment)
    assert isinstance(payload, list) and len(payload) == 1
    return observation_from_plain(payload[0])


def _b677_record(filename: str) -> dict:
    import json

    from simulator.battery.migrate import REPO_ROOT

    path = (
        REPO_ROOT
        / "data/literature/compilations/pankratz-1984-usbm-b677/records"
        / filename
    )
    document = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def _b677_printed_cell(document: dict, temperature: str, column: int) -> str:
    for row in document["source_table_rows_raw"]:
        if isinstance(row, list) and row and str(row[0]) == temperature:
            return str(row[column])
    raise AssertionError(temperature)


def _series_cell_at(observation, temperature: Decimal):
    found = [
        cell
        for cell in _iter_compilation_series_cells(observation)
        if isinstance(cell.identity.temperature_K, State)
        and cell.identity.temperature_K.is_value
        and cell.identity.temperature_K.value == temperature
    ]
    assert len(found) == 1, [cell.observation_id for cell in found]
    return found[0]


def test_b677_ideal_gas_enthalpy_scores_and_combined_phase_stays_refused(
    tmp_path: Path,
) -> None:
    """Printed ideal-gas H−H298 scores. The combined-phase table does not.

    Bulletin 677 table-0010 prints Al(g), Aluminum (ideal monatomic gas),
    H°−H°298 = 0 at 298 K and 3.516 kcal at 1000 K. The store holds
    14.710944 kJ, within 0.01 kJ of Al-005. table-0095 prints Potassium,
    K(c,1,g), with no ideal heading; its 1000 K cell is 5.657 kcal and
    the 1044 K rows jump 5.976 → 25.014 kcal. That row stays refused.
    """

    import pytest

    _require_registered_vaporock()

    from simulator.battery.compilation_tier import _tabulated_gas_basis_matches
    from simulator.battery.compilation_tier import _b677_printed_ideal_gas_h298
    from simulator.battery.generators.janaf import janaf_tabulated_gas_thermo
    from simulator.battery.migrate import REPO_ROOT, compilation_column_series_from_record

    aluminum_record = _b677_record("table-0010.json")
    b677_root = REPO_ROOT / "data/literature/compilations/pankratz-1984-usbm-b677/records"
    assert _b677_printed_ideal_gas_h298(
        str(b677_root / "table-0010.json"), "Al", "Al-005"
    ) is True
    assert _b677_printed_ideal_gas_h298(
        str(b677_root / "table-0095.json"), "K", "K-005"
    ) is False
    assert aluminum_record["name_as_published"] == "Aluminum (ideal monatomic gas)"
    assert aluminum_record["formula_heading_raw"] == "Al(g)"
    assert _b677_printed_cell(aluminum_record, "298", 3) == "0"
    assert _b677_printed_cell(aluminum_record, "1000", 3) == "3.516"
    aluminum = _stored_b677_observation(
        "pankratz-1984-usbm-b677:table-0010:H_minus_H298", tmp_path
    )
    assert aluminum.evidence.class_.value is EvidenceClass.COMPILATION_ASSESSED
    assert aluminum.identity.species.formula == "Al"
    assert aluminum.identity.species.phase.value is Phase.G
    aluminum_cell = _series_cell_at(aluminum, Decimal("1000"))
    assert (
        aluminum_cell.observation_id
        == "pankratz-1984-usbm-b677:table-0010:H_minus_H298#t1000v14.710944"
    )
    assert aluminum_cell.value.point == Decimal("14.710944")
    reader = next(
        item
        for item in compilation_column_series_from_record(aluminum_record)
        if item.quantity is Quantity.H_MINUS_H298
    )
    assert reader.value.series is not None
    assert (
        next(value for temperature, value in reader.value.series if temperature == Decimal("1000"))
        == aluminum_cell.value.point
    )
    gas_table = janaf_tabulated_gas_thermo("Al", Decimal("1000"))
    assert gas_table.table_id == "Al-005"
    assert abs(aluminum_cell.value.point - gas_table.enthalpy_increment) < Decimal("0.01")

    attempt = predict_thermo_attempt(Engine.VAPOROCK, aluminum_cell)
    assert attempt.refusal_reason is None
    assert attempt.value is not None
    assert abs(attempt.value - aluminum_cell.value.point) < Decimal("0.01")
    assert "Al-005" in attempt.call_evidence
    assert _tabulated_gas_basis_matches(aluminum_cell, "Al", "Al-005") is True

    potassium_record = _b677_record("table-0095.json")
    assert potassium_record["name_as_published"] == "Potassium"
    assert "ideal" not in potassium_record["name_as_published"].casefold()
    assert potassium_record["phase_as_published"] == "(c,1,g)"
    assert _b677_printed_cell(potassium_record, "298", 3) == "0"
    assert _b677_printed_cell(potassium_record, "1000", 3) == "5.657"
    jump = [
        str(row[3])
        for row in potassium_record["source_table_rows_raw"]
        if isinstance(row, list) and row and str(row[0]) == "1044"
    ]
    assert jump == ["5.976", "25.014"]
    potassium = _stored_b677_observation(
        "pankratz-1984-usbm-b677:table-0095:H_minus_H298", tmp_path
    )
    assert potassium.evidence.class_.value is EvidenceClass.COMPILATION_ASSESSED
    potassium_cell = _series_cell_at(potassium, Decimal("1000"))
    assert potassium_cell.value.point == Decimal("23.668888")
    refused = predict_thermo_attempt(Engine.VAPOROCK, potassium_cell)
    assert refused.value is None
    assert refused.refusal_reason is RefusalReason.IDENTITY_MISMATCH
    assert refused.refusal_detail["reason"] == "tabulated_table_basis_mismatch"
    assert _tabulated_gas_basis_matches(potassium_cell, "K", "K-005") is False


def _b1259_point(filename: str, observation_id: str):
    from pathlib import Path

    from simulator.battery.migrate import load_yaml, observation_from_plain

    root = Path(__file__).resolve().parents[2]
    document = load_yaml(
        root
        / "data/literature/observations-v2"
        / "compilations-robie-waldbaum-1968-usgs-b1259"
        / filename
    )
    raw = next(
        row
        for row in document["observations"]
        if row["observation_id"] == observation_id
    )
    return observation_from_plain(raw)


def _generated_b1259_entropy(record_id: str):
    import json

    from simulator.battery.generators import usgs_b1259

    record = json.loads(
        (usgs_b1259.RECORDS_DIR / f"{record_id}.json").read_text(
            encoding="utf-8"
        )
    )
    generated = usgs_b1259.generate_record(record)
    return [
        observation
        for observation in generated.observations
        if quantity_token(observation.identity) is Quantity.S
    ]


def test_vaporock_b1259_condensed_reference_state_entropy_refuses_phase_identity() -> None:
    from simulator.battery.generators.usgs_b1259 import (
        SOURCE_ID as b1259_source,
        STANDARD_PRESSURE_PA,
        _element_reference_species,
    )
    from simulator.battery.records import Locator

    reference = _element_reference_species("K", Decimal("1000"))
    assert reference is not None
    potassium_species, _atoms = reference
    assert potassium_species.phase.value is Phase.L
    potassium = replace(
        F.observation(
            "robie-potassium-reference-entropy-1000",
            "exp-1",
            replace(
                _gas_thermo("K", Quantity.S, Decimal("1000")),
                species=potassium_species,
                standard_pressure_Pa=State.of(STANDARD_PRESSURE_PA),
            ),
            Decimal("108.742160"),
            source_id=b1259_source,
        ),
        locator=Locator(
            table="b1259-ht-0025-potassium-reference-state",
            record="b1259-ht-0025-potassium-reference-state",
        ),
    )
    attempt = predict_thermo_attempt(Engine.VAPOROCK, potassium)
    assert attempt.value is None
    assert (
        attempt.refusal_reason
        is RefusalReason.ELEMENT_REFERENCE_STATE_PHASE_IDENTITY_MISMATCH
    )
    assert (
        attempt.refusal_detail["reason"]
        == "element-reference-state-phase-identity-mismatch"
    )


def test_vaporock_b1259_gas_reference_state_entropy_scores_above_transition() -> None:
    import pytest

    _require_registered_vaporock()

    from simulator.battery.generators.usgs_b1259 import (
        SOURCE_ID as b1259_source,
        STANDARD_PRESSURE_PA,
        _element_reference_species,
    )
    from simulator.battery.records import Locator

    reference = _element_reference_species("K", Decimal("1100"))
    assert reference is not None
    potassium_species, _atoms = reference
    assert potassium_species.phase.value is Phase.G
    potassium = replace(
        F.observation(
            "robie-potassium-reference-entropy-1100",
            "exp-1",
            replace(
                _gas_thermo("K", Quantity.S, Decimal("1100")),
                species=potassium_species,
                standard_pressure_Pa=State.of(STANDARD_PRESSURE_PA),
            ),
            Decimal("140"),
            source_id=b1259_source,
        ),
        locator=Locator(
            table="b1259-ht-0025-potassium-reference-state",
            record="b1259-ht-0025-potassium-reference-state",
        ),
    )
    attempt = predict_thermo_attempt(Engine.VAPOROCK, potassium)
    assert attempt.refusal_reason is None
    assert attempt.value is not None
    assert "K-005" in attempt.call_evidence


def test_vaporock_b1259_boiling_pairs_score_gas_and_refuse_condensed() -> None:
    _require_registered_vaporock()

    for record_id, formula, temperature in (
        ("b1259-ht-0025-potassium-reference-state", "K", Decimal("1043.7")),
        ("b1259-ht-0027-magnesium-reference-state", "Mg", Decimal("1363")),
        ("b1259-ht-0031-sodium-reference-state", "Na", Decimal("1176.9")),
    ):
        entropy = [
            observation
            for observation in _generated_b1259_entropy(record_id)
            if observation.identity.species.formula == formula
            and observation.identity.temperature_K.value == temperature
        ]
        assert len(entropy) == 2
        gas = next(
            observation
            for observation in entropy
            if observation.identity.species.phase.value is Phase.G
        )
        condensed = next(
            observation
            for observation in entropy
            if observation.identity.species.phase.value is Phase.L
        )

        gas_attempt = predict_thermo_attempt(Engine.VAPOROCK, gas)
        assert gas_attempt.refusal_reason is None
        assert gas_attempt.value is not None
        if formula == "Mg":
            assert "janaf_table_id=Mg-005" in gas_attempt.call_evidence

        condensed_attempt = predict_thermo_attempt(Engine.VAPOROCK, condensed)
        assert condensed_attempt.value is None
        assert (
            condensed_attempt.refusal_reason
            is RefusalReason.ELEMENT_REFERENCE_STATE_PHASE_IDENTITY_MISMATCH
        )


def test_vaporock_b1259_bad_transition_enthalpy_refuses_both_rows() -> None:
    _require_registered_vaporock()

    import json

    from simulator.battery.generators import usgs_b1259

    record_id = "b1259-ht-0025-potassium-reference-state"
    record = json.loads(
        (usgs_b1259.RECORDS_DIR / f"{record_id}.json").read_text(
            encoding="utf-8"
        )
    )
    for row in record["rows"]:
        if (
            row.get("kind") == "data"
            and row.get("temperature", {}).get("as_published") == "1043.7"
            and row.get("entropy", {}).get("as_published") == "44.547"
        ):
            row["H_minus_H298"]["as_published"] = "30.014"
            row["H_minus_H298"]["value"] = 30.014
            # Keep the Planck identity: 44.547 - 1000*30.014/1043.7
            # is 15.789694..., which prints as 15.790 at three decimals.
            row["gibbs_function"]["as_published"] = "15.790"
            row["gibbs_function"]["value"] = 15.790
    generated = usgs_b1259.generate_record(record)
    entropy = [
        observation
        for observation in generated.observations
        if quantity_token(observation.identity) is Quantity.S
        and observation.identity.species.formula == "K"
        and observation.identity.temperature_K.value == Decimal("1043.7")
    ]
    assert len(entropy) == 2

    attempts = [predict_thermo_attempt(Engine.VAPOROCK, obs) for obs in entropy]
    assert all(attempt.value is None for attempt in attempts)
    assert all(
        attempt.refusal_reason
        is RefusalReason.ELEMENT_REFERENCE_STATE_PHASE_IDENTITY_MISMATCH
        for attempt in attempts
    )


def test_vaporock_b1259_unknown_phase_census_uses_phase_identity_reason() -> None:
    from simulator.battery.compilation_tier import compilation_tier_census
    from simulator.battery.generators.usgs_b1259 import SOURCE_ID as b1259_source
    from simulator.battery.records import Locator

    identity = _gas_thermo("K", Quantity.S, Decimal("1043.7"))
    identity = replace(
        identity,
        species=replace(
            identity.species,
            phase=State.unknown("transition pair did not resolve"),
            polymorph=State.unknown("transition pair did not resolve"),
        ),
    )
    observation = replace(
        F.observation(
            "b1259-k-transition-unknown",
            "exp-1",
            identity,
            Decimal("185.4"),
            evidence=EvidenceClass.COMPILATION_ASSESSED,
            source_id=b1259_source,
        ),
        locator=Locator(
            table="b1259-ht-0025-potassium-reference-state",
            record="b1259-ht-0025-potassium-reference-state",
        ),
    )

    result = compilation_tier_census(
        _context(observation),
        engines=(Engine.VAPOROCK,),
        audit_compile_residual=False,
    )
    row = next(
        row for row in result["rows"] if row["quantity"] == Quantity.S.value
    )
    assert row["numeric"] == 0
    assert row["refused"][
        "element_reference_state_phase_identity_mismatch:"
        "element-reference-state-phase-identity-mismatch"
    ] == 1


def test_vaporock_b1259_calcium_above_boiling_entropy_scores() -> None:
    _require_registered_vaporock()

    calcium = next(
        observation
        for observation in _generated_b1259_entropy(
            "b1259-ht-0012-calcium-reference-state"
        )
        if observation.identity.species.formula == "Ca"
        and observation.identity.temperature_K.value == Decimal("1800")
    )
    assert calcium.identity.species.phase.value is Phase.G

    attempt = predict_thermo_attempt(Engine.VAPOROCK, calcium)
    assert attempt.refusal_reason is None
    assert attempt.value is not None


def test_vaporock_b1259_sio_ideal_gas_span_enthalpy_scores_iron_still_refuses() -> None:
    """B1259 SiO prints an ideal-gas span and a zero H−H298 cell at 298.15 K.

    Census proof: 5.610 kcal at 1000 K is stored 23.47224 kJ, and that
    minus printed O-012 is −0.00076 kJ. The 1100 K and 1200 K nodes are
    +0.0011 kJ and +0.0001 kJ at 0.0001 kJ. Iron at 1000 K is α crystal,
    5.840 kcal on the crystal zero, and stays refused. The one-element
    predicate stays false for SiO. The record stays scoring_eligible false.
    """

    _require_registered_vaporock()

    import json

    from simulator.battery.generators.usgs_b1259 import (
        CAL_TH_TO_J,
        RECORDS_DIR,
        reference_enthalpy_zero_is_ideal_gas,
        reference_enthalpy_zero_is_ideal_gas_span,
    )
    from simulator.battery.migrate import load_yaml, observation_from_plain

    assert reference_enthalpy_zero_is_ideal_gas("SiO") is False
    assert reference_enthalpy_zero_is_ideal_gas("Fe") is False
    assert reference_enthalpy_zero_is_ideal_gas("O2") is True
    assert reference_enthalpy_zero_is_ideal_gas_span(
        "b1259-ht-0111-silicon-monoxide"
    ) is True
    assert reference_enthalpy_zero_is_ideal_gas_span(
        "b1259-ht-0020-iron-reference-state"
    ) is False
    assert reference_enthalpy_zero_is_ideal_gas_span(
        "b1259-ht-0025-potassium-reference-state"
    ) is False
    assert reference_enthalpy_zero_is_ideal_gas_span(
        "b1259-ht-0034-oxygen-reference-state"
    ) is False

    record = json.loads(
        (RECORDS_DIR / "b1259-ht-0111-silicon-monoxide.json").read_text(
            encoding="utf-8"
        )
    )
    assert record["phase"] == "Ideal gas 298.15° to 2000°K."
    assert record["compilation_role"]["scoring_eligible"] is False

    root = Path(__file__).resolve().parents[2]
    document = load_yaml(
        root
        / "data/literature/observations-v2"
        / "compilations-robie-waldbaum-1968-usgs-b1259"
        / "b1259-ht-0111-silicon-monoxide.yaml"
    )
    enthalpies = [
        observation_from_plain(row)
        for row in document["observations"]
        if row["identity"]["quantity"]["value"] == Quantity.H_MINUS_H298.value
    ]
    assert len(enthalpies) == 18
    by_temperature = {
        observation.identity.temperature_K.value: observation
        for observation in enthalpies
    }
    sio = by_temperature[Decimal("1000")]
    assert sio.value.point == Decimal("5.610") * CAL_TH_TO_J
    assert sio.value.point == Decimal("23.47224")
    assert "as_published='5.610'" in (sio.locator.note or "")
    assert sio.evidence.class_.value is EvidenceClass.COMPILATION_ASSESSED
    printed_1000 = _printed_janaf_node(
        "O-012", Decimal("1000"), "enthalpy_increment"
    )
    assert printed_1000 == Decimal("23.473")
    assert sio.value.point - printed_1000 == Decimal("-0.00076")

    for temperature, census_delta in (
        (Decimal("1100"), Decimal("0.0011")),
        (Decimal("1200"), Decimal("0.0001")),
    ):
        stored = by_temperature[temperature].value.point
        printed = _printed_janaf_node(
            "O-012", temperature, "enthalpy_increment"
        )
        assert (stored - printed).quantize(Decimal("0.0001")) == census_delta

    for observation in enthalpies:
        temperature = observation.identity.temperature_K.value
        printed = _printed_janaf_node(
            "O-012", temperature, "enthalpy_increment"
        )
        attempt = predict_thermo_attempt(Engine.VAPOROCK, observation)
        assert attempt.refusal_reason is None
        assert attempt.value is not None
        assert abs(attempt.value - printed) <= Decimal("1")
        assert abs(observation.value.point - printed) <= Decimal("1")
        assert "O-012" in attempt.call_evidence
        assert attempt.authority is Authority.BRIDGE
        assert observation.evidence.class_.value is EvidenceClass.COMPILATION_ASSESSED

    iron = _b1259_point(
        "b1259-ht-0020-iron-reference-state.yaml",
        "robie-waldbaum-1968-usgs-b1259:b1259-ht-0020-iron-reference-state:"
        "H_minus_H298:shared:T=1000:col=H_minus_H298:name=iron-(reference-state):"
        "v=33d14bdc09:poly=alpha",
    )
    assert iron.identity.species.phase.value is Phase.CR
    assert iron.identity.species.polymorph.value is Polymorph.ALPHA
    assert iron.value.point == Decimal("5.840") * CAL_TH_TO_J
    assert iron.value.point == Decimal("24.43456")
    assert "as_published='5.840'" in (iron.locator.note or "")
    iron_attempt = predict_thermo_attempt(Engine.VAPOROCK, iron)
    assert iron_attempt.value is None
    assert iron_attempt.refusal_reason is RefusalReason.UNSUPPORTED
    assert iron_attempt.refusal_detail["reason"] == "engine-thermo-does-not-emit"


def test_vaporock_in_band_basis_and_enthalpy_form() -> None:
    """Inside a coefficient row, each quantity keeps its own basis axis.

    B1259 O2 entropy at 800 K and magnesium entropy at 1500 K are printed at
    1 atm, so VapoRock shifts its 1-bar fit to their printed pressure. This
    remains an entropy pressure conversion, not an enthalpy-zero conversion.
    Mg-001 at 1500 K and 1 bar answers S and
    Cp; its H−H298 still refuses. O2 H−H298 at 800 K follows the printed
    O-029 node. K entropy at 1200 K answers on K-005 and on locator I.
    A 101325 Pa K identity receives the same printed-pressure shift.
    Co, Mn, and Ni on (1000, 3000] store H = 0 and do not reproduce
    printed H−H298, so that enthalpy refuses. Co heat capacity on the
    same row still answers.
    """

    import pytest

    _require_registered_vaporock()
    from simulator.battery.generators.janaf import STANDARD_PRESSURE_PA

    oxygen_entropy = _b1259_point(
        "b1259-ht-0034-oxygen-reference-state.yaml",
        "robie-waldbaum-1968-usgs-b1259:b1259-ht-0034-oxygen-reference-state:"
        "S:shared:T=800:col=entropy:name=oxygen-(reference-state):v=b128b3593f",
    )
    entropy_attempt = predict_thermo_attempt(Engine.VAPOROCK, oxygen_entropy)
    pressure_shift = ideal_gas_entropy_pressure_shift_J_per_mol_K(
        STANDARD_PRESSURE_PA, Decimal("101325")
    )
    # For 1 bar -> 1 atm, ΔS = -R ln(p_to/p_from) = -R ln(101325/100000).
    assert pressure_shift.quantize(Decimal("0.00001")) == Decimal("-0.10944")
    printed_oxygen_entropy = _printed_janaf_node(
        "O-029", Decimal("800"), "entropy"
    )
    assert entropy_attempt.refusal_reason is None
    assert entropy_attempt.value is not None
    assert abs(
        entropy_attempt.value - (printed_oxygen_entropy + pressure_shift)
    ) <= Decimal("0.001")
    assert entropy_attempt.authority is Authority.BRIDGE
    assert entropy_attempt.notices == ()
    assert "coefficient_interval=inside" in entropy_attempt.call_evidence
    assert "branch=shomate" in entropy_attempt.call_evidence

    magnesium_entropy = _b1259_point(
        "b1259-ht-0027-magnesium-reference-state.yaml",
        "robie-waldbaum-1968-usgs-b1259:b1259-ht-0027-magnesium-reference-state:"
        "S:shared:T=1500:col=entropy:name=magnesium-(reference-state):v=48985b088a",
    )
    magnesium_attempt = predict_thermo_attempt(Engine.VAPOROCK, magnesium_entropy)
    printed_entropy = _printed_janaf_node("Mg-005", Decimal("1500"), "entropy")
    assert magnesium_attempt.refusal_reason is None
    assert magnesium_attempt.value is not None
    assert abs(
        magnesium_attempt.value - (printed_entropy + pressure_shift)
    ) <= Decimal("0.001")
    assert magnesium_attempt.authority is Authority.BRIDGE
    assert magnesium_attempt.notices == ()
    assert "coefficient_interval=inside" in magnesium_attempt.call_evidence
    assert "branch=shomate" in magnesium_attempt.call_evidence

    from simulator.battery.records import Locator

    printed_heat = _printed_janaf_node("Mg-005", Decimal("1500"), "heat_capacity")
    assert printed_entropy == Decimal("182.230")
    assert printed_heat == Decimal("20.786")
    for quantity, printed in (
        (Quantity.S, printed_entropy),
        (Quantity.CP, printed_heat),
    ):
        same_table = replace(
            F.observation(
                f"mg-005-{quantity.value}-1500",
                "exp-1",
                _gas_thermo("Mg", quantity, Decimal("1500")),
                printed,
                source_id="nist-janaf-4th",
            ),
            locator=Locator(table="Mg-005", record="Mg-005"),
        )
        reference_state = replace(
            same_table,
            observation_id=f"mg-001-{quantity.value}-1500",
            locator=Locator(table="Mg-001", record="Mg-001"),
        )
        same_attempt = predict_thermo_attempt(Engine.VAPOROCK, same_table)
        reference_attempt = predict_thermo_attempt(Engine.VAPOROCK, reference_state)
        assert same_attempt.refusal_reason is None
        assert reference_attempt.refusal_reason is None
        assert reference_attempt.value == same_attempt.value
        assert reference_attempt.value is not None
        assert abs(reference_attempt.value - printed) <= Decimal("0.001")
        assert reference_attempt.notices == ()
        assert reference_attempt.authority is Authority.BRIDGE
        assert "branch=shomate" in reference_attempt.call_evidence
        assert "gas_table=Mg-005" in reference_attempt.call_evidence
        if quantity is Quantity.S:
            assert reference_attempt.value == Decimal("182.23027757419294")

    magnesium_enthalpy = replace(
        F.observation(
            "mg-001-enthalpy-1500",
            "exp-1",
            _gas_thermo("Mg", Quantity.H_MINUS_H298, Decimal("1500")),
            Decimal("0"),
            source_id="nist-janaf-4th",
        ),
        locator=Locator(table="Mg-001", record="Mg-001"),
    )
    magnesium_enthalpy_attempt = predict_thermo_attempt(
        Engine.VAPOROCK, magnesium_enthalpy
    )
    assert magnesium_enthalpy_attempt.value is None
    assert (
        magnesium_enthalpy_attempt.refusal_reason is RefusalReason.IDENTITY_MISMATCH
    )
    assert (
        magnesium_enthalpy_attempt.refusal_detail["reason"]
        == "tabulated_table_basis_mismatch"
    )
    assert magnesium_enthalpy_attempt.refusal_detail["observation_table"] == "Mg-001"
    assert magnesium_enthalpy_attempt.refusal_detail["gas_table"] == "Mg-005"
    assert magnesium_enthalpy_attempt.refusal_detail["coefficient_interval"] == "inside"
    assert magnesium_enthalpy_attempt.refusal_detail["branch"] == "shomate"
    assert "gas_pressure_Pa" not in magnesium_enthalpy_attempt.refusal_detail

    oxygen_enthalpy = _b1259_point(
        "b1259-ht-0034-oxygen-reference-state.yaml",
        "robie-waldbaum-1968-usgs-b1259:b1259-ht-0034-oxygen-reference-state:"
        "H_minus_H298:shared:T=800:col=H_minus_H298:name=oxygen-(reference-state):"
        "v=29ef8ac3ab",
    )
    printed = _printed_janaf_node("O-029", Decimal("800"), "enthalpy_increment")
    assert printed == Decimal("15.835")
    enthalpy_attempt = predict_thermo_attempt(Engine.VAPOROCK, oxygen_enthalpy)
    assert enthalpy_attempt.refusal_reason is None
    assert enthalpy_attempt.value is not None
    assert abs(enthalpy_attempt.value - printed) <= Decimal("0.001")
    assert enthalpy_attempt.value < Decimal("20")
    assert enthalpy_attempt.authority is Authority.BRIDGE
    assert enthalpy_attempt.notices == ()
    assert "enthalpy_form=through_F" in enthalpy_attempt.call_evidence
    assert "green_subtract_H=" in enthalpy_attempt.call_evidence

    potassium = _same_table_gas(
        "k-005-entropy-1200",
        "K",
        Quantity.S,
        Decimal("1200"),
        Decimal("189.01928920321794"),
        source_id="nist-janaf-4th",
    )
    potassium_attempt = predict_thermo_attempt(Engine.VAPOROCK, potassium)
    assert potassium_attempt.refusal_reason is None
    assert potassium_attempt.value == Decimal("189.01928920321794")
    assert potassium_attempt.notices == ()
    assert potassium_attempt.authority is Authority.BRIDGE

    # A different JANAF table id is not an entropy distinction. The
    # negative case is a different standard pressure.
    locator_only = replace(
        potassium,
        observation_id="k-entropy-locator-i",
        locator=Locator(table="I", record="I"),
    )
    locator_attempt = predict_thermo_attempt(Engine.VAPOROCK, locator_only)
    assert locator_attempt.refusal_reason is None
    assert locator_attempt.value == potassium_attempt.value
    enthalpy_locator = replace(
        potassium,
        observation_id="k-enthalpy-locator-i",
        identity=replace(potassium.identity, quantity=Quantity.H_MINUS_H298),
        locator=Locator(table="I", record="I"),
    )
    enthalpy_locator_attempt = predict_thermo_attempt(Engine.VAPOROCK, enthalpy_locator)
    assert enthalpy_locator_attempt.value is None
    assert (
        enthalpy_locator_attempt.refusal_reason is RefusalReason.IDENTITY_MISMATCH
    )
    assert (
        enthalpy_locator_attempt.refusal_detail["reason"]
        == "tabulated_table_basis_mismatch"
    )
    assert "gas_pressure_Pa" not in enthalpy_locator_attempt.refusal_detail
    one_atmosphere = replace(
        potassium,
        observation_id="k-entropy-one-atmosphere",
        identity=replace(
            potassium.identity,
            standard_pressure_Pa=State.of(Decimal("101325")),
        ),
    )
    atmosphere_attempt = predict_thermo_attempt(Engine.VAPOROCK, one_atmosphere)
    assert atmosphere_attempt.refusal_reason is None
    assert atmosphere_attempt.value is not None
    # In-band K S is a Shomate fit; its printed-table fidelity is checked
    # separately with the existing 0.3 J/(mol·K) bound.
    assert atmosphere_attempt.value == potassium_attempt.value + pressure_shift
    assert atmosphere_attempt.authority is Authority.BRIDGE
    assert atmosphere_attempt.notices == ()
    assert "coefficient_interval=inside" in atmosphere_attempt.call_evidence
    assert "branch=shomate" in atmosphere_attempt.call_evidence

    cobalt_enthalpy = _same_table_gas(
        "co-unverified-enthalpy",
        "Co",
        Quantity.H_MINUS_H298,
        Decimal("2000"),
        Decimal("0"),
        source_id="nist-janaf-4th",
    )
    cobalt_attempt = predict_thermo_attempt(Engine.VAPOROCK, cobalt_enthalpy)
    assert cobalt_attempt.value is None
    assert cobalt_attempt.refusal_reason is RefusalReason.UNSUPPORTED
    assert (
        cobalt_attempt.refusal_detail["reason"]
        == "shomate_enthalpy_normalisation_unverified"
    )
    assert cobalt_attempt.refusal_detail["coefficient_interval"] == "inside"
    cobalt_heat = _same_table_gas(
        "co-unverified-heat-capacity",
        "Co",
        Quantity.CP,
        Decimal("2000"),
        Decimal("0"),
        source_id="nist-janaf-4th",
    )
    heat_attempt = predict_thermo_attempt(Engine.VAPOROCK, cobalt_heat)
    assert heat_attempt.refusal_reason is None
    assert heat_attempt.value is not None
    assert heat_attempt.value > 0
    assert heat_attempt.notices == ()
    assert "enthalpy_form=unverified" in heat_attempt.call_evidence

    for formula, table_id in (("Mn", "Mn-005"), ("Ni", "Ni-005")):
        unverified = replace(
            F.observation(
                f"{formula.lower()}-unverified-enthalpy",
                "exp-1",
                _gas_thermo(formula, Quantity.H_MINUS_H298, Decimal("2000")),
                Decimal("0"),
                source_id="nist-janaf-4th",
            ),
            locator=Locator(table=table_id, record=table_id),
        )
        unverified_attempt = predict_thermo_attempt(Engine.VAPOROCK, unverified)
        assert unverified_attempt.value is None
        assert unverified_attempt.refusal_reason is RefusalReason.UNSUPPORTED
        assert (
            unverified_attempt.refusal_detail["reason"]
            == "shomate_enthalpy_normalisation_unverified"
        )
        assert unverified_attempt.refusal_detail["gas_table"] == table_id
        assert unverified_attempt.refusal_detail["coefficient_interval"] == "inside"


def test_vaporock_in_band_shomate_uses_the_shared_admissibility_guard(
    monkeypatch,
) -> None:
    """A containing Shomate row uses the same Cp/S/H gate as the gas table.

    Cp <= 0, S <= 0, or a non-finite H refuses every quantity, including
    a request for a quantity that would otherwise be finite. An admissible
    row still returns that quantity at BRIDGE with no notice. The
    admissible numbers are the stubbed evaluator outputs after
    as_decimal(str(float(raw))), not a second formula.
    """

    from simulator.battery import compilation_tier

    monkeypatch.setattr(
        compilation_tier,
        "_vaporock_gas_provenance",
        lambda *_a: "test-provenance",
    )
    # The stub row is not K's coefficient row. The production classifier
    # would call it unverified. This test pins the shared numeric gate,
    # so the convention is fixed as subtract-H, which is what the stub's
    # _janaf_dH (enthalpy + H) undoes.
    monkeypatch.setattr(
        compilation_tier,
        "_shomate_enthalpy_form",
        lambda *_args: "subtract_H",
    )

    class _Runner:
        columns = ("T_min", "T_max", "A", "B", "C", "D", "E", "F", "G", "H")

        def __init__(self) -> None:
            self.heat_capacity = 20.0
            self.entropy = 180.0
            self.enthalpy = 10.0

        def call(self, request, deadline=None):
            spec = request["janaf"]
            if "temperature_K" in spec:
                return {
                    "status": "present",
                    "S": self.entropy,
                    "dH": self.enthalpy,
                }
            return {
                "status": "present",
                "columns": list(self.columns),
                "rows": [[100.0, 2000.0, self.heat_capacity, 0.0, 0.0, 0.0,
                          0.0, 0.0, 0.0, 0.0]],
            }

        def close(self, **_kwargs) -> bool:
            return True

        def is_alive(self) -> bool:
            return True

    runner = _Runner()
    monkeypatch.setattr(compilation_tier, "_janaf_runner", lambda: runner)

    def install(heat_capacity: float, entropy: float, enthalpy: float) -> None:
        runner.heat_capacity = heat_capacity
        runner.entropy = entropy
        runner.enthalpy = enthalpy

    refused = (
        (-1.0, 180.0, 10.0),
        (20.0, -1.0, 10.0),
        (20.0, 180.0, float("nan")),
    )
    for index, (heat_capacity, entropy, enthalpy) in enumerate(refused):
        install(heat_capacity, entropy, enthalpy)
        for quantity in (Quantity.CP, Quantity.S, Quantity.H_MINUS_H298):
            attempt = predict_thermo_attempt(
                Engine.VAPOROCK,
                _same_table_gas(
                    f"k-inadmissible-{index}-{quantity.value}",
                    "K",
                    quantity,
                    Decimal("1000"),
                    Decimal("0"),
                ),
            )
            assert attempt.value is None
            assert attempt.refusal_reason is RefusalReason.METRIC_DOMAIN
            assert (
                attempt.refusal_detail["reason"]
                == "vaporock-gas-thermo-not-admissible"
            )

    install(20.5, 100.25, 1.5)
    expected = {
        Quantity.CP: Decimal("20.5"),
        Quantity.S: Decimal("100.25"),
        Quantity.H_MINUS_H298: Decimal("1.5"),
    }
    for quantity, pinned in expected.items():
        attempt = predict_thermo_attempt(
            Engine.VAPOROCK,
            _same_table_gas(
                f"k-admissible-{quantity.value}",
                "K",
                quantity,
                Decimal("1000"),
                pinned,
            ),
        )
        assert attempt.refusal_reason is None
        assert attempt.value == pinned
        assert attempt.authority is Authority.BRIDGE
        assert attempt.notices == ()


def test_vaporock_missing_registration_is_typed_unavailable_refusal(monkeypatch) -> None:
    from simulator.battery import compilation_tier

    def missing():
        from openvapour.runner.failures import MissingProgram

        raise MissingProgram("VapoRock private Python is not registered")

    monkeypatch.setattr(compilation_tier, "_janaf_runner", missing)
    attempt = predict_thermo_attempt(
        Engine.VAPOROCK,
        F.observation("kgas-unavailable", "exp-1", _gas_thermo(), Decimal("0")),
    )
    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.ATTEMPTED_UNAVAILABLE
    assert attempt.refusal_detail["reason"] == "vaporock-janaf-unavailable"
    assert "python -m openvapour install vaporock" in attempt.refusal_detail["detail"]

    import openvapour.install.find as find_module

    monkeypatch.setattr(find_module, "find_registered", lambda *_a, **_k: None)
    assert compilation_tier._registered_vaporock() is None
    assert compilation_tier._installed_janaf_vapor_csv() is None


class _FakeILoc:
    def __init__(self, rows) -> None:
        self.rows = rows

    def __getitem__(self, index):
        return self.rows[index]


class _FakeFrame:
    ndim = 2

    def __init__(self, rows) -> None:
        self.rows = rows
        self.iloc = _FakeILoc(rows)

    def __len__(self) -> int:
        return len(self.rows)


class _FakeLoc:
    def __init__(self, table) -> None:
        self.table = table

    def __getitem__(self, species):
        rows = self.table[species]
        return rows[0] if len(rows) == 1 else _FakeFrame(rows)


class _FakeCoefs:
    def __init__(self, table) -> None:
        self.loc = _FakeLoc(table)


@pytest.fixture(autouse=True)
def _no_janaf_double_left_behind(monkeypatch):
    """A test that replaces the runner's start must not leave its runner."""

    from simulator.battery import compilation_tier

    start = compilation_tier.vaporock.start
    yield
    if compilation_tier.vaporock.start is not start:
        _clear_janaf_runner_cache()


def _clear_janaf_runner_cache() -> None:
    from simulator.battery import compilation_tier

    runner = getattr(compilation_tier._janaf_runner, "_runner", None)
    if "_runner" in vars(compilation_tier._janaf_runner):
        delattr(compilation_tier._janaf_runner, "_runner")
    if runner is not None:
        runner.close()


def _fake_module_path(root, table_bytes: bytes):
    module = root / "src" / "vaporock" / "equil.py"
    module.parent.mkdir(parents=True)
    module.write_text("", encoding="utf-8")
    table = module.parent / "data" / "JANAF-vapor-data-full.csv"
    table.parent.mkdir()
    table.write_bytes(table_bytes)
    return module


def _fake_git_run(calls):
    from types import SimpleNamespace

    def run(args, **_kwargs):
        calls.append(args)
        if args[3] == "rev-parse":
            return SimpleNamespace(stdout="f" * 40 + "\n")
        return SimpleNamespace(stdout="")

    return run


def test_vaporock_gas_provenance_two_modules(monkeypatch, tmp_path) -> None:
    import hashlib

    from simulator.battery import compilation_tier

    module_a = _fake_module_path(tmp_path / "a", b"table-a")
    module_b = _fake_module_path(tmp_path / "b", b"table-b")
    calls = []
    monkeypatch.setattr(compilation_tier.subprocess, "run", _fake_git_run(calls))
    monkeypatch.delattr(
        compilation_tier._vaporock_gas_provenance, "_identity", raising=False
    )

    identity_a = compilation_tier._vaporock_gas_provenance(str(module_a))
    table_a = (
        module_a.parent / "data" / "JANAF-vapor-data-full.csv"
    ).resolve()
    assert f"janaf_csv_path={table_a}" in identity_a
    assert hashlib.sha256(b"table-a").hexdigest() in identity_a
    assert "f" * 40 in identity_a
    assert compilation_tier._vaporock_gas_provenance(str(module_a)) == identity_a
    assert len(calls) == 2

    identity_b = compilation_tier._vaporock_gas_provenance(str(module_b))
    assert identity_b != identity_a
    assert hashlib.sha256(b"table-b").hexdigest() in identity_b
    assert compilation_tier._vaporock_gas_provenance(str(module_a)) == identity_a


def test_vaporock_janaf_replaced_runner_cites_new_module(
    monkeypatch, tmp_path
) -> None:
    from simulator.battery import compilation_tier

    module_a = _fake_module_path(tmp_path / "a", b"table-a")
    module_b = _fake_module_path(tmp_path / "b", b"table-b")
    monkeypatch.setattr(
        compilation_tier.subprocess, "run", _fake_git_run([])
    )
    monkeypatch.delattr(
        compilation_tier._vaporock_gas_provenance, "_identity", raising=False
    )
    monkeypatch.setattr(
        compilation_tier, "_shomate_enthalpy_form", lambda *_a: "subtract_H"
    )

    class _Runner:
        def __init__(self, module) -> None:
            self.module = module

        def call(self, request, deadline=None):
            spec = request["janaf"]
            if "temperature_K" in spec:
                return {"status": "present", "S": 100.25, "dH": 1.5}
            return {
                "status": "present",
                "module": str(self.module),
                "columns": ["T_min", "T_max", "A", "B", "C", "D", "E", "F", "G", "H"],
                "rows": [[100.0, 2000.0, 20.5, 0.0, 0.0, 0.0, 0.0, 1.5, 99.0, 0.0]],
            }

        def close(self, **_kwargs) -> bool:
            return True

        def is_alive(self) -> bool:
            return True

    def predict(observation_id):
        return predict_thermo_attempt(
            Engine.VAPOROCK,
            _same_table_gas(
                observation_id, "K", Quantity.CP,
                Decimal("1000"), Decimal("20.5"),
            ),
        )

    runner_a = _Runner(module_a)
    monkeypatch.setattr(compilation_tier, "_janaf_runner", lambda: runner_a)
    first = predict("k-module-a")
    assert first.value == Decimal("20.5")
    table_a = module_a.parent / "data" / "JANAF-vapor-data-full.csv"
    assert f"janaf_csv_path={table_a.resolve()}" in first.call_evidence

    runner_b = _Runner(module_b)
    monkeypatch.setattr(compilation_tier, "_janaf_runner", lambda: runner_b)
    second = predict("k-module-b")
    assert second.value == Decimal("20.5")
    table_b = module_b.parent / "data" / "JANAF-vapor-data-full.csv"
    assert f"janaf_csv_path={table_b.resolve()}" in second.call_evidence
    assert str(table_a.resolve()) not in second.call_evidence


def _janaf_double_runner(monkeypatch, vapor_cls):
    """Real child session over a fake Vapor, started through vaporock.start."""

    from types import SimpleNamespace

    from simulator.battery import compilation_tier
    from tests.vaporock_double import install_double

    class _System:
        def set_melt_comp(self, composition):
            pass

        def eval_gas_abundances(self, temperature, oxygen, **kwargs):
            return {"Na(g)": -0.5}

    _clear_janaf_runner_cache()
    install_double(
        monkeypatch,
        SimpleNamespace(
            System=_System,
            equil=SimpleNamespace(
                Vapor=vapor_cls, __file__="/test/vaporock/equil.py"
            ),
        ),
    )
    monkeypatch.setattr(
        compilation_tier, "_vaporock_gas_provenance", lambda *_a: "test-provenance"
    )
    return compilation_tier


def test_vaporock_janaf_runner_rows_evaluation_and_absent(monkeypatch) -> None:
    from simulator.battery import compilation_tier

    class _Vapor:
        def __init__(self, database=None) -> None:
            assert database == "JANAF"
            self.vapor_coefs = _FakeCoefs({
                "K(g)": [
                    {"T_min": 100.0, "T_max": 1800.0, "A": 20.5, "B": 0.0,
                     "C": 0.0, "D": 0.0, "E": 0.0, "F": 1.5,
                     "G": float("nan"), "H": 2.0},
                    {"T_min": 1800.0, "T_max": 6000.0, "A": 21.5, "B": 0.0,
                     "C": 0.0, "D": 0.0, "E": 0.0, "F": 5.0, "G": 98.0,
                     "H": 2.0},
                ]
            })

        def _janaf_S(self, temperature, row):
            return row["A"] + 100.0

        def _janaf_dH(self, temperature, row):
            return row["F"] + row["H"]

    tier = _janaf_double_runner(monkeypatch, _Vapor)
    monkeypatch.setattr(
        tier, "_shomate_enthalpy_form", lambda *_a: "subtract_H"
    )

    runner = tier._janaf_runner()
    rows, module_path = tier._janaf_species_rows(runner, "K(g)")
    assert module_path == "/test/vaporock/equil.py"
    assert rows is not None and len(rows) == 2
    assert rows[0]["A"] == 20.5 and rows[0]["F"] == 1.5 and rows[0]["H"] == 2.0
    assert rows[0]["T_min"] == 100.0 and rows[0]["T_max"] == 1800.0
    import math

    assert math.isnan(rows[0]["G"])
    assert rows[1]["A"] == 21.5 and rows[1]["G"] == 98.0
    assert tier._janaf_species_rows(runner, "Xx(g)") == (
        None, "/test/vaporock/equil.py",
    )
    assert tier._janaf_evaluation(runner, "K(g)", 1, 2000.0) == {
        "S": 121.5, "dH": 7.0,
    }
    assert tier._janaf_evaluation(runner, "K(g)", 0, 1000.0) == {
        "S": 120.5, "dH": 3.5,
    }
    assert tier._janaf_evaluation(
        runner, "K(g)", 1, 2000.0, fields=("dH",)
    ) == {"dH": 7.0}

    expected = {
        Quantity.CP: Decimal("20.5"),
        Quantity.S: Decimal("120.5"),
        Quantity.H_MINUS_H298: Decimal("1.5"),
    }
    for quantity, pinned in expected.items():
        attempt = predict_thermo_attempt(
            Engine.VAPOROCK,
            _same_table_gas(
                f"k-double-{quantity.value}", "K", quantity,
                Decimal("1000"), pinned,
            ),
        )
        assert attempt.refusal_reason is None
        assert attempt.value == pinned
        assert attempt.authority is Authority.BRIDGE
        assert attempt.notices == ()

    absent = predict_thermo_attempt(
        Engine.VAPOROCK,
        _same_table_gas(
            "fe-absent-double", "Fe", Quantity.CP, Decimal("1000"), Decimal("0")
        ),
    )
    assert absent.value is None
    assert absent.refusal_detail["reason"] == "vaporock-species-not-in-janaf-table"


def test_vaporock_janaf_classify_through_runner(monkeypatch) -> None:
    from simulator.battery import compilation_tier
    from simulator.battery.generators import janaf as janaf_module

    monkeypatch.setattr(
        janaf_module,
        "_cached_table_property_points",
        lambda _tid, _col: ([(Decimal("1100"), Decimal("18.746"))],),
    )

    class _Vapor:
        mode = "through"

        def __init__(self, database=None) -> None:
            assert database == "JANAF"
            self.vapor_coefs = _FakeCoefs({
                "K(g)": [
                    {"T_min": 100.0, "T_max": 2000.0, "A": 20.5, "B": 0.0,
                     "C": 0.0, "D": 0.0, "E": 0.0, "F": 18.746, "G": 99.0,
                     "H": 2.0},
                ]
            })

        def _janaf_S(self, temperature, row):
            if type(self).mode == "s_raise_node" and temperature == 1100.0:
                raise ValueError("test-only entropy failure at the node")
            return 120.5

        def _janaf_dH(self, temperature, row):
            if type(self).mode == "raise" and temperature == 1100.0:
                raise ValueError("test-only evaluator failure")
            return row["F"]

    tier = _janaf_double_runner(monkeypatch, _Vapor)
    monkeypatch.delattr(tier._shomate_enthalpy_form, "_cache", raising=False)

    attempt = predict_thermo_attempt(
        Engine.VAPOROCK,
        _same_table_gas(
            "k-classify-through", "K", Quantity.H_MINUS_H298,
            Decimal("1200"), Decimal("18.746"),
        ),
    )
    assert attempt.refusal_reason is None
    assert attempt.value == Decimal("18.746")
    assert "enthalpy_form=through_F" in attempt.call_evidence

    _Vapor.mode = "raise"
    monkeypatch.delattr(tier._shomate_enthalpy_form, "_cache", raising=False)
    refused = predict_thermo_attempt(
        Engine.VAPOROCK,
        _same_table_gas(
            "k-classify-unverified", "K", Quantity.H_MINUS_H298,
            Decimal("1200"), Decimal("0"),
        ),
    )
    assert refused.value is None
    assert refused.refusal_reason is RefusalReason.UNSUPPORTED
    assert (
        refused.refusal_detail["reason"]
        == "shomate_enthalpy_normalisation_unverified"
    )
    heat = predict_thermo_attempt(
        Engine.VAPOROCK,
        _same_table_gas(
            "k-classify-unverified-cp", "K", Quantity.CP,
            Decimal("1200"), Decimal("20.5"),
        ),
    )
    assert heat.refusal_reason is None
    assert heat.value == Decimal("20.5")
    assert "enthalpy_form=unverified" in heat.call_evidence

    _Vapor.mode = "s_raise_node"
    monkeypatch.delattr(tier._shomate_enthalpy_form, "_cache", raising=False)
    scored = predict_thermo_attempt(
        Engine.VAPOROCK,
        _same_table_gas(
            "k-classify-s-fails-at-node", "K", Quantity.H_MINUS_H298,
            Decimal("1200"), Decimal("18.746"),
        ),
    )
    assert scored.refusal_reason is None
    assert scored.value == Decimal("18.746")
    assert "enthalpy_form=through_F" in scored.call_evidence


def test_vaporock_janaf_dead_runner_between_calls(monkeypatch, tmp_path) -> None:
    from simulator.battery import compilation_tier
    from tests.test_openvapour_vaporock import child as janaf_child

    monkeypatch.setattr(
        compilation_tier, "_vaporock_gas_provenance", lambda *_a: "test-provenance"
    )
    monkeypatch.setattr(
        compilation_tier, "_shomate_enthalpy_form", lambda *_a: "subtract_H"
    )

    def predict(observation_id):
        return predict_thermo_attempt(
            Engine.VAPOROCK,
            _same_table_gas(
                observation_id, "K", Quantity.CP,
                Decimal("1000"), Decimal("20.5"),
            ),
        )

    def assert_unavailable(attempt) -> None:
        assert attempt.value is None
        assert attempt.refusal_reason is RefusalReason.ATTEMPTED_UNAVAILABLE
        assert attempt.refusal_detail["reason"] == "vaporock-janaf-unavailable"

    killed_before_rows = janaf_child(tmp_path, "janaf")
    try:
        killed_before_rows.process.kill()
        monkeypatch.setattr(
            compilation_tier, "_janaf_runner", lambda: killed_before_rows
        )
        assert_unavailable(predict("k-dead-before-rows"))
    finally:
        killed_before_rows.close()

    real = janaf_child(tmp_path, "janaf")

    class _Killer:
        def __init__(self) -> None:
            self.calls = 0

        def call(self, request, deadline=None):
            self.calls += 1
            reply = real.call(request)
            if self.calls == 1:
                real.process.kill()
            return reply

        def close(self, **_kwargs) -> bool:
            return real.close()

        def is_alive(self) -> bool:
            return real.is_alive()

    killer = _Killer()
    monkeypatch.setattr(compilation_tier, "_janaf_runner", lambda: killer)
    try:
        assert_unavailable(predict("k-dead-between-calls"))
    finally:
        killer.close()


def test_vaporock_janaf_runner_replaced_when_dead(monkeypatch) -> None:
    from simulator.battery import compilation_tier

    made = []

    class _Runner:
        def __init__(self) -> None:
            self.alive = True
            self.closed = False

        def call(self, request, deadline=None):
            spec = request["janaf"]
            if "temperature_K" in spec:
                return {"status": "present", "S": 100.25, "dH": 1.5}
            return {
                "status": "present",
                "columns": ["T_min", "T_max", "A", "B", "C", "D", "E", "F", "G", "H"],
                "rows": [[100.0, 2000.0, 20.5, 0.0, 0.0, 0.0, 0.0, 1.5, 99.0, 0.0]],
            }

        def close(self, **_kwargs) -> bool:
            self.closed = True
            self.alive = False
            return True

        def is_alive(self) -> bool:
            return self.alive

    def start(**_kwargs):
        runner = _Runner()
        made.append(runner)
        return runner

    monkeypatch.setattr(compilation_tier.vaporock, "start", start)
    _clear_janaf_runner_cache()
    monkeypatch.setattr(
        compilation_tier, "_vaporock_gas_provenance", lambda *_a: "test-provenance"
    )
    monkeypatch.setattr(
        compilation_tier, "_shomate_enthalpy_form", lambda *_a: "subtract_H"
    )
    observation = _same_table_gas(
        "k-restart", "K", Quantity.CP, Decimal("1000"), Decimal("20.5")
    )
    first = predict_thermo_attempt(Engine.VAPOROCK, observation)
    assert first.value == Decimal("20.5")
    assert len(made) == 1
    made[0].alive = False
    second = predict_thermo_attempt(Engine.VAPOROCK, observation)
    assert second.value == Decimal("20.5")
    assert len(made) == 2
    assert made[0].closed


def test_pure_phase_refuses_non_species_molar_basis_before_engine_call() -> None:
    identity = F.oxide_identity(
        "MgO",
        Phase.CR,
        T_K=Decimal("1000"),
        per=PerBasis.MOL_ATOM,
        metal_formula="Mg",
        polymorph=Polymorph.PERICLASE.value,
    )
    identity = replace(identity, quantity=Quantity.CP)
    calls = []

    def pure_phase(*args):
        calls.append(args)
        raise AssertionError("basis mismatch must refuse before the engine call")

    attempt = predict_thermo_attempt(
        Engine.MAGEMIN,
        F.observation("mgo-per-atom", "exp-1", identity, Decimal("4")),
        pure_phase=pure_phase,
    )
    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.UNSUPPORTED
    assert attempt.refusal_detail["reason"] == "pure-phase-per-basis-mismatch"
    assert attempt.refusal_detail["expected_per"] == PerBasis.MOL_SPECIES.value
    assert attempt.refusal_detail["actual_per"] == PerBasis.MOL_ATOM.value
    assert calls == []


def test_pure_phase_refuses_non_298_enthalpy_anchor_before_engine_call() -> None:
    identity = F.oxide_identity(
        "MgO",
        Phase.CR,
        T_K=Decimal("1000"),
        per=PerBasis.MOL_SPECIES,
        metal_formula="Mg",
        polymorph=Polymorph.PERICLASE.value,
    )
    identity = replace(
        identity,
        quantity=Quantity.H_MINUS_H298,
        subtype=State.of("apparent enthalpy, stable-phase anchor"),
    )
    calls = []

    def pure_phase(*args):
        calls.append(args)
        raise AssertionError("anchor mismatch must refuse before the engine call")

    attempt = predict_thermo_attempt(
        Engine.MAGEMIN,
        F.observation("mgo-wrong-anchor", "exp-1", identity, Decimal("4")),
        pure_phase=pure_phase,
    )
    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.UNSUPPORTED
    assert attempt.refusal_detail["reason"] == "pure-phase-enthalpy-anchor-mismatch"
    assert attempt.refusal_detail["expected_anchor"] == "H(T)-H(298.15 K)"
    assert calls == []


# Injected engine enthalpies, J/mol, keyed by the call temperature.
# 298.15 K is the engine anchor. The expected table pins the scored
# increment, including the H(298.15)−H(T_ref) correction.
_ANCHOR_GOLDEN_H_J = {
    298.0: 987.0,
    298.15: 1000.0,
    299.15: 1100.0,
    1000.0: 5000.0,
}


@pytest.mark.parametrize(
    ("subtype", "reason", "value", "calls", "correction_J"),
    [
        ("H(T)-H(298.15 K)", None, "4", [1000.0, 298.15], None),
        (
            "H(T)-H(298.15 K); reference phase: solid",
            None,
            "4",
            [1000.0, 298.15],
            None,
        ),
        (
            "H(T)-H(298.15 K); reference phase: glass",
            "pure-phase-enthalpy-anchor-mismatch",
            None,
            [],
            None,
        ),
        ("H(T)-H(298 K)", None, "4.013", [1000.0, 298.15, 298.0], "13"),
        (
            "H(T)-H(298 K); reference phase: solid",
            None,
            "4.013",
            [1000.0, 298.15, 298.0],
            "13",
        ),
        (
            "H(T)-H(298 K); reference phase: liquid",
            "pure-phase-enthalpy-anchor-mismatch",
            None,
            [],
            None,
        ),
        (
            "H(T)-H(299.15 K)",
            None,
            "3.9",
            [1000.0, 298.15, 299.15],
            "-100",
        ),
        (
            "H(T)-H(296.15 K)",
            "pure-phase-enthalpy-anchor-outside-1k",
            None,
            [],
            None,
        ),
        (
            "apparent enthalpy, stable-phase anchor",
            "pure-phase-enthalpy-anchor-mismatch",
            None,
            [],
            None,
        ),
    ],
)
def test_h_minus_h298_anchor_scoring_golden(
    subtype, reason, value, calls, correction_J
) -> None:
    """Pin pure-phase H(T)-H(T_ref) scoring, including the anchor correction."""

    identity = F.oxide_identity(
        "MgO",
        Phase.CR,
        T_K=Decimal("1000"),
        per=PerBasis.MOL_SPECIES,
        metal_formula="Mg",
        polymorph=Polymorph.PERICLASE.value,
    )
    identity = replace(
        identity,
        quantity=Quantity.H_MINUS_H298,
        subtype=State.of(subtype),
    )
    seen = []

    class _Props:
        def __init__(self, temperature_K: float) -> None:
            self.formula = "MgO"
            self.H_J_mol = _ANCHOR_GOLDEN_H_J[temperature_K]
            self.Cp_J_K_mol = 37.106
            self.S_J_K_mol = 26.95
            self.absences = ()
            self.warnings = ()

    def pure_phase(_engine, _symbol, temperature_K, _pressure_bar):
        seen.append(temperature_K)
        return _Props(temperature_K)

    attempt = predict_thermo_attempt(
        Engine.MAGEMIN,
        F.observation("mgo-anchor-golden", "exp-1", identity, Decimal("4")),
        pure_phase=pure_phase,
    )
    assert seen == calls
    if reason is None:
        assert attempt.refusal_reason is None
        assert attempt.value == Decimal(value)
        assert attempt.authority is Authority.BRIDGE
        if correction_J is None:
            assert attempt.notices == ()
        else:
            assert len(attempt.notices) == 1
            notice = attempt.notices[0]
            assert notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
            assert notice.authority is Authority.BRIDGE
            assert notice.band == "298.15 K"
            assert notice.original == Decimal(correction_J)
            assert f"declared={subtype}" in notice.reason
            assert f"correction_J_mol={correction_J}" in notice.reason
            assert "authority=bridge" in notice.reason
            assert "term=engine-H" in notice.reason
    else:
        assert attempt.value is None
        assert attempt.notices == ()
        assert attempt.refusal_reason is RefusalReason.UNSUPPORTED
        assert attempt.refusal_detail["reason"] == reason


def test_two_kelvin_enthalpy_anchor_still_refuses_typed() -> None:
    """A 2 K anchor is outside the Cp·ΔT extension and stays a typed refusal."""

    identity = F.oxide_identity(
        "MgO",
        Phase.CR,
        T_K=Decimal("1000"),
        per=PerBasis.MOL_SPECIES,
        metal_formula="Mg",
        polymorph=Polymorph.PERICLASE.value,
    )
    identity = replace(
        identity,
        quantity=Quantity.H_MINUS_H298,
        subtype=State.of("H(T)-H(296.15 K)"),
    )
    calls = []

    def pure_phase(*_args):
        calls.append(_args)
        raise AssertionError("a 2 K anchor must refuse before the engine call")

    attempt = predict_thermo_attempt(
        Engine.THERMOENGINE,
        F.observation("mgo-anchor-2k", "exp-1", identity, Decimal("4")),
        pure_phase=pure_phase,
    )
    assert calls == []
    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.UNSUPPORTED
    assert attempt.refusal_detail["reason"] == "pure-phase-enthalpy-anchor-outside-1k"
    assert attempt.refusal_detail["abs_offset_K"] == "2"


def _printed_janaf_mgo_cp_298_15() -> Decimal:
    """JANAF Mg-008 crystal MgO Cp printed at 298.15 K, J/(mol·K)."""

    path = (
        Path(__file__).resolve().parents[2]
        / "data"
        / "literature"
        / "observations-v2"
        / "compilations-janaf"
        / "janaf-Mg.yaml"
    )
    text = path.read_text(encoding="utf-8")
    marker = "observation_id: nist-janaf-4th:Mg-008:cp:phase-window:whole\n"
    start = text.index(marker)
    end = text.index("\n- observation_id:", start + len(marker))
    pairs = re.findall(r"\n    - - '([^']+)'\n      - '([^']+)'", text[start:end])
    return Decimal(dict(pairs)["298.15"])


def test_enthalpy_anchor_correction_matches_janaf_mgo_cp() -> None:
    """298 K anchor uses the engine Cp when that engine has no H at T_ref.

    The expected joules are the printed JANAF MgO Cp(298.15 K) times the
    0.15 K gap, 5.5659 J/mol. That product is not computed in this test.
    """

    printed_cp = _printed_janaf_mgo_cp_298_15()
    assert printed_cp == Decimal("37.106")
    identity = F.oxide_identity(
        "MgO",
        Phase.CR,
        T_K=Decimal("1000"),
        per=PerBasis.MOL_SPECIES,
        metal_formula="Mg",
        polymorph=Polymorph.PERICLASE.value,
    )
    identity = replace(
        identity,
        quantity=Quantity.H_MINUS_H298,
        subtype=State.of("H(T)-H(298 K)"),
    )

    class _Props:
        def __init__(self, enthalpy, heat_capacity) -> None:
            self.formula = "MgO"
            self.H_J_mol = enthalpy
            self.Cp_J_K_mol = heat_capacity
            self.S_J_K_mol = 26.95
            self.absences = ()
            self.warnings = ()

    def pure_phase(_engine, _symbol, temperature_K, _pressure_bar):
        if abs(temperature_K - 298.0) < 1e-9:
            return _Props(None, None)
        if abs(temperature_K - 298.15) < 1e-9:
            return _Props(1000.0, float(printed_cp))
        return _Props(5000.0, None)

    attempt = predict_thermo_attempt(
        Engine.MAGEMIN,
        F.observation("mgo-janaf-cp-anchor", "exp-1", identity, Decimal("4")),
        pure_phase=pure_phase,
    )
    assert attempt.refusal_reason is None
    assert attempt.value == Decimal("4.0055659")
    assert len(attempt.notices) == 1
    notice = attempt.notices[0]
    assert notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
    assert notice.original == Decimal("5.5659")
    assert notice.authority is Authority.BRIDGE
    assert "term=engine-Cp" in notice.reason
    assert "authority=bridge" in notice.reason
    assert "declared=H(T)-H(298 K)" in notice.reason


def _printed_robie_pseudowollastonite_volume_cm3() -> str:
    """Robie and Waldbaum 1968, B1259, pseudowollastonite molar volume."""

    path = (
        Path(__file__).resolve().parents[2]
        / "data"
        / "literature"
        / "compilations"
        / "robie-waldbaum-1968-usgs-b1259"
        / "records"
        / "b1259-298k-0302-pseudowollastonite.json"
    )
    import json

    document = json.loads(path.read_text(encoding="utf-8"))
    return str(document["molar_volume"]["as_published"])


def _mgo_enthalpy_identity(pressure: State):
    identity = F.oxide_identity(
        "MgO",
        Phase.CR,
        T_K=Decimal("1000"),
        per=PerBasis.MOL_SPECIES,
        metal_formula="Mg",
        polymorph=Polymorph.PERICLASE.value,
    )
    return replace(
        identity,
        quantity=Quantity.H_MINUS_H298,
        subtype=State.of("H(T)-H(298.15 K)"),
        standard_pressure_Pa=pressure,
    )


def test_unknown_condensed_pressure_uses_robie_molar_volume() -> None:
    """1 bar assumption. The bound is Robie's 40.08 cm3/mol, 4.008 J/mol per bar.

    That product is not computed in this test. The enthalpy value is not
    shifted by the bound.
    """

    printed_cm3 = _printed_robie_pseudowollastonite_volume_cm3()
    assert printed_cm3 == "40.08"
    volume_m3 = float(Decimal(printed_cm3) * Decimal("1e-6"))
    identity = _mgo_enthalpy_identity(State.unknown("source does not state pressure"))
    seen = []

    class _Props:
        def __init__(self) -> None:
            self.formula = "MgO"
            self.H_J_mol = 1000.0
            self.Cp_J_K_mol = 37.0
            self.S_J_K_mol = 26.0
            self.volume_m3_mol = volume_m3
            self.absences = ()
            self.warnings = ()

    def pure_phase(_engine, _symbol, temperature_K, pressure_bar):
        seen.append((temperature_K, pressure_bar))
        props = _Props()
        if abs(temperature_K - 1000.0) < 1e-9:
            props.H_J_mol = 5000.0
        return props

    attempt = predict_thermo_attempt(
        Engine.THERMOENGINE,
        F.observation("mgo-pressure-robie", "exp-1", identity, Decimal("4")),
        pure_phase=pure_phase,
    )
    assert seen == [(1000.0, 1.0), (298.15, 1.0)]
    assert attempt.refusal_reason is None
    assert attempt.value == Decimal("4")
    pressure_notices = [
        notice
        for notice in attempt.notices
        if "standard-pressure-assumed" in notice.reason
    ]
    assert len(pressure_notices) == 1
    notice = pressure_notices[0]
    assert notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
    assert notice.authority is Authority.BRIDGE
    assert notice.band == "1 bar"
    assert notice.original == Decimal("4.008")
    assert "term=engine-V" in notice.reason
    assert "pressure_bar=1" in notice.reason


def test_unknown_condensed_pressure_uses_stated_volume_bound() -> None:
    identity = _mgo_enthalpy_identity(State.unknown("source does not state pressure"))

    class _Props:
        def __init__(self, enthalpy: float) -> None:
            self.formula = "MgO"
            self.H_J_mol = enthalpy
            self.Cp_J_K_mol = 37.0
            self.S_J_K_mol = 26.0
            self.absences = ()
            self.warnings = ()

    def pure_phase(_engine, _symbol, temperature_K, _pressure_bar):
        return _Props(5000.0 if abs(temperature_K - 1000.0) < 1e-9 else 1000.0)

    attempt = predict_thermo_attempt(
        Engine.MAGEMIN,
        F.observation("mgo-pressure-stated", "exp-1", identity, Decimal("4")),
        pure_phase=pure_phase,
    )
    assert attempt.refusal_reason is None
    assert attempt.value == Decimal("4")
    notice = next(notice for notice in attempt.notices if "standard-pressure-assumed" in notice.reason)
    assert notice.original == Decimal("4")
    assert "term=stated-V" in notice.reason
    assert ":P_bar=1:assumed" in attempt.call_evidence


def test_stated_pressure_is_not_replaced_with_one_bar() -> None:
    identity = _mgo_enthalpy_identity(State.of(Decimal("200000")))
    seen = []

    class _Props:
        def __init__(self, enthalpy: float) -> None:
            self.formula = "MgO"
            self.H_J_mol = enthalpy
            self.Cp_J_K_mol = 37.0
            self.S_J_K_mol = 26.0
            self.absences = ()
            self.warnings = ()

    def pure_phase(_engine, _symbol, temperature_K, pressure_bar):
        seen.append(pressure_bar)
        return _Props(5000.0 if abs(temperature_K - 1000.0) < 1e-9 else 1000.0)

    attempt = predict_thermo_attempt(
        Engine.THERMOENGINE,
        F.observation("mgo-pressure-2bar", "exp-1", identity, Decimal("4")),
        pure_phase=pure_phase,
    )
    assert seen == [2.0, 2.0]
    assert attempt.value == Decimal("4")
    assert attempt.notices == ()


def test_cp_and_s_pressure_notices_omit_the_enthalpy_bound() -> None:
    """The V·dP figure is an enthalpy. Cp and S keep the 1 bar call only."""

    class _Props:
        formula = "MgO"
        Cp_J_K_mol = 40.0
        H_J_mol = 1000.0
        S_J_K_mol = 26.0
        volume_m3_mol = 1.0e-5
        absences = ()
        warnings = ()

    def pure_phase(_engine, _symbol, temperature_K, pressure_bar):
        assert temperature_K == 1000.0
        assert pressure_bar == 1.0
        return _Props()

    for quantity, printed in ((Quantity.CP, Decimal("40.0")), (Quantity.S, Decimal("26.0"))):
        identity = replace(
            _pure_phase_identity(quantity),
            standard_pressure_Pa=State.unknown("source does not state pressure"),
        )
        attempt = predict_thermo_attempt(
            Engine.THERMOENGINE,
            F.observation(f"mgo-{quantity.value}-pressure", "exp-1", identity, printed),
            pure_phase=pure_phase,
        )
        assert attempt.refusal_reason is None
        assert attempt.value == printed
        notice = next(
            item for item in attempt.notices if "standard-pressure-assumed" in item.reason
        )
        assert notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        assert "pressure_bar=1" in notice.reason
        assert "bound_J_mol_per_bar" not in notice.reason
        assert "term=omitted" in notice.reason
        assert notice.original is None


def test_gas_unknown_pressure_still_refuses() -> None:
    identity = F.oxide_identity(
        "MgO",
        Phase.G,
        T_K=Decimal("1000"),
        per=PerBasis.MOL_SPECIES,
        metal_formula="Mg",
    )
    identity = replace(
        identity,
        quantity=Quantity.CP,
        standard_pressure_Pa=State.unknown("source does not state pressure"),
    )
    calls = []

    def pure_phase(*_args):
        calls.append(_args)
        raise AssertionError("gas must not be evaluated at an assumed 1 bar")

    attempt = predict_thermo_attempt(
        Engine.THERMOENGINE,
        F.observation("mgo-gas-pressure", "exp-1", identity, Decimal("4")),
        pure_phase=pure_phase,
    )
    assert calls == []
    assert attempt.value is None
    assert attempt.notices == ()
    assert attempt.refusal_reason is RefusalReason.UNSUPPORTED
    assert attempt.refusal_detail["reason"] == "pure-phase-is-crystal-only"


def test_unstated_crystal_pressure_scores_on_census_and_residual(monkeypatch) -> None:
    """The 1 bar rule has one owner, so census and compile_residual keep the attempt.

    The printed value and the engine value are both 4 kJ/mol. The V·dP
    bound stays on the notice. ``bar_to_pa("1")`` is the stated-pressure
    converter, not a second copy of the assumption.
    """

    from simulator.battery import compilation_tier
    from simulator.battery.compilation_tier import _prediction_from_attempt
    from simulator.battery.score import compile_residual

    unknown = replace(
        _pure_phase_identity(Quantity.H_MINUS_H298),
        standard_pressure_Pa=State.unknown("source does not state pressure"),
        subtype=State.of("H(T)-H(298.15 K)"),
    )
    one_bar = replace(unknown, standard_pressure_Pa=State.of(bar_to_pa("1")))
    two_bar = replace(unknown, standard_pressure_Pa=State.of(bar_to_pa("2")))
    assert assumed_crystal_standard_pressure_Pa(unknown) == bar_to_pa("1")
    assert assumed_crystal_standard_pressure_Pa(one_bar) is None
    assert identity_equal(unknown, unknown).kind is IdentityEqualKind.EQUAL
    assert identity_equal(unknown, one_bar).kind is IdentityEqualKind.EQUAL
    mismatch = identity_equal(unknown, two_bar)
    assert mismatch.kind is IdentityEqualKind.IDENTITY_MISMATCH
    assert mismatch.fields == ("standard_pressure_Pa",)
    missing = replace(unknown, standard_pressure_Pa=None)
    assert identity_equal(missing, one_bar).kind is IdentityEqualKind.EQUAL
    for quantity in (Quantity.CP, Quantity.S):
        row = replace(
            _pure_phase_identity(quantity),
            standard_pressure_Pa=State.unknown("source does not state pressure"),
        )
        assert assumed_crystal_standard_pressure_Pa(row) == bar_to_pa("1")
        assert identity_equal(row, row).kind is IdentityEqualKind.EQUAL

    observation = F.observation(
        "mgo-h-unknown-pressure",
        "exp-1",
        unknown,
        Decimal("4"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    calls = []

    class _Props:
        def __init__(self, enthalpy: float) -> None:
            self.formula = "MgO"
            self.H_J_mol = enthalpy
            self.Cp_J_K_mol = 37.0
            self.S_J_K_mol = 26.0
            self.absences = ()
            self.warnings = ()

    def pure_phase(_engine, _symbol, temperature_K, pressure_bar):
        calls.append((temperature_K, pressure_bar))
        enthalpy = 1000.0 if abs(temperature_K - 298.15) < 1e-6 else 5000.0
        return _Props(enthalpy)

    attempt = predict_thermo_attempt(
        Engine.THERMOENGINE,
        observation,
        pure_phase=pure_phase,
    )
    assert calls == [(1000.0, 1.0), (298.15, 1.0)]
    assert attempt.refusal_reason is None
    assert attempt.value == Decimal("4")
    assert any("standard-pressure-assumed" in notice.reason for notice in attempt.notices)

    calls.clear()
    monkeypatch.setattr(compilation_tier, "default_pure_phase", pure_phase)
    result = compilation_tier.compilation_tier_census(
        _context(observation),
        engines=(Engine.THERMOENGINE,),
        invoke_pure_phase=True,
        audit_compile_residual=False,
    )
    row = next(
        item for item in result["rows"] if item["quantity"] == Quantity.H_MINUS_H298.value
    )
    assert row["numeric"] > 0
    assert calls == [(1000.0, 1.0), (298.15, 1.0)]
    assert "identity_unknown:identity_equal" not in row["refused"]

    prediction = _prediction_from_attempt(Engine.THERMOENGINE, observation, attempt)
    residual, _candidate = compile_residual(
        observation,
        Engine.THERMOENGINE,
        context=_context(observation),
        comparison_ids=set(),
        predict=lambda _engine, _obs, **_kwargs: prediction,
    )
    assert residual.refusal is None
    assert residual.status is not ResidualStatus.REFUSED
    assert residual.numeric is not None
    assert residual.numeric.value == Decimal("0")
    assert any(
        "standard-pressure-assumed" in notice.reason for notice in residual.notices
    )


def test_unstated_gas_entropy_pressure_compares_as_one_bar() -> None:
    unknown = replace(
        F.o2_identity(T_K=Decimal("298.15")),
        quantity=Quantity.S,
        reaction=State.not_applicable("not a formation quantity"),
        formation_elements=State.not_applicable("not a formation quantity"),
        standard_pressure_Pa=State.unknown("source does not state pressure"),
    )
    one_bar = replace(unknown, standard_pressure_Pa=State.of(bar_to_pa("1")))
    two_bar = replace(unknown, standard_pressure_Pa=State.of(bar_to_pa("2")))

    assert assumed_gas_entropy_standard_pressure_Pa(unknown) == bar_to_pa("1")
    assert assumed_gas_entropy_standard_pressure_Pa(one_bar) is None
    assert identity_equal(unknown, unknown).kind is IdentityEqualKind.EQUAL
    assert identity_equal(unknown, one_bar).kind is IdentityEqualKind.EQUAL
    mismatch = identity_equal(unknown, two_bar)
    assert mismatch.kind is IdentityEqualKind.IDENTITY_MISMATCH
    assert mismatch.fields == ("standard_pressure_Pa",)


def test_liquid_glass_and_formation_unknown_pressure_stay_unknown() -> None:
    """Liquid and glass are condensed, and the engines still refuse them first."""

    calls = []

    def pure_phase(*_args):
        calls.append(_args)
        raise AssertionError("liquid and glass are not evaluated at an assumed 1 bar")

    for phase in (Phase.L, Phase.GLASS):
        identity = _pure_standard_identity(
            F.oxide_identity(
                "MgO",
                phase,
                T_K=Decimal("1000"),
                per=PerBasis.MOL_SPECIES,
                metal_formula="Mg",
            ),
            Quantity.CP,
        )
        identity = replace(
            identity,
            standard_pressure_Pa=State.unknown("source does not state pressure"),
        )
        assert assumed_crystal_standard_pressure_Pa(identity) is None
        outcome = identity_equal(identity, identity)
        assert outcome.kind is IdentityEqualKind.IDENTITY_UNKNOWN
        assert "standard_pressure_Pa" in outcome.fields
        attempt = predict_thermo_attempt(
            Engine.THERMOENGINE,
            F.observation(f"mgo-{phase.value}-pressure", "exp-1", identity, Decimal("4")),
            pure_phase=pure_phase,
        )
        assert attempt.value is None
        assert attempt.notices == ()
        assert attempt.refusal_detail["reason"] == "pure-phase-is-crystal-only"
    assert calls == []

    gas = replace(
        _pure_standard_identity(
            F.oxide_identity(
                "MgO",
                Phase.G,
                T_K=Decimal("1000"),
                per=PerBasis.MOL_SPECIES,
                metal_formula="Mg",
            ),
            Quantity.CP,
        ),
        standard_pressure_Pa=State.unknown("source does not state pressure"),
    )
    gas_equal = identity_equal(gas, gas)
    assert assumed_crystal_standard_pressure_Pa(gas) is None
    assert gas_equal.kind is IdentityEqualKind.IDENTITY_UNKNOWN
    assert "standard_pressure_Pa" in gas_equal.fields

    formation = replace(
        F.oxide_identity(
            "MgO",
            Phase.CR,
            T_K=Decimal("1000"),
            per=PerBasis.MOL_SPECIES,
            metal_formula="Mg",
            polymorph=Polymorph.PERICLASE.value,
        ),
        standard_pressure_Pa=State.unknown("source does not state pressure"),
    )
    assert quantity_token(formation) is Quantity.DELTA_FG
    assert assumed_crystal_standard_pressure_Pa(formation) is None
    formed = identity_equal(formation, formation)
    assert formed.kind is IdentityEqualKind.IDENTITY_UNKNOWN
    assert "standard_pressure_Pa" in formed.fields


def test_failed_enthalpy_call_at_t_ref_is_named_on_the_cp_fallback() -> None:
    """A raised H call at T_ref stays on the Cp·ΔT value and says so.

    A successful call that simply has no H is the same number and does not
    use that sentence. No Cp and a raised call still refuse, with the
    failure on the refusal detail.
    """

    identity = F.oxide_identity(
        "MgO",
        Phase.CR,
        T_K=Decimal("1000"),
        per=PerBasis.MOL_SPECIES,
        metal_formula="Mg",
        polymorph=Polymorph.PERICLASE.value,
    )
    identity = replace(
        identity,
        quantity=Quantity.H_MINUS_H298,
        subtype=State.of("H(T)-H(298 K)"),
    )
    observation = F.observation("mgo-tref-fail", "exp-1", identity, Decimal("4"))

    class _Props:
        def __init__(self, enthalpy, heat_capacity) -> None:
            self.formula = "MgO"
            self.H_J_mol = enthalpy
            self.Cp_J_K_mol = heat_capacity
            self.S_J_K_mol = 26.0
            self.absences = ()
            self.warnings = ()

    def at_temperature(temperature_K: float, *, fail: bool, with_cp: bool):
        if abs(temperature_K - 298.0) < 1e-9:
            if fail:
                raise RuntimeError("t-ref down")
            return _Props(None, None)
        if abs(temperature_K - 298.15) < 1e-9:
            return _Props(1000.0, 40.0 if with_cp else None)
        return _Props(5000.0, None)

    quiet = predict_thermo_attempt(
        Engine.MAGEMIN,
        observation,
        pure_phase=lambda engine, symbol, temperature_K, pressure_bar: at_temperature(
            temperature_K, fail=False, with_cp=True
        ),
    )
    failed = predict_thermo_attempt(
        Engine.MAGEMIN,
        observation,
        pure_phase=lambda engine, symbol, temperature_K, pressure_bar: at_temperature(
            temperature_K, fail=True, with_cp=True
        ),
    )
    assert quiet.refusal_reason is None
    assert failed.refusal_reason is None
    assert failed.value == quiet.value
    assert quiet.notices[0].original == failed.notices[0].original
    assert "term=engine-Cp" in quiet.notices[0].reason
    assert "after a failed H call" not in quiet.notices[0].reason
    assert "term=engine-Cp after a failed H call" in failed.notices[0].reason
    assert "RuntimeError: t-ref down" in failed.notices[0].reason

    refused = predict_thermo_attempt(
        Engine.MAGEMIN,
        observation,
        pure_phase=lambda engine, symbol, temperature_K, pressure_bar: at_temperature(
            temperature_K, fail=True, with_cp=False
        ),
    )
    assert refused.value is None
    assert refused.notices == ()
    assert refused.refusal_reason is RefusalReason.UNSUPPORTED
    assert refused.refusal_detail["reason"] == "pure-phase-enthalpy-anchor-no-H-or-Cp"
    assert refused.refusal_detail["H_call_at_T_ref"] == "failed"
    assert refused.refusal_detail["H_call_detail"] == "RuntimeError: t-ref down"


def test_enthalpy_anchor_without_h_or_cp_refuses_typed() -> None:
    identity = F.oxide_identity(
        "MgO",
        Phase.CR,
        T_K=Decimal("1000"),
        per=PerBasis.MOL_SPECIES,
        metal_formula="Mg",
        polymorph=Polymorph.PERICLASE.value,
    )
    identity = replace(
        identity,
        quantity=Quantity.H_MINUS_H298,
        subtype=State.of("H(T)-H(298 K)"),
    )

    class _Props:
        def __init__(self, enthalpy) -> None:
            self.formula = "MgO"
            self.H_J_mol = enthalpy
            self.Cp_J_K_mol = None
            self.S_J_K_mol = None
            self.absences = ()
            self.warnings = ()

    def pure_phase(_engine, _symbol, temperature_K, _pressure_bar):
        if abs(temperature_K - 298.0) < 1e-9:
            return _Props(None)
        if abs(temperature_K - 298.15) < 1e-9:
            return _Props(1000.0)
        return _Props(5000.0)

    attempt = predict_thermo_attempt(
        Engine.MAGEMIN,
        F.observation("mgo-anchor-no-cp", "exp-1", identity, Decimal("4")),
        pure_phase=pure_phase,
    )
    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.UNSUPPORTED
    assert attempt.refusal_detail["reason"] == "pure-phase-enthalpy-anchor-no-H-or-Cp"


def test_compilation_tier_is_beside_measured_and_same_source_is_flagged() -> None:
    experiment = F.tabulation_experiment()
    identity = _na2o_liquid()
    reference = F.observation(
        "na2o-janaf",
        experiment.experiment_id,
        identity,
        _PRINTED_DFG,
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        admission=AdmissionStatus.PENDING,
        source_id="nist-janaf-4th",
    )
    ctx = _context(reference)
    residual, candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=ctx,
        comparison_ids=set(),
    )
    assert reference.evidence.class_.value is EvidenceClass.COMPILATION_ASSESSED
    assert reference.admission.status is AdmissionStatus.PENDING
    assert residual.score_eligible is False
    assert "reference_measured_evidence" in residual.exclusions
    assert residual.numeric is not None
    assert residual.numeric.unit == "kJ_per_declared_mol_basis"
    assert residual.numeric.operation.value == "absolute"
    assert residual.source_relation is SourceRelation.SAME_INPUT
    assert residual.status is ResidualStatus.NO_BAND
    assert any(
        notice.kind is NoticeKind.DERIVATION_USES_COMPILATION
        and "nist-janaf-4th" in notice.reason
        and "none" in notice.reason
        for notice in residual.notices
    )
    assert candidate is not None
    assert candidate.evidence.class_.value is EvidenceClass.ENGINE_PREDICTION
    assert comparison_candidates(ctx) == ()

    pankratz_work = replace(F.work("pankratz-work"), source_ids=("pankratz-work",))
    janaf_work = replace(
        F.work("janaf-work"),
        source_ids=("janaf-work", "janaf-4th", "nist-webbook", "nasa-glenn"),
    )
    janaf_exp = F.tabulation_experiment(experiment_id="janaf-exp", work_id="janaf-work")
    pank_exp = F.tabulation_experiment(experiment_id="pank-exp", work_id="pankratz-work")
    janaf_row = replace(reference, observation_id="janaf-row", experiment_id="janaf-exp")
    pank_row = replace(
        reference,
        observation_id="pank-row",
        experiment_id="pank-exp",
        source_id="pankratz-1984",
    )
    independent_ctx = ScoreContext(
        works={janaf_work.work_id: janaf_work, pankratz_work.work_id: pankratz_work},
        experiments={
            janaf_exp.experiment_id: janaf_exp,
            pank_exp.experiment_id: pank_exp,
        },
        observations={
            janaf_row.observation_id: janaf_row,
            pank_row.observation_id: pank_row,
        },
        hostname="test",
    )
    independent, _ = compile_residual(
        pank_row,
        Engine.INTERNAL_ANALYTICAL,
        context=independent_ctx,
        comparison_ids=set(),
    )
    assert independent.source_relation is SourceRelation.INDEPENDENT
    assert independent.score_eligible is False
    assert independent.numeric is not None
    assert independent.status is ResidualStatus.NO_BAND
    assert all(
        notice.kind is not NoticeKind.DERIVATION_USES_COMPILATION
        for notice in independent.notices
    )

    both = replace(
        independent_ctx,
        observations={
            reference.observation_id: reference,
            pank_row.observation_id: pank_row,
        },
        experiments={
            **independent_ctx.experiments,
            experiment.experiment_id: experiment,
        },
        origins={
            reference.observation_id: "compilations-janaf/janaf-Na.yaml",
            pank_row.observation_id: "compilations-pankratz-1984-usbm-b677.yaml",
        },
    )
    report = render_score_report(
        (residual, independent),
        context=both,
        engines=(Engine.INTERNAL_ANALYTICAL,),
    )
    assert "## Measured tier" in report
    assert "## Compilation tier" in report
    assert "never added" in report
    compilation_report = report.split("## Compilation tier", 1)[1].split(
        "## Refusal census", 1
    )[0]
    assert "implementation fidelity, not" in compilation_report
    assert (
        "| compilation | rail | engine | relation | quantity | unit | n | signed median residual | MAD | bias-to-scatter ratio | max |residual| | median abs residual | "
        "RMS residual | band value | band kind | band source n | no-band reason | in-band | "
        "out-of-band | n no band | n same-source |"
    ) in compilation_report
    assert (
        f"`compilations-janaf` | `delta_fG` | 1 | 1 | 0 | 0 | "
        f"{abs(residual.numeric.value)}"
    ) in compilation_report
    summary = next(
        row
        for row in compilation_report.splitlines()
        if row.startswith(
            "| compilations-janaf | thermochemistry | internal-analytical | same_input | delta_fG |"
        )
    )
    summary_cells = [cell.strip() for cell in summary.strip("|").split("|")]
    assert "|residual| ≤ ticket line." in compilation_report
    assert summary_cells[5] == "kJ/mol"
    assert summary_cells[6] == "1"
    assert summary_cells[7] == str(residual.numeric.value)
    assert summary_cells[17:] == ["no_band in-band=0", "no_band out-of-band=0", "1", "1"]
    assert compilation_family("ATcT.yaml", None) == "ATcT"
    measured = [
        row
        for row in headline_rows((residual, independent), context=both)
        if row["rail"] == "thermochemistry" and row["engine"] == "internal-analytical"
    ]
    assert measured[0]["n_candidates"] == 0
    assert measured[0]["n_refused"] == 0
    assert measured[0]["n_scored"] == 0
    assert "| internal-analytical | 2 |" in report


def test_unknown_relation_keeps_residual_without_band() -> None:
    from simulator.battery.records import Execution
    from simulator.battery.score import EnginePrediction

    experiment = F.tabulation_experiment()
    reference = F.observation(
        "ledger-row",
        experiment.experiment_id,
        _na2o_liquid(),
        _PRINTED_DFG,
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="nist-janaf-4th",
    )
    ctx = _context(
        reference,
        origins={reference.observation_id: "gibbs_battery_residual_ledger.yaml"},
    )
    residual, _ = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=ctx,
        comparison_ids={reference.observation_id},
        predict=lambda engine, obs, **kwargs: EnginePrediction(
            engine=engine,
            channel="internal-analytical",
            execution=Execution(ExecutionState.PRODUCED, "test prediction"),
            value=_PRINTED_DFG,
            unit="kJ_per_declared_mol_basis",
            authority=Authority.CERTIFIED,
            coefficient_sources=("nasa-cea-thermo",),
            lineage_complete=True,
            identity=obs.identity,
        ),
    )
    assert residual.source_relation is SourceRelation.UNKNOWN
    assert residual.status is ResidualStatus.NO_BAND
    assert residual.numeric is not None
    assert residual.numeric.decision_band is None


def test_out_of_range_reaction_is_not_formation_gibbs() -> None:
    identity = F.oxide_identity(
        "K2O",
        Phase.CR,
        T_K=Decimal("298.15"),
        per=PerBasis.MOL_SPECIES,
        metal_formula="K",
        nu_metal=Fraction(4),
        nu_o2=Fraction(1),
        polymorph="beta",
    )
    identity = replace(
        identity,
        species=replace(identity.species, polymorph=State.unknown("no polymorph named")),
    )
    printed = Decimal("-322.094")
    observation = F.observation(
        "k2o-298",
        "exp-1",
        identity,
        printed,
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    attempt = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, observation)
    assert attempt.value is None
    assert attempt.refusal_detail["reason"] == "ellingham-formation-outside-segment"
    ctx = _context(
        observation,
        origins={observation.observation_id: "compilations-janaf/janaf-K.yaml"},
    )
    residual, _candidate = compile_residual(
        observation,
        Engine.INTERNAL_ANALYTICAL,
        context=ctx,
        comparison_ids=set(),
    )
    assert residual.numeric is None
    assert residual.status is ResidualStatus.REFUSED
    report = render_score_report(
        (residual,),
        context=ctx,
        engines=(Engine.INTERNAL_ANALYTICAL,),
    )
    census = report.split("## Refusal census", 1)[1].split("## Admission", 1)[0]
    assert "ellingham-formation-outside-segment" not in census
    assert "| internal-analytical | 1 | 0 | 1 | 0 |" in report
    beta = F.oxide_identity(
        "Na2O",
        Phase.CR,
        T_K=Decimal("1100"),
        per=PerBasis.MOL_SPECIES,
        metal_formula="Na",
        nu_metal=Fraction(4),
        nu_o2=Fraction(1),
        polymorph="beta",
    )
    in_band = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation("na2o-beta", "exp-1", beta, Decimal("-267.206")),
    )
    assert in_band.value is not None
    assert abs(in_band.value - Decimal("-267.206")) < Decimal("0.001")
    alumina = F.oxide_identity(
        "Al2O3",
        Phase.L,
        T_K=Decimal("2900"),
        per=PerBasis.MOL_SPECIES,
        metal_formula="Al",
        nu_metal=Fraction(4, 3),
        nu_o2=Fraction(1),
    )
    past_end = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation("al2o3-2900", "exp-1", alumina, Decimal("-754.429")),
    )
    assert past_end.value is None
    assert past_end.refusal_detail["reason"] == "ellingham-formation-outside-segment"


# t-1468. same_phase rows are a same-phase continuation of the nearest
# segment and predict-and-flag. The others cross a transition, or sit on
# the CaO melting endpoint, and stay refused.
_OUTSIDE_SEGMENT_PIN = (
    # formula, phase, T, polymorph, metal, range, phase fragment, same_phase
    ("CaO", Phase.CR, "1000", None, "Ca", (1100.0, 1115.0), "Ca(s)", True),
    ("CaO", Phase.CR, "3100", None, "Ca", (2400.0, 2600.0), "Ca(g)", True),
    ("CaO", Phase.CR, "800", None, "Ca", (1100.0, 1115.0), "Ca(s)", True),
    ("Al2O3", Phase.CR, "1000", "alpha", "Al", (1100.0, 2100.0), "Al(l)", True),
    ("Al2O3", Phase.L, "2700", None, "Al", (2327.0, 2600.0), "Al2O3(l)", True),
    ("FeO", Phase.L, "3100", None, "Fe", (1809.0, 2600.0), "Fe(l)", True),
    ("MgO", Phase.CR, "1000", None, "Mg", (1100.0, 1300.0), "Mg(l)", True),
    ("MgO", Phase.CR, "3100", None, "Mg", (2000.0, 2600.0), "Mg(g)", True),
    ("TiO2", Phase.CR, "1000", "rutile", "Ti", (1100.0, 1166.0), "Ti(alpha)", True),
    ("TiO2", Phase.L, "3600", None, "Ti", (2130.0, 2600.0), "TiO2(l)", True),
    ("SiO2", Phase.L, "3500", None, "Si", (2500.0, 2600.0), "Si(l)", True),
    ("Na2O", Phase.L, "3100", None, "Na", (2900.0, 3000.0), "Na(g)", True),
    ("Cr2O3", Phase.CR, "400", None, "Cr", (1100.0, 2130.0), "Cr(s)", True),
    ("NiO", Phase.CR, "700", None, "Ni", (1100.0, 1728.0), "Ni(s)", True),
    ("MnO", Phase.CR, "1000", None, "Mn", (1100.0, 1360.0), "Mn(beta,s)", True),
    # Crossing a transition, or the CaO melting endpoint, stays refused.
    ("CaO", Phase.CR, "3200", None, "Ca", (2400.0, 2600.0), "Ca(g)", False),
    ("CaO", Phase.CR, "700", None, "Ca", (1100.0, 1115.0), "Ca(s)", False),
    ("Al2O3", Phase.CR, "900", "alpha", "Al", (1100.0, 2100.0), "Al(l)", False),
    ("Al2O3", Phase.L, "2800", None, "Al", (2327.0, 2600.0), "Al2O3(l)", False),
    ("FeO", Phase.CR, "1000", None, "Fe", (1100.0, 1184.0), "Fe(alpha)", False),
    ("MgO", Phase.CR, "900", None, "Mg", (1100.0, 1300.0), "Mg(l)", False),
    ("MgO", Phase.CR, "3200", None, "Mg", (2000.0, 2600.0), "Mg(g)", False),
    ("K2O", Phase.CR, "1000", None, "K", (1100.0, 1300.0), "K(g)", False),
    ("Cr2O3", Phase.CR, "300", None, "Cr", (1100.0, 2130.0), "Cr(s)", False),
    ("NiO", Phase.CR, "600", None, "Ni", (1100.0, 1728.0), "Ni(s)", False),
    ("MnO", Phase.CR, "900", None, "Mn", (1100.0, 1360.0), "Mn(beta,s)", False),
    ("SiO2", Phase.L, "3600", None, "Si", (2500.0, 2600.0), "Si(l)", False),
    ("TiO2", Phase.L, "3700", None, "Ti", (2130.0, 2600.0), "TiO2(l)", False),
    ("ZrO2", Phase.CR, "2700", "ii", "Zr", (2125.0, 2600.0), "Zr(L)", False),
)

# Metal phase on the segment the same-phase rows continue. The factory
# default is liquid, which is a different reaction for a solid or gas segment.
_SAME_PHASE_METAL = {
    ("CaO", "1000"): Phase.CR,
    ("CaO", "3100"): Phase.G,
    ("CaO", "800"): Phase.CR,
    ("Al2O3", "1000"): Phase.L,
    ("Al2O3", "2700"): Phase.L,
    ("FeO", "3100"): Phase.L,
    ("MgO", "1000"): Phase.L,
    ("MgO", "3100"): Phase.G,
    ("TiO2", "1000"): Phase.CR,
    ("TiO2", "3600"): Phase.L,
    ("SiO2", "3500"): Phase.L,
    ("Na2O", "3100"): Phase.G,
    ("Cr2O3", "400"): Phase.CR,
    ("NiO", "700"): Phase.CR,
    ("MnO", "1000"): Phase.CR,
}


@pytest.mark.parametrize(
    ("formula", "phase", "temperature", "polymorph", "metal", "segment", "fragment", "same_phase"),
    _OUTSIDE_SEGMENT_PIN,
    ids=[
        f"{formula}-{temperature}-{'same' if same else 'cross'}"
        for formula, _phase, temperature, _poly, _metal, _segment, _fragment, same in _OUTSIDE_SEGMENT_PIN
    ],
)
def test_outside_segment_refusals_are_pinned(
    formula: str,
    phase: Phase,
    temperature: str,
    polymorph: str | None,
    metal: str,
    segment: tuple[float, float],
    fragment: str,
    same_phase: bool,
) -> None:
    """Same-phase rows predict and flag. A phase crossing stays refused."""

    # Generic crystal products match any identity polymorph. The factory
    # requires a value on a crystal polymorph axis.
    crystal_polymorph = polymorph
    if phase is Phase.CR and crystal_polymorph is None:
        crystal_polymorph = "crystalline"
    identity = F.oxide_identity(
        formula,
        phase,
        T_K=Decimal(temperature),
        per=PerBasis.MOL_SPECIES,
        metal_formula=metal,
        metal_phase=_SAME_PHASE_METAL.get((formula, temperature), Phase.L),
        polymorph=crystal_polymorph,
    )
    attempt = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation(
            f"{formula}-{temperature}",
            "exp-1",
            identity,
            Decimal("0"),
            evidence=EvidenceClass.COMPILATION_ASSESSED,
            source_id="nist-janaf-4th",
        ),
    )
    if not same_phase:
        assert attempt.value is None
        assert attempt.notices == ()
        assert attempt.authority is Authority.REFUSED
        assert attempt.refusal_detail["reason"] == "ellingham-formation-outside-segment"
        assert attempt.refusal_detail["segment_range_K"] == [segment[0], segment[1]]
        assert fragment in str(attempt.refusal_detail["phase_basis"])
        return
    extension = ellingham_same_phase_extension(metal, float(temperature))
    assert extension is not None
    assert attempt.value is not None
    assert attempt.authority is Authority.EXTRAPOLATED
    assert attempt.refusal_reason is None
    assert len(attempt.notices) == 1
    notice = attempt.notices[0]
    assert notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
    assert notice.authority is Authority.EXTRAPOLATED
    assert notice.reason == extension["notice_reason"]
    assert notice.band == str(segment)
    assert "authority=extrapolated" in notice.reason
    assert "extension_distance_K=" in notice.reason
    assert "original_refusal_reason=ellingham-formation-outside-segment" in notice.reason
    assert fragment in extension["phase_basis"]
    if formula == "CaO" and temperature == "1000":
        # Hand: -1269.498 - 1000*(-0.208094545) = -1061.403455 kJ/mol O2.
        # Divided by 2 mol CaO per mol O2: -530.7017275. The battery builds
        # Decimal(str(float)), which keeps one binary residue.
        assert attempt.value == Decimal("-530.70172750000005")
        log_attempt = predict_thermo_attempt(
            Engine.INTERNAL_ANALYTICAL,
            F.observation(
                f"{formula}-{temperature}-logk",
                "exp-1",
                replace(identity, quantity=Quantity.LOG10_KF),
                Decimal("0"),
                evidence=EvidenceClass.COMPILATION_ASSESSED,
                source_id="nist-janaf-4th",
            ),
        )
        assert log_attempt.value == log10K_from_delta_fG_kJ_mol(
            attempt.value,
            Decimal(temperature),
        )


def _cao_3100_attempt(
    metal_phase: Phase,
    pressure_Pa: Decimal,
    quantity: Quantity,
    *,
    oxide_phase: Phase | None = None,
):
    identity = F.cao_identity(
        Phase.CR,
        T_K=Decimal("3100"),
        metal_phase=metal_phase,
        per=PerBasis.MOL_SPECIES,
        p_std=pressure_Pa,
    )
    if oxide_phase is not None:
        reaction = identity.reaction.value
        terms = tuple(
            replace(
                term,
                species=replace(term.species, phase=oxide_phase),
            )
            if term.coefficient > 0 and term.species.formula == "CaO"
            else term
            for term in reaction.terms
        )
        identity = replace(identity, reaction=State.of(replace(reaction, terms=terms)))
    return predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation(
            "cao-3100-phase",
            "exp-1",
            replace(identity, quantity=quantity),
            Decimal("0"),
        ),
    )


@pytest.mark.parametrize(
    ("quantity", "pressure_Pa"),
    [
        (Quantity.DELTA_FG, Decimal("100000")),
        (Quantity.DELTA_FG, Decimal("101325")),
        (Quantity.LOG10_KF, Decimal("100000")),
        (Quantity.LOG10_KF, Decimal("101325")),
    ],
    ids=["delta_fG-1bar", "delta_fG-1atm", "log10_Kf-1bar", "log10_Kf-1atm"],
)
def test_extension_matches_the_requested_reaction_phases(
    quantity: Quantity,
    pressure_Pa: Decimal,
) -> None:
    """A same-phase extension is refused when the requested metal or oxide
    phase is not the segment's phase, at the fit pressure and at 1 atm.
    """

    gas = _cao_3100_attempt(Phase.G, pressure_Pa, quantity)
    assert gas.value is not None
    assert gas.authority is Authority.EXTRAPOLATED
    assert gas.refusal_reason is None
    bar_gibbs = _cao_3100_attempt(Phase.G, Decimal("100000"), Quantity.DELTA_FG)
    if pressure_Pa == Decimal("100000"):
        gibbs = bar_gibbs.value
    else:
        shift = standard_pressure_delta_g_kJ_per_mol(
            Fraction(-3, 2),
            Decimal("3100"),
            Decimal("100000"),
            Decimal("101325"),
        )
        gibbs = bar_gibbs.value + shift
    if quantity is Quantity.DELTA_FG:
        assert gas.value == gibbs
    else:
        assert gas.value == log10K_from_delta_fG_kJ_mol(gibbs, Decimal("3100"))

    for metal_phase in (Phase.CR, Phase.L):
        refused = _cao_3100_attempt(metal_phase, pressure_Pa, quantity)
        assert refused.value is None
        assert refused.refusal_reason is RefusalReason.IDENTITY_MISMATCH
        assert refused.refusal_detail["reason"] == (
            "identity-mismatch-element-reference-phase"
        )
        assert refused.refusal_detail["element"] == "Ca"
        assert refused.refusal_detail["cell_phase"] == metal_phase.value
        assert refused.refusal_detail["segment_phase"] == Phase.G.value

    oxide = _cao_3100_attempt(
        Phase.G,
        pressure_Pa,
        quantity,
        oxide_phase=Phase.L,
    )
    assert oxide.value is None
    assert oxide.refusal_reason is RefusalReason.IDENTITY_MISMATCH
    assert oxide.refusal_detail["element"] == "CaO"
    assert oxide.refusal_detail["cell_phase"] == Phase.L.value
    assert oxide.refusal_detail["segment_phase"] == Phase.CR.value


def test_extension_refuses_a_known_mismatch_beside_an_unknown_term() -> None:
    """An unknown O2 phase does not hide a metal phase the segment rejects."""

    identity = F.cao_identity(
        Phase.CR,
        T_K=Decimal("3100"),
        metal_phase=Phase.CR,
        per=PerBasis.MOL_SPECIES,
        p_std=Decimal("100000"),
    )
    reaction = identity.reaction.value
    terms = tuple(
        replace(
            term,
            species=replace(term.species, phase=State.unknown("not printed")),
        )
        if term.species.formula == "O2"
        else term
        for term in reaction.terms
    )
    refused = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation(
            "cao-3100-unknown-o2",
            "exp-1",
            replace(identity, reaction=State.of(replace(reaction, terms=terms))),
            Decimal("0"),
        ),
    )
    assert refused.value is None
    assert refused.refusal_reason is RefusalReason.IDENTITY_MISMATCH
    assert refused.refusal_detail["reason"] == "identity-mismatch-element-reference-phase"
    assert refused.refusal_detail["element"] == "Ca"
    assert refused.refusal_detail["cell_phase"] == Phase.CR.value
    assert refused.refusal_detail["segment_phase"] == Phase.G.value

    matched = F.cao_identity(
        Phase.CR,
        T_K=Decimal("3100"),
        metal_phase=Phase.G,
        per=PerBasis.MOL_SPECIES,
        p_std=Decimal("100000"),
    )
    matched_reaction = matched.reaction.value
    matched_terms = tuple(
        replace(
            term,
            species=replace(term.species, phase=State.unknown("not printed")),
        )
        if term.species.formula == "O2"
        else term
        for term in matched_reaction.terms
    )
    attempt = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation(
            "cao-3100-gas-unknown-o2",
            "exp-1",
            replace(
                matched,
                reaction=State.of(replace(matched_reaction, terms=matched_terms)),
            ),
            Decimal("0"),
        ),
    )
    assert attempt.value is not None
    assert attempt.authority is Authority.EXTRAPOLATED


def test_in_range_extension_leaves_the_element_basis_refusal() -> None:
    """1800 K is inside the Ca(g) segment, so no extension is offered.

    A crystal-Ca request at the fit pressure is the element-basis refusal.
    The extension does not answer it.
    """

    identity = F.cao_identity(
        Phase.CR,
        T_K=Decimal("1800"),
        metal_phase=Phase.CR,
        per=PerBasis.MOL_SPECIES,
        p_std=Decimal("100000"),
    )
    attempt = predict_thermo_attempt(
        Engine.INTERNAL_ANALYTICAL,
        F.observation("cao-1800-cr-bar", "exp-1", identity, Decimal("0")),
    )
    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.IDENTITY_MISMATCH
    assert attempt.refusal_detail["reason"] == (
        "identity-mismatch-element-reference-phase"
    )
    assert attempt.refusal_detail["element"] == "Ca"
    assert attempt.refusal_detail["cell_phase"] == Phase.CR.value
    assert attempt.refusal_detail["segment_phase"] == Phase.G.value
    assert ellingham_same_phase_extension("Ca", 1800.0) is None


def test_quoted_compilation_row_is_not_omitted() -> None:
    identity = replace(_na2o_liquid(), quantity=Quantity.DELTA_FH)
    quoted = F.observation(
        "quoted-dh",
        "exp-1",
        identity,
        Decimal("-2594.1"),
        evidence=EvidenceClass.QUOTED_ATTRIBUTED,
        source_id="hemingway-haas-robinson-1982-usgs-b1544",
    )
    origin = "compilations-hemingway-haas-robinson-1982-usgs-b1544/table.yaml"
    ctx = _context(quoted, origins={quoted.observation_id: origin})
    residual, _candidate = compile_residual(
        quoted,
        Engine.INTERNAL_ANALYTICAL,
        context=ctx,
        comparison_ids=set(),
    )
    assert residual.score_eligible is False
    report = render_score_report(
        (residual,),
        context=ctx,
        engines=(Engine.INTERNAL_ANALYTICAL,),
    )
    assert "`compilations-hemingway-haas-robinson-1982-usgs-b1544`" in report
    assert "`delta_fH`" in report
    measured = [
        row
        for row in headline_rows((residual,), context=ctx)
        if row["rail"] == "thermochemistry" and row["engine"] == "internal-analytical"
    ]
    assert measured[0]["n_candidates"] == 0
    assert measured[0]["n_refused"] == 0


def test_nasa_glenn_is_same_source_and_pankratz_bulletins_are_not() -> None:
    nasa_exp = F.tabulation_experiment(experiment_id="nasa-exp", work_id="nasa-work")
    janaf_work = replace(
        F.work("janaf-work"),
        source_ids=("janaf-work", "janaf-4th", "nist-webbook"),
    )
    nasa_work = replace(F.work("nasa-work"), source_ids=("nasa-work", "nasa-glenn"))
    row = F.observation(
        "nasa-row",
        nasa_exp.experiment_id,
        _na2o_liquid(),
        _PRINTED_DFG,
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nasa-glenn",
    )
    ctx = ScoreContext(
        works={janaf_work.work_id: janaf_work, nasa_work.work_id: nasa_work},
        experiments={nasa_exp.experiment_id: nasa_exp},
        observations={row.observation_id: row},
        hostname="test",
    )
    residual, _candidate = compile_residual(
        row,
        Engine.INTERNAL_ANALYTICAL,
        context=ctx,
        comparison_ids=set(),
    )
    assert residual.source_relation is SourceRelation.SAME_INPUT
    assert any(
        notice.kind is NoticeKind.DERIVATION_USES_COMPILATION for notice in residual.notices
    )


def test_pure_phase_value_is_not_reused_at_the_next_temperature(monkeypatch) -> None:
    from simulator.battery.compilation_tier import ThermoAttempt, compilation_tier_census

    calls: list[Decimal] = []

    def fake(engine, observation, **kwargs):
        del engine, kwargs
        temperature = observation.identity.temperature_K.value
        calls.append(temperature)
        if temperature <= 0:
            return ThermoAttempt(
                value=None,
                unit=None,
                authority=Authority.REFUSED,
                notices=(),
                refusal_reason=RefusalReason.IDENTITY_UNKNOWN,
                refusal_detail={"reason": "temperature-not-positive"},
                call_evidence="t0",
            )
        return ThermoAttempt(
            value=temperature,
            unit="J_per_declared_mol_basis_per_K",
            authority=Authority.BRIDGE,
            notices=(),
            refusal_reason=None,
            refusal_detail={},
            call_evidence=f"T={temperature}",
        )

    monkeypatch.setattr("simulator.battery.compilation_tier.predict_thermo_attempt", fake)
    identity = replace(
        _pure_phase_identity(),
        temperature_K=State.unknown("series"),
    )
    series = F.observation(
        "cp-series",
        "exp-1",
        identity,
        Decimal("0"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    series = replace(
        series,
        value=Value(
            ValueKind.SERIES,
            series=(
                (Decimal("0"), Decimal("0")),
                (Decimal("500"), Decimal("500")),
                (Decimal("1500"), Decimal("1500")),
            ),
        ),
    )
    ctx = _context(series)
    compilation_tier_census(
        ctx,
        engines=(Engine.MAGEMIN,),
        invoke_pure_phase=True,
        audit_compile_residual=False,
    )
    assert calls == [Decimal("0"), Decimal("500"), Decimal("1500")]
    calls.clear()
    compilation_tier_census(
        ctx,
        engines=(Engine.MAGEMIN,),
        invoke_pure_phase=False,
        audit_compile_residual=False,
    )
    assert calls == [Decimal("0"), Decimal("500")]


def test_vaporock_gas_series_attempts_each_temperature(monkeypatch) -> None:
    from simulator.battery.compilation_tier import ThermoAttempt, compilation_tier_census

    calls: list[Decimal] = []

    def fake(engine, observation, **kwargs):
        del engine, kwargs
        temperature = observation.identity.temperature_K.value
        calls.append(temperature)
        return ThermoAttempt(
            value=temperature,
            unit="J_per_declared_mol_basis_per_K",
            authority=Authority.BRIDGE,
            notices=(),
            refusal_reason=None,
            refusal_detail={},
            call_evidence=f"T={temperature}",
        )

    monkeypatch.setattr("simulator.battery.compilation_tier.predict_thermo_attempt", fake)
    identity = replace(
        _gas_thermo("K", Quantity.CP),
        temperature_K=State.unknown("series"),
    )
    series = F.observation(
        "kgas-cp-series",
        "exp-1",
        identity,
        Decimal("0"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    series = replace(
        series,
        value=Value(
            ValueKind.SERIES,
            series=(
                (Decimal("1200"), Decimal("20.787")),
                (Decimal("1400"), Decimal("20.793")),
            ),
        ),
    )

    compilation_tier_census(
        _context(series),
        engines=(Engine.VAPOROCK,),
        invoke_pure_phase=False,
        audit_compile_residual=False,
    )

    assert calls == [Decimal("1200"), Decimal("1400")]


def test_report_rebuilt_from_payloads_keeps_the_tier_split() -> None:
    from simulator.battery.score import render_score_report_from_payloads, residual_to_plain

    experiment = F.tabulation_experiment()
    reference = F.observation(
        "na2o-janaf",
        experiment.experiment_id,
        _na2o_liquid(),
        _PRINTED_DFG,
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        admission=AdmissionStatus.PENDING,
        source_id="nist-janaf-4th",
    )
    ctx = _context(
        reference,
        origins={reference.observation_id: "compilations-janaf/janaf-Na.yaml"},
    )
    residual, _candidate = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=ctx,
        comparison_ids=set(),
    )
    report = render_score_report_from_payloads(
        [residual_to_plain(residual)],
        engines=(Engine.INTERNAL_ANALYTICAL,),
        hostname="test",
        observations=ctx.observations,
        origins=ctx.origins,
    )
    assert "## Measured tier" in report
    assert "## Compilation tier" in report
    assert "| thermochemistry | internal-analytical | — | 0 | 0 | 0 |" in report
    assert "| internal-analytical | 1 |" in report
    census = report.split("## Refusal census", 1)[1]
    assert "internal-analytical" not in census or "0 |" in report


def test_streamed_series_payloads_keep_each_cell_in_the_compilation_tier(tmp_path) -> None:
    from simulator.battery.enums import QUANTITY_UNITS
    from simulator.battery.records import Execution
    from simulator.battery.score import (
        _ResidualJsonlRows,
        _score_store_to_jsonl,
        headline_payload_records,
        load_residuals_jsonl,
        render_score_report_from_payloads,
    )

    engine = Engine.INTERNAL_ANALYTICAL
    identity = replace(_na2o_liquid(), temperature_K=State.unknown("series"))
    series = F.observation(
        "payload-cell-series",
        "exp-1",
        identity,
        Decimal("0"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    series = replace(
        series,
        value=Value(
            ValueKind.SERIES,
            series=((Decimal("2100"), Decimal("-4")), (_T, _PRINTED_DFG)),
        ),
    )
    ctx = _context(
        series,
        origins={series.observation_id: "compilations-janaf/janaf-Na.yaml"},
    )

    def predict(engine, cell, **kwargs):
        del kwargs
        return EnginePrediction(
            engine,
            "internal-analytical",
            Execution(
                state=ExecutionState.PRODUCED,
                call_evidence=f"payload-cell-{cell.identity.temperature_K.value}",
            ),
            value=cell.value.point,
            unit=QUANTITY_UNITS[Quantity.DELTA_FG],
            identity=cell.identity,
        )

    path = tmp_path / "residuals.jsonl"
    count, _metadata = _score_store_to_jsonl(
        ctx,
        path,
        engines=(engine,),
        predict=predict,
    )
    partial_path = path.with_name(path.name + ".partial")
    rows = load_residuals_jsonl(partial_path)
    assert count == 2
    assert [row["reference"] for row in rows] == [
        "payload-cell-series#t2100v-4",
        "payload-cell-series#t2200v-3.886",
    ]
    records = headline_payload_records(
        rows,
        engines=(engine,),
        observations=ctx.observations,
        origins=ctx.origins,
    )
    compilation = next(
        row
        for row in records
        if row["tier"] == "compilation"
        and row["rail"] == "thermochemistry"
        and row["engine"] == engine.value
    )
    assert (
        compilation["n_candidates"],
        compilation["n_scored"],
        compilation["n_no_band"],
        compilation["n_refused"],
    ) == (2, 2, 2, 0)
    report = render_score_report_from_payloads(
        _ResidualJsonlRows(partial_path, metadata=_metadata),
        engines=(engine,),
        hostname="test",
        observations=ctx.observations,
        origins=ctx.origins,
    )
    assert "| `compilations-janaf` | `delta_fG` | 2 | 2 | 0 |" in report


def test_replaced_observation_is_not_served_from_the_work_cache() -> None:
    from simulator.battery.validate import _inputs_registered_under_work, _table_ids

    work = F.work()
    experiment = F.tabulation_experiment()
    identity = _na2o_liquid()
    first_obs = F.observation("obs-A", experiment.experiment_id, identity, Decimal("1"))
    second_obs = F.observation("obs-B", experiment.experiment_id, identity, Decimal("2"))
    observations = {first_obs.observation_id: first_obs}
    experiments = {experiment.experiment_id: experiment}
    works = {work.work_id: work}
    table_ids = _table_ids(works)
    first = _inputs_registered_under_work(work, observations, experiments, table_ids)
    assert first.ids is not None and "obs-A" in first.ids
    observations.clear()
    observations[second_obs.observation_id] = second_obs
    second = _inputs_registered_under_work(work, observations, experiments, table_ids)
    assert second.ids is not None
    assert "obs-A" not in second.ids
    assert "obs-B" in second.ids


def test_score_store_pairs_tables_from_one_index(monkeypatch) -> None:
    from simulator.battery.records import Execution
    from simulator.battery.score import score_store
    from simulator.battery.validate import _table_payloads, build_printed_thermo_index

    calls = {"full": 0, "indexed": 0}
    real = _table_payloads

    def wrapped(reference, observations, index=None):
        calls["full" if index is None else "indexed"] += 1
        return real(reference, observations, index)

    monkeypatch.setattr("simulator.battery.validate._table_payloads", wrapped)
    log_identity = replace(_na2o_liquid(), quantity=Quantity.LOG10_KF)
    delta = F.observation(
        "delta",
        "exp-1",
        _na2o_liquid(),
        Decimal("-3.886"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    log_row = F.observation(
        "logk",
        "exp-1",
        log_identity,
        Decimal("5"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    ctx = _context(
        delta,
        log_row,
        origins={
            delta.observation_id: "compilations-janaf/janaf-Na.yaml",
            log_row.observation_id: "compilations-janaf/janaf-Na.yaml",
        },
    )
    direct = _table_payloads(delta, ctx.observations)
    indexed = _table_payloads(
        delta, ctx.observations, build_printed_thermo_index(ctx.observations)
    )
    assert len(direct) == 1
    assert indexed == direct
    calls["full"] = 0
    calls["indexed"] = 0

    def predict(engine, observation, **kwargs):
        del kwargs
        return EnginePrediction(
            engine=engine,
            channel="internal-analytical",
            execution=Execution(state=ExecutionState.NOT_PROBED),
            refusal_reason=RefusalReason.UNSUPPORTED,
            refusal_detail={"reason": "test"},
            identity=observation.identity if hasattr(observation, "identity") else None,
        )

    residuals, _candidates = score_store(
        ctx,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        predict=predict,
    )
    refused = [row for row in residuals if row.reference in {"delta", "logk"}]
    assert len(refused) == 2
    assert all(
        row.refusal is not None and row.refusal.reason is RefusalReason.INVALID_SOURCE
        for row in refused
    )
    assert calls["full"] == 0
    assert calls["indexed"] == 2


def test_score_progress_total_is_series_cells(monkeypatch, capsys) -> None:
    import simulator.battery.score_run as score_run_module

    from simulator.battery.records import Execution
    from simulator.battery.score import score_store

    current_time = 0.0

    def advance_monotonic() -> float:
        nonlocal current_time
        # Preparation now runs before the scorer timestamp, so the old two-tick
        # fixture no longer guarantees 60 seconds during scoring. Advance every
        # read to make the progress interval deterministic.
        current_time += 61.0
        return current_time

    patch_module_time(
        monkeypatch, score_run_module, monotonic=advance_monotonic
    )
    identity = replace(_na2o_liquid(), temperature_K=State.unknown("series"))
    series = F.observation(
        "na2o-series",
        "exp-1",
        identity,
        Decimal("0"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    series = replace(
        series,
        value=Value(
            ValueKind.SERIES,
            series=((_T, _PRINTED_DFG), (Decimal("2100"), Decimal("-10"))),
        ),
    )
    ctx = _context(
        series,
        origins={series.observation_id: "compilations-janaf/janaf-Na.yaml"},
    )

    def predict(engine, observation, **kwargs):
        del kwargs
        return EnginePrediction(
            engine=engine,
            channel="internal-analytical",
            execution=Execution(state=ExecutionState.NOT_PROBED),
            refusal_reason=RefusalReason.UNSUPPORTED,
            refusal_detail={"reason": "test"},
            identity=observation.identity,
        )

    score_store(ctx, engines=(Engine.INTERNAL_ANALYTICAL,), predict=predict)
    printed = capsys.readouterr().out
    assert "score progress 1/2 " in printed
    assert "score progress 1/1 " not in printed


def test_scorer_streams_series_cells_without_child_observations(monkeypatch) -> None:
    from simulator.battery.records import Execution, Observation
    from simulator.battery.score import ENGINE_CHANNELS, score_store

    identity = replace(_na2o_liquid(), temperature_K=State.unknown("series"))
    series = F.observation(
        "cell-view-series",
        "exp-1",
        identity,
        Decimal("0"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    series = replace(
        series,
        value=Value(
            ValueKind.SERIES,
            series=((Decimal("2100"), Decimal("-4")), (_T, _PRINTED_DFG)),
        ),
    )
    ctx = _context(
        series,
        origins={series.observation_id: "compilations-janaf/janaf-Na.yaml"},
    )
    references: list[str] = []

    def no_observation_construction(*args, **kwargs):
        del args, kwargs
        raise AssertionError("scoring constructed an Observation for a series cell")

    monkeypatch.setattr(Observation, "__init__", no_observation_construction)

    def predict(engine, cell, **kwargs):
        del kwargs
        assert not isinstance(cell, Observation)
        references.append(cell.observation_id)
        return EnginePrediction(
            engine,
            ENGINE_CHANNELS[engine],
            Execution(state=ExecutionState.NOT_PROBED),
            refusal_reason=RefusalReason.UNSUPPORTED,
            refusal_detail={"reason": "cell-view-test"},
            identity=cell.identity,
        )

    residuals, _ = score_store(
        ctx,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        predict=predict,
    )
    assert references == [
        "cell-view-series#t2100v-4",
        "cell-view-series#t2200v-3.886",
    ]
    assert [row.reference for row in residuals] == references


def test_internal_predicts_janaf_fusion_enthalpy_and_entropy() -> None:
    # JANAF Mg-008/Mg-009 print ΔfH at 3000 K as −709.524/−632.496
    # kJ/mol, so ΔH_fus is 77.028 kJ/mol. At 3100 K the printed values
    # are −707.689/−629.904 kJ/mol. Printed entropies give ΔS=24.804 at
    # 3000 K (167.293−142.489) and 25.052 J/(mol K) at 3100 K
    # (169.488−144.436), independently of the enthalpy values.
    experiment = F.tabulation_experiment()
    expected = (
        (Quantity.ENTHALPY_OF_FUSION, Decimal("3000"), Decimal("77.028")),
        (
            Quantity.ENTROPY_OF_FUSION,
            Decimal("3000"),
            Decimal("24.804"),
        ),
        (
            Quantity.ENTROPY_OF_FUSION,
            Decimal("3100"),
            Decimal("25.052"),
        ),
    )
    for quantity, temperature, value in expected:
        identity = _fusion_identity(quantity, temperature)
        observation = F.observation(
            f"mg-fusion-{quantity.value}",
            experiment.experiment_id,
            identity,
            value,
            evidence=EvidenceClass.MEASURED_DIRECT,
        )
        attempt = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, observation)
        assert attempt.value == value
        assert attempt.authority is Authority.BRIDGE
        if quantity is Quantity.ENTHALPY_OF_FUSION:
            assert attempt.notices == ()
        else:
            assert any(
                notice.reason == "janaf_fusion_transition_off_equilibrium"
                for notice in attempt.notices
            )
        assert attempt.unit == {
            Quantity.ENTHALPY_OF_FUSION: "kJ_per_declared_mol_basis",
            Quantity.ENTROPY_OF_FUSION: "J_per_declared_mol_basis_per_K",
        }[quantity]
        if quantity is Quantity.ENTROPY_OF_FUSION:
            assert any(
                notice.reason == "janaf_fusion_transition_off_equilibrium"
                and "3104.968" in notice.band
                for notice in attempt.notices
            )


def test_missing_janaf_fusion_entropy_is_typed_refusal_and_scoring_continues(
    monkeypatch,
) -> None:
    from simulator.battery.generators import janaf

    original_entropy_points = janaf._fusion_entropy_points

    def without_solid_3000_k(table_id):
        points, digest, missing = original_entropy_points(table_id)
        if table_id == "Mg-008":
            points = tuple(
                (temperature, value)
                for temperature, value in points
                if temperature != Decimal("3000")
            )
            missing = tuple(sorted((*missing, Decimal("3000"))))
        return points, digest, missing

    monkeypatch.setattr(janaf, "_fusion_entropy_points", without_solid_3000_k)
    experiment = F.tabulation_experiment()
    observation = F.observation(
        "mg-fusion-missing-entropy-node",
        experiment.experiment_id,
        _fusion_identity(Quantity.ENTROPY_OF_FUSION, Decimal("3000")),
        Decimal("24.804"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )

    residual, _ = compile_residual(
        observation,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(observation),
        comparison_ids=set(),
    )

    assert residual.status is ResidualStatus.REFUSED
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.ENGINE_DOES_NOT_REPORT_FUSION
    assert residual.refusal.detail["reason"] == "JANAF-fusion-endmembers-unavailable"
    assert "3000 K" in residual.refusal.detail["detail"]


@pytest.mark.parametrize(
    "crossing_error",
    (
        "MgO: expected one JANAF cr/l crossing, got []",
        "MgO: expected one JANAF cr/l crossing, got [1, 2]",
        "2963 K is outside the JANAF table range",
    ),
)
def test_janaf_fusion_entropy_returns_prediction_when_crossing_fails(
    monkeypatch, crossing_error: str
) -> None:
    import simulator.reference_data.janaf as janaf_owner

    def unavailable_crossing(*_args, **_kwargs):
        raise ValueError(crossing_error)

    monkeypatch.setattr(
        janaf_owner, "_janaf_fusion_energy_for_pair", unavailable_crossing
    )
    experiment = F.tabulation_experiment()
    observation = F.observation(
        "mg-fusion-crossing-unavailable",
        experiment.experiment_id,
        _fusion_identity(Quantity.ENTROPY_OF_FUSION, Decimal("2963")),
        Decimal("24.804"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )

    attempt = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, observation)

    assert attempt.value == Decimal("24.7041")
    assert any(
        notice.reason == f"janaf_fusion_crossing_undetermined: {crossing_error}"
        for notice in attempt.notices
    )

def test_fusion_prediction_flags_an_unstated_solid_polymorph() -> None:
    experiment = F.tabulation_experiment()
    identity = _fusion_identity(
        Quantity.ENTHALPY_OF_FUSION, Decimal("3000")
    )
    identity = replace(
        identity,
        species=replace(
            identity.species, polymorph=State.unknown("source omits polymorph")
        ),
    )
    observation = F.observation(
        "fusion-unknown-polymorph",
        experiment.experiment_id,
        identity,
        Decimal("77.028"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )

    attempt = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, observation)

    assert attempt.value == Decimal("77.028")
    assert attempt.authority is Authority.BRIDGE
    assert len(attempt.notices) == 1
    notice = attempt.notices[0]
    assert notice.kind is NoticeKind.DERIVATION_USES_COMPILATION
    assert notice.reason == (
        "fusion_solid_polymorph_unspecified: source does not state a solid "
        "polymorph; predictor used Mg-008 (periclase); alternatives: none "
        "defined at this temperature"
    )
    assert notice.authority is Authority.BRIDGE
    assert notice.band == "JANAF Mg-008/Mg-009 common range [298.15, 4000.0] K"
    residual, _candidate = compile_residual(
        observation,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(observation),
    )
    assert residual.numeric is not None
    assert residual.status is ResidualStatus.NO_BAND
    assert any(
        item.reason == notice.reason for item in residual.notices
    )


def test_fusion_prediction_refuses_a_polymorph_contradicting_formula() -> None:
    experiment = F.tabulation_experiment()
    identity = _fusion_identity(
        Quantity.ENTHALPY_OF_FUSION, Decimal("3000")
    )
    identity = replace(
        identity,
        species=replace(
            identity.species,
            polymorph=State.of(Polymorph.CLINOENSTATITE),
        ),
    )
    source_polymorph = identity.species.polymorph
    assert source_polymorph is not None and source_polymorph.is_unknown
    assert source_polymorph.reason == (
        "polymorph clinoenstatite does not denote formula MgO"
    )
    observation = F.observation(
        "fusion-rejected-clinoenstatite-on-mgo",
        experiment.experiment_id,
        identity,
        Decimal("77.028"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )

    attempt = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, observation)
    residual, _candidate = compile_residual(
        observation,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(observation),
    )

    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.IDENTITY_MISMATCH
    assert attempt.refusal_detail["reason"] == "fusion-solid-polymorph-rejected"
    assert attempt.refusal_detail["polymorph_reason"] == source_polymorph.reason
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_MISMATCH


def test_unstated_fusion_polymorph_refuses_incomplete_janaf_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.generators import janaf

    original_points = janaf._fusion_table_points

    def missing_stable_candidate(table_id: str):
        if table_id == "O-035":
            raise ValueError(
                "O-035: needed JANAF table node row missing or changed"
            )
        return original_points(table_id)

    monkeypatch.setattr(janaf, "_fusion_table_points", missing_stable_candidate)
    monkeypatch.setattr("simulator.reference_data.janaf._fusion_table_points", missing_stable_candidate)
    experiment = F.tabulation_experiment()
    identity = _fusion_identity(
        Quantity.ENTHALPY_OF_FUSION,
        Decimal("1800"),
        formula="SiO2",
    )
    identity = replace(
        identity,
        species=replace(
            identity.species,
            polymorph=State.unknown("source omits polymorph"),
        ),
    )
    observation = F.observation(
        "fusion-unknown-polymorph-with-corrupt-stable-candidate",
        experiment.experiment_id,
        identity,
        Decimal("9.4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )

    attempt = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, observation)
    residual, _candidate = compile_residual(
        observation,
        Engine.INTERNAL_ANALYTICAL,
        context=_context(observation),
    )

    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.IDENTITY_UNKNOWN
    assert "O-035" in str(attempt.refusal_detail)
    assert "needed JANAF table node row missing or changed" in str(
        attempt.refusal_detail
    )
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.IDENTITY_UNKNOWN
    assert "O-035" in str(residual.refusal.detail)


def test_fusion_stability_uses_all_dictionary_alumina_crystals() -> None:
    from simulator.battery.generators.janaf import _janaf_stable_crystal_set

    stability = _janaf_stable_crystal_set("Al2O3", Decimal("1800"))
    gibbs_by_table = {
        candidate.table_id: candidate.gibbs_kJ_per_mol
        for candidate in (stability.selected, *stability.alternatives)
    }

    assert stability.selected.table_id == "Al-096"
    assert gibbs_by_table == {
        "Al-096": Decimal("-1098.841"),
        "Al-097": Decimal("-1094.690"),
        "Al-098": Decimal("-1091.274"),
        "Al-099": Decimal("-1094.275"),
    }


def test_missing_nonlocal_alumina_candidate_node_refuses_stability_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from copy import deepcopy

    import pytest

    from simulator.battery.generators import janaf

    original_loader = janaf.load_table_document

    def missing_alumina_node(path):
        document = original_loader(path)
        if path.name != "Al-097.yaml":
            return document
        incomplete = deepcopy(document)
        incomplete["table"]["values"] = [
            row
            for row in incomplete["table"]["values"]
            if row["temperature"].get("value") != 1000
        ]
        return incomplete

    monkeypatch.setattr(janaf, "load_table_document", missing_alumina_node)
    monkeypatch.setattr("simulator.reference_data.janaf.load_table_document", missing_alumina_node)
    janaf._fusion_table_points.cache_clear()
    janaf._janaf_pure_solid_table_temperature_range.cache_clear()

    with pytest.raises(
        janaf.JANAFFusionPolymorphUnavailable,
        match="Al-097: needed JANAF table node row missing or changed",
    ):
        janaf._janaf_stable_crystal_set("Al2O3", Decimal("1800"))


def test_fusion_prediction_refuses_a_stated_polymorph_mismatch() -> None:
    experiment = F.tabulation_experiment()
    identity = F.oxide_identity(
        "SiO2",
        Phase.CR,
        T_K=Decimal("1800"),
        per=PerBasis.MOL_SPECIES,
        polymorph=Polymorph.TRIDYMITE.value,
    )
    identity = replace(
        identity,
        quantity=Quantity.ENTHALPY_OF_FUSION,
        per=State.not_applicable("not a fusion basis"),
        standard_pressure_Pa=State.not_applicable("not pressure dependent"),
        reaction=State.not_applicable("not a formation quantity"),
        formation_elements=State.not_applicable("not a formation quantity"),
        subtype=State.of("solid_to_liquid"),
    )
    observation = F.observation(
        "fusion-quartz-mismatches-engine-reference",
        experiment.experiment_id,
        identity,
        Decimal("80"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )

    attempt = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, observation)

    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.IDENTITY_MISMATCH
    assert attempt.refusal_detail["reason"] == "fusion-solid-polymorph-not-in-janaf"
    assert "tridymite" in attempt.refusal_detail["detail"]


def test_fusion_notice_names_the_selected_silica_reference_among_alternatives() -> None:
    experiment = F.tabulation_experiment()
    identity = F.oxide_identity(
        "SiO2",
        Phase.CR,
        T_K=Decimal("1800"),
        per=PerBasis.MOL_SPECIES,
        polymorph=Polymorph.CRISTOBALITE_HIGH.value,
    )
    identity = replace(
        identity,
        quantity=Quantity.ENTHALPY_OF_FUSION,
        per=State.not_applicable("not a fusion basis"),
        standard_pressure_Pa=State.not_applicable("not pressure dependent"),
        reaction=State.not_applicable("not a formation quantity"),
        formation_elements=State.not_applicable("not a formation quantity"),
        subtype=State.of("solid_to_liquid"),
        species=replace(
            identity.species, polymorph=State.unknown("source omits polymorph")
        ),
    )
    observation = F.observation(
        "fusion-unknown-silica-polymorph",
        experiment.experiment_id,
        identity,
        Decimal("80"),
        evidence=EvidenceClass.MEASURED_DIRECT,
    )

    attempt = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, observation)

    assert attempt.value is not None
    assert attempt.notices[0].reason.startswith(
        "fusion_solid_polymorph_unspecified: source does not state a solid "
        "polymorph; predictor used O-035 (cristobalite_high); alternatives: "
    )
    assert "quartz" in attempt.notices[0].reason

def test_non_internal_engine_has_typed_fusion_refusal() -> None:
    experiment = F.tabulation_experiment()
    identity = _fusion_identity(
        Quantity.ENTHALPY_OF_FUSION,
        Decimal("3000"),
        formula="SiO2",
        polymorph=Polymorph.QUARTZ,
    )
    observation = F.observation(
        "unsupported-fusion",
        experiment.experiment_id,
        identity,
        Decimal("77"),
    )
    attempt = predict_thermo_attempt(Engine.THERMOENGINE, observation)
    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.ENGINE_DOES_NOT_REPORT_FUSION


def test_janaf_fusion_extrapolation_is_flagged() -> None:
    experiment = F.tabulation_experiment()
    observation = F.observation(
        "extrapolated-fusion",
        experiment.experiment_id,
        _fusion_identity(Quantity.ENTHALPY_OF_FUSION, Decimal("7000")),
        Decimal("77"),
    )
    attempt = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, observation)
    assert attempt.value is not None
    assert attempt.authority is Authority.EXTRAPOLATED
    assert len(attempt.notices) == 1
    assert attempt.notices[0].kind is NoticeKind.OUT_OF_CERTIFIED_BAND
    assert attempt.notices[0].band


def test_janaf_fusion_source_is_training_relation() -> None:
    from simulator.battery.compilation_tier import _prediction_from_attempt
    from simulator.battery.score import compile_residual

    experiment = F.tabulation_experiment()
    identity = _fusion_identity(
        Quantity.ENTHALPY_OF_FUSION,
        Decimal("3000"),
        formula="SiO2",
        polymorph=Polymorph.QUARTZ,
    )
    observation = F.observation(
        "janaf-fusion-training",
        experiment.experiment_id,
        identity,
        Decimal("77.028"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    observation = replace(observation, read_from="O-037")
    experiment = F.tabulation_experiment(experiment_id="fusion-ref", work_id="ref-work")
    observation = replace(observation, experiment_id=experiment.experiment_id)
    works = {
        "ref-work": _work_with_table_assets("ref-work", ("O-037",)),
        "janaf-work": _work_with_table_assets("janaf-work", ("O-037", "O-038")),
    }
    attempt = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, observation)
    prediction = _prediction_from_attempt(
        Engine.INTERNAL_ANALYTICAL, observation, attempt
    )
    assert prediction.coefficient_sources == ("O-037", "O-038")
    residual, _ = compile_residual(
        observation,
        Engine.INTERNAL_ANALYTICAL,
        prediction=prediction,
        context=ScoreContext(
            works=works,
            experiments={experiment.experiment_id: experiment},
            observations={observation.observation_id: observation},
            extract_review={observation.source_id or "": None},
            hostname="test",
        ),
    )
    assert residual.numeric is not None
    assert residual.source_relation is SourceRelation.TRAINING


def _work_with_table_assets(work_id: str, asset_ids: tuple[str, ...]):
    work = F.work(work_id)
    files = tuple(
        SourceFile(
            asset_id=asset_id,
            role=AssetRole.TABLE_CSV,
            path=f"{asset_id}.csv",
            sha256=State.of(f"sha-{asset_id}"),
        )
        for asset_id in asset_ids
    )
    return replace(
        work,
        source_ids=(work_id,),
        source_files=SourceFiles(
            corpus_repo="test",
            corpus_commit=State.of("test"),
            files=files,
        ),
    )


def test_fusion_janaf_tables_do_not_make_other_works_training() -> None:
    from simulator.battery.compilation_tier import _prediction_from_attempt
    from simulator.battery.score import compile_residual

    experiment = F.tabulation_experiment(experiment_id="independent-ref", work_id="other-work")
    identity = _fusion_identity(
        Quantity.ENTHALPY_OF_FUSION,
        Decimal("3000"),
        formula="SiO2",
        polymorph=Polymorph.QUARTZ,
    )
    observation = F.observation(
        "independent-fusion-row",
        experiment.experiment_id,
        identity,
        Decimal("77.028"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="independent-work",
    )
    observation = replace(observation, read_from="independent-table")
    works = {
        "janaf-work": _work_with_table_assets("janaf-work", ("O-037", "O-038")),
        "other-work": _work_with_table_assets("other-work", ("independent-table",)),
    }
    attempt = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, observation)
    prediction = _prediction_from_attempt(
        Engine.INTERNAL_ANALYTICAL, observation, attempt
    )
    assert prediction.coefficient_sources == ("O-037", "O-038")
    residual, _ = compile_residual(
        observation,
        Engine.INTERNAL_ANALYTICAL,
        prediction=prediction,
        context=ScoreContext(
            works=works,
            experiments={experiment.experiment_id: experiment},
            observations={observation.observation_id: observation},
            extract_review={observation.source_id or "": None},
            hostname="test",
        ),
    )
    assert residual.numeric is not None
    assert residual.source_relation is SourceRelation.INDEPENDENT


def _printed_janaf_entropy(table_id: str, temperature_K: float) -> Decimal:
    """Entropy ``as_published`` at one printed JANAF temperature."""

    from simulator.melt_backend.pure_phase_janaf_score import load_janaf_table

    document = load_janaf_table(table_id)
    for row in (document.get("table") or {}).get("values") or []:
        temperature = (row.get("temperature") or {}).get("value")
        if temperature is None or float(temperature) != float(temperature_K):
            continue
        published = (row.get("entropy") or {}).get("as_published")
        assert published not in (None, "")
        return Decimal(str(published).strip())
    raise AssertionError(f"{table_id} has no entropy row at {temperature_K} K")


def _crystal_thermo_identity(formula: str, polymorph: str | None, temperature_K: Decimal):
    identity = F.oxide_identity(
        formula,
        Phase.CR,
        T_K=temperature_K,
        per=PerBasis.MOL_SPECIES,
        polymorph=polymorph if polymorph is not None else Polymorph.RUTILE.value,
    )
    if polymorph is None:
        identity = replace(
            identity,
            species=replace(
                identity.species,
                polymorph=State.unknown("printed polymorph unknown"),
            ),
        )
    return _pure_standard_identity(identity, Quantity.S)


def _close_cached_backend(engine: Engine) -> None:
    from simulator.battery import compilation_tier

    backend = compilation_tier._BACKENDS.pop(engine, None)
    close = getattr(backend, "close", None)
    if close is not None:
        close()


def test_magemin_fo2_readback_uses_configured_database() -> None:
    from simulator.melt_backend.magemin import MAGEMinBackend

    backend = MAGEMinBackend()
    backend._database = "ig"
    result = backend._fo2_operating_point(
        -9.0, 12.25, False, bulk_components={},
    )
    assert result["fo2_indeterminate_no_redox_carrier"]["database"] == "ig"


def test_magemin_lunar_unset_tio2_entropy_matches_janaf_o045() -> None:
    """Unset TiO2 at 2000 K is ig ``ru``. O-045 does not name a polymorph.

    2000 K is inside 1950–2473 K and below the O-045 crystal–liquid
    point at 2130 K. The 2% band is the accessor's S band: a divisor
    of two would miss it.
    """

    expected = _printed_janaf_entropy("O-045", 2000.0)
    observation = F.observation(
        "tio2-unset-s-2000",
        "exp-1",
        _crystal_thermo_identity("TiO2", None, Decimal("2000")),
        expected,
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    held = predict_thermo_attempt(
        Engine.MAGEMIN, observation, invoke_pure_phase=False
    )
    assert held.value is None
    assert held.refusal_detail["reason"] == "pure-phase-call-required"
    assert held.refusal_detail["symbol"] == "ru"
    if not magemin_binary_available():
        pytest.skip("no MAGEMin binary")
    try:
        attempt = predict_thermo_attempt(Engine.MAGEMIN, observation)
    finally:
        _close_cached_backend(Engine.MAGEMIN)
    assert attempt.refusal_reason is None
    assert attempt.unit == "J_per_declared_mol_basis_per_K"
    assert float(attempt.value) == pytest.approx(float(expected), rel=0.02)


def test_magemin_crystal_compilation_routes_numeric_periclase_residual() -> None:
    from simulator.battery.score import score_store

    if not magemin_binary_available():
        pytest.skip("no MAGEMin binary")
    observation = F.observation(
        "mgo-periclase-s-1000",
        "exp-1",
        _pure_phase_identity(Quantity.S),
        Decimal("0"),
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    try:
        attempt = predict_thermo_attempt(Engine.MAGEMIN, observation)
        assert attempt.refusal_reason is None
        routed_residuals, _ = score_store(
            _context(observation), engines=(Engine.MAGEMIN,)
        )
    finally:
        _close_cached_backend(Engine.MAGEMIN)
    routed = next(
        row for row in routed_residuals if row.reference == observation.observation_id
    )
    assert routed.numeric is not None, routed.refusal
    assert routed.numeric.unit == attempt.unit
    assert routed.numeric.value == attempt.value


def test_thermoengine_lunar_rutile_entropy_matches_janaf_o043() -> None:
    """Rutile at 2000 K is Berman ``Rt``. O-043 prints the rutile table.

    Same lunar point and 2% S band as the MAGEMin TiO2 test.
    """

    expected = _printed_janaf_entropy("O-043", 2000.0)
    observation = F.observation(
        "tio2-rutile-s-2000",
        "exp-1",
        _crystal_thermo_identity("TiO2", Polymorph.RUTILE.value, Decimal("2000")),
        expected,
        evidence=EvidenceClass.COMPILATION_ASSESSED,
        source_id="nist-janaf-4th",
    )
    held = predict_thermo_attempt(
        Engine.THERMOENGINE, observation, invoke_pure_phase=False
    )
    assert held.value is None
    assert held.refusal_detail["reason"] == "pure-phase-call-required"
    assert held.refusal_detail["symbol"] == "Rt"
    if thermoengine_registration() is None:
        pytest.skip("ThermoEngine private Python is not registered")
    try:
        attempt = predict_thermo_attempt(Engine.THERMOENGINE, observation)
        from simulator.battery.score import score_store

        routed_residuals, _ = score_store(
            _context(observation), engines=(Engine.THERMOENGINE,)
        )
    finally:
        _close_cached_backend(Engine.THERMOENGINE)
    assert attempt.refusal_reason is None
    assert attempt.unit == "J_per_declared_mol_basis_per_K"
    assert float(attempt.value) == pytest.approx(float(expected), rel=0.02)
    routed = next(
        row for row in routed_residuals if row.reference == observation.observation_id
    )
    assert routed.numeric is not None, routed.refusal
    assert routed.numeric.unit == attempt.unit
    assert float(routed.numeric.value) == pytest.approx(
        float(attempt.value - expected), rel=0.02
    )


def test_ambiguous_pure_phase_cases_stay_refused() -> None:
    """Rutile and anatase stay off unlabeled ``ru``. Unset CaSiO3 stays off ``Wo``.

    ``pWo`` is on the ThermoEngine map so unset CaSiO3 is not the unique
    CaSiO3 candidate. Wollastonite still resolves to ``Wo``.
    """

    def forbid_engine(*_args, **_kwargs):
        raise AssertionError("ambiguous identity must refuse before an engine call")

    for polymorph in (Polymorph.RUTILE.value, Polymorph.ANATASE.value):
        observation = F.observation(
            f"tio2-{polymorph}",
            "exp-1",
            _crystal_thermo_identity("TiO2", polymorph, Decimal("2000")),
            Decimal("1"),
        )
        attempt = predict_thermo_attempt(
            Engine.MAGEMIN, observation, pure_phase=forbid_engine
        )
        assert attempt.value is None
        assert attempt.refusal_detail["reason"] == "pure-phase-polymorph-unresolved"

    unset = F.observation(
        "casio3-unset",
        "exp-1",
        _crystal_thermo_identity("CaSiO3", None, Decimal("1000")),
        Decimal("1"),
    )
    refused = predict_thermo_attempt(
        Engine.THERMOENGINE, unset, pure_phase=forbid_engine
    )
    assert refused.value is None
    assert refused.refusal_detail["reason"] == "pure-phase-polymorph-unresolved"

    named = F.observation(
        "casio3-wollastonite",
        "exp-1",
        _crystal_thermo_identity(
            "CaSiO3", Polymorph.WOLLASTONITE.value, Decimal("1000")
        ),
        Decimal("1"),
    )
    held = predict_thermo_attempt(
        Engine.THERMOENGINE, named, invoke_pure_phase=False
    )
    assert held.refusal_detail["reason"] == "pure-phase-call-required"
    assert held.refusal_detail["symbol"] == "Wo"


def _t2074_unknown_phase_cp_observation(*, temperature_K=Decimal("1000")):
    identity = _pure_phase_identity(Quantity.CP)
    identity = replace(
        identity,
        temperature_K=State.of(temperature_K),
        species=replace(
            identity.species,
            phase=State.unknown("source does not state phase"),
            polymorph=State.of(Polymorph.PERICLASE),
        ),
    )
    return F.observation(
        "t2074-mgo-cp-phase-unknown",
        "exp-1",
        identity,
        Decimal("40"),
        source_id="nist-janaf-4th",
    )


def _assert_t2074_unknown_phase_cp_resolution(attempt):
    assert attempt.value == Decimal("40")
    assert attempt.call_evidence.startswith("pure-phase:")
    assert any(
        notice.kind is NoticeKind.STATED_DEFAULT
        and "phase_unknown" in notice.reason
        and "cr" in notice.reason
        and notice.stated_default is not None
        and notice.stated_default.axis == "phase"
        and notice.stated_default.assumed_value == "cr"
        and "source does not state phase" in notice.stated_default.original_reason
        for notice in attempt.notices
    )


def test_t2074_unknown_phase_cp_defaults_to_engine_phase_and_flags_residual() -> None:
    from simulator.battery import compilation_tier
    from simulator.battery.score import (
        FLAGGED_STRATUM_STATED_DEFAULT,
    )

    observation = _t2074_unknown_phase_cp_observation()
    calls = []

    class _Props:
        formula = "MgO"
        Cp_J_K_mol = 40.0
        H_J_mol = 0.0
        S_J_K_mol = 30.0
        absences = ()
        warnings = ()

    def pure_phase(engine, symbol, temperature_K, pressure_bar):
        calls.append((engine, symbol, temperature_K, pressure_bar))
        return _Props()

    attempt = predict_thermo_attempt(
        Engine.THERMOENGINE,
        observation,
        pure_phase=pure_phase,
    )

    _assert_t2074_unknown_phase_cp_resolution(attempt)
    assert calls and calls[0][0] is Engine.THERMOENGINE

    prediction = compilation_tier._prediction_from_attempt(
        Engine.THERMOENGINE, observation, attempt
    )
    context = _context(observation)
    residual, candidate = compile_residual(
        observation,
        Engine.THERMOENGINE,
        context=context,
        comparison_ids=set(),
        predict=lambda _engine, _obs, **_kwargs: prediction,
    )
    assert candidate is not None
    assert candidate.observation_id == residual.candidate
    assert candidate.identity is not None and candidate.identity.species is not None
    assert candidate.identity.species.phase == State.of(Phase.CR)
    assert residual.numeric is not None
    assert any(
        notice.kind is NoticeKind.STATED_DEFAULT
        for notice in residual.notices
    )
    assert (
        FLAGGED_STRATUM_STATED_DEFAULT
        in flagged_strata(residual.notices)
    )
    from simulator.battery.validate import validate_residual

    issues = validate_residual(
        residual,
        {observation.observation_id: observation, candidate.observation_id: candidate},
        context.experiments,
        context.works,
    )
    assert issues == [], issues
    from simulator.battery.migrate import _notice_from_plain, to_plain
    from simulator.battery.score import residual_to_plain

    residual_payload = residual_to_plain(residual)
    stated_default_payload = next(
        notice
        for notice in residual_payload["notices"]
        if notice["kind"] == NoticeKind.STATED_DEFAULT.value
    )
    assert to_plain(_notice_from_plain(stated_default_payload)) == stated_default_payload


def test_t2074_legacy_residual_and_v21_observation_notice_round_trip(tmp_path) -> None:
    from simulator.battery.migrate import (
        _notice_from_plain,
        observation_from_plain,
        to_plain,
    )
    from simulator.battery.records import Notice
    from simulator.battery.score import load_residuals_jsonl

    legacy_row = {"residual_id": "legacy", "notices": []}
    residual_path = tmp_path / "legacy-residual.jsonl"
    residual_path.write_text('{"kind":"battery_store_stamp","residual_format":2}\n' + json.dumps(legacy_row) + "\n", encoding="utf-8")
    assert load_residuals_jsonl(residual_path) == (legacy_row,)

    observation = _t2074_unknown_phase_cp_observation()
    legacy_notice = Notice(
        kind=NoticeKind.STATED_DEFAULT_CONDENSED_PHASE,
        affected_quantities=(Quantity.CP,),
        reason="legacy melting-point phase default",
        origin=observation.observation_id,
    )
    observation = replace(observation, notices=(legacy_notice,))
    observation_payload = to_plain(observation)
    decoded = observation_from_plain(observation_payload)
    assert to_plain(decoded) == observation_payload
    assert to_plain(_notice_from_plain(observation_payload["notices"][0])) == (
        observation_payload["notices"][0]
    )


def _assert_t2074_nasa_condensed_allotrope_selections() -> None:
    from simulator.battery import compilation_tier

    for formula, temperature_K, expected_record_id in (
        ("C", Decimal("1000"), "NG-2030"),
        ("SiO2", Decimal("500"), "NG-1862"),
    ):
        identity = replace(
            _gas_thermo(formula, Quantity.CP, temperature_K),
            species=Species(formula, State.unknown("source phase unresolved")),
        )
        observation = replace(
            F.observation(
                f"t2074-{formula}-unknown-phase-cp",
                "exp-1",
                identity,
                Decimal("0"),
                source_id="t2074-no-phase-window",
            ),
            locator=None,
        )
        alternatives = compilation_tier._nasa_cea_phase_alternatives(
            identity.species, temperature_K
        )
        decision = compilation_tier._resolve_symbol(
            Engine.NASA_CEA_9,
            identity,
            temperature_K=temperature_K,
            alternatives=alternatives,
        )
        assert decision.phase is Phase.CR
        assert decision.defaulted is True
        assert decision.symbol == expected_record_id, (
            formula,
            decision.symbol,
            expected_record_id,
        )
        assert "no runner-up record at T" not in decision.basis

        attempt = compilation_tier.predict_thermo_attempt(
            Engine.NASA_CEA_9, observation
        )
        assert attempt.value is not None
        assert expected_record_id in attempt.call_evidence
        assert any(
            notice.kind is NoticeKind.STATED_DEFAULT
            and notice.stated_default is not None
            and notice.stated_default.assumed_value == Phase.CR.value
            for notice in attempt.notices
        )


def test_t2074_nasa_unknown_phase_compares_all_condensed_records() -> None:
    _assert_t2074_nasa_condensed_allotrope_selections()


def test_t2074_mutation_dropped_nasa_labels_breaks_unknown_phase_pins(
    monkeypatch,
) -> None:
    from simulator.battery import compilation_tier

    original_alternatives = compilation_tier._nasa_cea_phase_alternatives
    by_id = compilation_tier._nasa_cea_9_record_index()[1]
    old_phase_labels = {"g", "gas", "l", "liquid", "cr", "crystal", "s", "solid"}

    def dropped_label_filter(species, temperature_K):
        return tuple(
            alternative
            for alternative in original_alternatives(species, temperature_K)
            if alternative.symbol in by_id
            and str(by_id[alternative.symbol].get("phase", "")).strip().casefold()
            in old_phase_labels
        )

    monkeypatch.setattr(
        compilation_tier,
        "_nasa_cea_phase_alternatives",
        dropped_label_filter,
    )
    with pytest.raises(AssertionError):
        _assert_t2074_nasa_condensed_allotrope_selections()


def test_t2074_known_noncrystal_phase_keeps_honest_crystal_only_refusal() -> None:
    identity = F.oxide_identity(
        "MgO",
        Phase.L,
        T_K=Decimal("1000"),
        per=PerBasis.MOL_SPECIES,
        metal_formula="Mg",
    )
    observation = F.observation(
        "t2074-mgo-cp-known-liquid",
        "exp-1",
        _pure_standard_identity(identity, Quantity.CP),
        Decimal("40"),
    )
    calls = []

    def pure_phase(*args):
        calls.append(args)
        raise AssertionError("a known liquid phase cannot use a crystal-only engine")

    attempt = predict_thermo_attempt(
        Engine.THERMOENGINE,
        observation,
        pure_phase=pure_phase,
    )
    assert calls == []
    assert attempt.value is None
    assert attempt.refusal_detail["reason"] == "pure-phase-is-crystal-only"


def test_t2074_vaporock_source_phase_fact_prevents_gas_default() -> None:
    transition_reason = (
        'printed "GLASS <--> LIQUID" at 720.000 K; rows through that labelled '
        "transition are the supercooled liquid / glass-transition region and "
        "following rows are liquid; v2.1 species.phase has one phase axis and "
        "cannot hold both, so this series is not stamped liquid"
    )
    identity = _gas_thermo("Al", Quantity.CP, Decimal("1000"))
    identity = replace(
        identity,
        species=Species("Al", State.unknown(transition_reason)),
    )
    observation = F.observation(
        "t2074-al-cp-transition-source-phase",
        "exp-1",
        identity,
        Decimal("25"),
        source_id="nist-janaf-4th",
    )

    attempt = predict_thermo_attempt(Engine.VAPOROCK, observation)

    assert attempt.value is None
    assert attempt.refusal_detail["reason"] == "engine-thermo-does-not-emit"
    assert not any(
        notice.kind is NoticeKind.STATED_DEFAULT for notice in attempt.notices
    )


def test_t2074_vaporock_non_janaf_locator_does_not_bind_janaf_phase_window() -> None:
    from simulator.battery.records import Locator

    identity = _gas_thermo("Al", Quantity.CP, Decimal("1000"))
    identity = replace(
        identity,
        species=Species("Al", State.unknown("source phase unresolved")),
    )
    observation = F.observation(
        "pankratz-1984-usbm-b677:table-0010:al-unknown-phase",
        "exp-1",
        identity,
        Decimal("25"),
        source_id="pankratz-1984-usbm-b677",
    )
    observation = replace(
        observation,
        locator=Locator(table="Al-003", record="Al-003"),
    )

    attempt = predict_thermo_attempt(Engine.VAPOROCK, observation)

    assert attempt.value is not None
    assert any(
        notice.kind is NoticeKind.STATED_DEFAULT
        and notice.stated_default is not None
        and notice.stated_default.axis == "phase"
        and notice.stated_default.assumed_value == Phase.G.value
        for notice in attempt.notices
    )


def test_t2074_printed_transition_phase_precedes_engine_default() -> None:
    from simulator.battery.compilation_tier import _resolve_symbol

    transition_reason = (
        'printed "GLASS <--> LIQUID" at 720.000 K; rows through that labelled '
        "transition are the supercooled liquid / glass-transition region and "
        "following rows are liquid; v2.1 species.phase has one phase axis and "
        "cannot hold both, so this series is not stamped liquid"
    )
    identity = F.oxide_identity(
        "Al",
        Phase.CR,
        T_K=Decimal("1000"),
        per=PerBasis.MOL_SPECIES,
        metal_formula="Al",
    )
    identity = _pure_standard_identity(identity, Quantity.CP)
    identity = replace(
        identity,
        species=replace(
            identity.species,
            phase=State.unknown(transition_reason),
            polymorph=State.not_applicable("not crystal"),
        ),
    )

    decision = _resolve_symbol(Engine.THERMOENGINE, identity)

    assert decision.phase is Phase.L
    assert decision.defaulted is False
    assert decision.reason == "pure-phase-is-crystal-only"


def test_t2074_source_bound_phase_survives_stored_residual_validation() -> None:
    from simulator.battery.compilation_tier import _prediction_from_attempt
    from simulator.battery.migrate import observation_from_plain, to_plain
    from simulator.battery.score import compile_residual
    from simulator.battery.records import Locator
    from simulator.battery.validate import validate_residual

    transition_reason = (
        'printed "GLASS <--> LIQUID" at 720.000 K; rows through that labelled '
        "transition are the supercooled liquid / glass-transition region and "
        "following rows are liquid; v2.1 species.phase has one phase axis and "
        "cannot hold both, so this series is not stamped liquid"
    )
    temperature = Decimal("1000")
    identity = _gas_thermo("Al", Quantity.CP, temperature)
    identity = replace(
        identity,
        species=Species("Al", State.unknown(transition_reason)),
    )
    observation = F.observation(
        "t2074-al-cp-source-bound-liquid",
        "exp-1",
        identity,
        Decimal("25"),
        source_id="nist-janaf-4th",
    )
    observation = replace(
        observation,
        locator=Locator(table="Al-003", record="Al-003"),
    )
    attempt = predict_thermo_attempt(Engine.NASA_CEA_9, observation)
    assert attempt.value is not None

    prediction = _prediction_from_attempt(Engine.NASA_CEA_9, observation, attempt)
    context = _context(observation)
    residual, candidate = compile_residual(
        observation,
        Engine.NASA_CEA_9,
        context=context,
        comparison_ids=set(),
        predict=lambda _engine, _obs, **_kwargs: prediction,
    )
    assert residual.numeric is not None
    assert candidate is not None and candidate.identity is not None
    candidate = observation_from_plain(to_plain(candidate))
    assert candidate.identity is not None
    assert candidate.identity.species is not None
    phase_state = candidate.identity.species.phase
    assert phase_state.is_value and phase_state.value is Phase.L
    assert phase_state.reason is not None
    assert phase_state.reason.startswith("source-phase-window:")
    assert "locator=Al-003/Al-003" in phase_state.reason
    assert not any(
        notice.kind is NoticeKind.STATED_DEFAULT
        for notice in residual.notices
    )
    issues = validate_residual(
        residual,
        {observation.observation_id: observation, candidate.observation_id: candidate},
        context.experiments,
        context.works,
    )
    assert issues == [], issues


def test_t2074_source_phase_window_precedes_engine_default() -> None:
    from simulator.battery.compilation_tier import (
        _ThermoPhaseAlternative,
        _resolve_symbol,
    )

    identity = _pure_standard_identity(
        F.oxide_identity(
            "Al",
            Phase.CR,
            T_K=Decimal("1000"),
            per=PerBasis.MOL_SPECIES,
            metal_formula="Al",
        ),
        Quantity.CP,
    )
    identity = replace(
        identity,
        species=replace(
            identity.species,
            phase=State.unknown("source does not state phase"),
        ),
    )

    decision = _resolve_symbol(
        Engine.THERMOENGINE,
        identity,
        origin="nist-janaf-4th:Al-003:cp:phase-window:whole",
        source_table_id="Al-003",
    )

    assert decision.phase is Phase.L
    assert decision.defaulted is False
    assert decision.reason == "pure-phase-is-crystal-only"
    unbound = _resolve_symbol(
        Engine.NASA_CEA_9,
        identity,
        origin="nist-janaf-4th:Al-003:cp:phase-window:whole",
        temperature_K=Decimal("1000"),
    )
    assert unbound.phase is None
    assert unbound.reason == "phase_unknown"
    tied_decision = _resolve_symbol(
        Engine.NASA_CEA_9,
        identity,
        origin="nist-janaf-4th:Al-003:cp:phase-window:whole",
        source_table_id="Al-003",
        temperature_K=Decimal("1000"),
        alternatives=(
            _ThermoPhaseAlternative(
                Phase.CR,
                Decimal("0"),
                "crystal",
                entropy_J_mol_K=Decimal("20"),
            ),
            _ThermoPhaseAlternative(
                Phase.L,
                Decimal("0"),
                "liquid",
                entropy_J_mol_K=Decimal("40"),
            ),
        ),
    )
    assert tied_decision.phase is Phase.L
    assert tied_decision.defaulted is False
    assert tied_decision.reason == "source-phase-window"


def test_t2074_exact_nasa_phase_tie_basis_tracks_lower_temperature_rule() -> None:
    from simulator.battery.compilation_tier import (
        _ThermoPhaseAlternative,
        _resolve_symbol,
    )

    identity = replace(
        _gas_thermo("Al", Quantity.CP, Decimal("1000")),
        species=Species("Al", State.unknown("source does not state phase")),
    )
    decision = _resolve_symbol(
        Engine.NASA_CEA_9,
        identity,
        temperature_K=Decimal("1000"),
        alternatives=(
            _ThermoPhaseAlternative(
                Phase.CR,
                Decimal("1000"),
                "crystal",
                entropy_J_mol_K=Decimal("20"),
            ),
            _ThermoPhaseAlternative(
                Phase.L,
                Decimal("1000"),
                "liquid",
                entropy_J_mol_K=Decimal("40"),
            ),
        ),
    )

    assert decision.phase is Phase.CR
    assert decision.defaulted is True
    assert decision.margin_G_J_mol == 0
    assert decision.crossover_distance_K == 0
    assert "exact G° tie" not in decision.basis

    bounded_decision = _resolve_symbol(
        Engine.NASA_CEA_9,
        identity,
        temperature_K=Decimal("1000"),
        alternatives=(
            _ThermoPhaseAlternative(
                Phase.CR,
                Decimal("1000"),
                "crystal",
                lower_temperature_K=Decimal("300"),
                entropy_J_mol_K=Decimal("20"),
            ),
            _ThermoPhaseAlternative(
                Phase.L,
                Decimal("1000"),
                "liquid",
                lower_temperature_K=Decimal("933.61"),
                entropy_J_mol_K=Decimal("20"),
            ),
        ),
    )
    assert bounded_decision.phase is Phase.CR
    assert "exact G° tie" in bounded_decision.basis


def test_t2074_nasa_stable_phase_flips_at_aluminum_boiling_transition() -> None:
    from simulator.battery.compilation_tier import (
        _nasa_cea_phase_alternatives,
        _resolve_symbol,
    )

    def resolve(temperature_K):
        identity = _gas_thermo("Al", Quantity.CP, temperature_K)
        identity = replace(
            identity,
            species=Species("Al", State.unknown("source does not state phase")),
        )
        alternatives = _nasa_cea_phase_alternatives(
            identity.species, temperature_K
        )
        return _resolve_symbol(
            Engine.NASA_CEA_9,
            identity,
            temperature_K=temperature_K,
            alternatives=alternatives,
        )

    low, high = Decimal("2500"), Decimal("5000")
    assert resolve(low).phase is Phase.L
    assert resolve(high).phase is Phase.G
    for _ in range(60):
        midpoint = (low + high) / 2
        if resolve(midpoint).phase is Phase.G:
            high = midpoint
        else:
            low = midpoint
    transition_K = (low + high) / 2

    farther = Decimal("10")
    nearer = Decimal("1")
    below_far = resolve(transition_K - farther)
    above_far = resolve(transition_K + farther)
    below_near = resolve(transition_K - nearer)
    above_near = resolve(transition_K + nearer)

    assert below_far.phase is Phase.L
    assert above_far.phase is Phase.G
    assert below_near.phase is Phase.L
    assert above_near.phase is Phase.G
    assert below_near.margin_G_J_mol > 0
    assert above_near.margin_G_J_mol > 0
    assert below_near.crossover_distance_K < below_far.crossover_distance_K
    assert above_near.crossover_distance_K < above_far.crossover_distance_K
    assert "dG=G°_runner_up-G°_selected=" in below_near.basis
    assert "dT≈dG/|S°_runner_up-S°_selected|=" in below_near.basis


def test_t2074_nasa_log10_kf_is_derived_from_delta_fg() -> None:
    temperature = Decimal("1000")
    identity = F.oxide_identity(
        "MgO",
        Phase.CR,
        T_K=temperature,
        metal_phase=Phase.CR,
        metal_formula="Mg",
        nu_metal=Fraction(1),
        nu_o2=Fraction(1, 2),
        per=PerBasis.MOL_SPECIES,
        polymorph=Polymorph.PERICLASE.value,
    )
    delta_fg = F.observation(
        "t2074-mgo-delta-fg",
        "exp-1",
        replace(identity, quantity=Quantity.DELTA_FG),
        Decimal("0"),
        source_id="nist-janaf-4th",
    )
    log10_kf = F.observation(
        "t2074-mgo-log10-kf",
        "exp-1",
        replace(identity, quantity=Quantity.LOG10_KF),
        Decimal("0"),
        source_id="nist-janaf-4th",
    )

    gibbs_attempt = predict_thermo_attempt(Engine.NASA_CEA_9, delta_fg)
    logk_attempt = predict_thermo_attempt(Engine.NASA_CEA_9, log10_kf)

    assert gibbs_attempt.value is not None
    assert logk_attempt.value == log10K_from_delta_fG_kJ_mol(
        gibbs_attempt.value, temperature
    )
    assert logk_attempt.unit == QUANTITY_UNITS[Quantity.LOG10_KF]
    assert "derived-log10Kf=-delta_fG/(R*T*ln(10))" in logk_attempt.call_evidence
    assert "sanity[-100 kJ/mol,1000 K]=5.223" in logk_attempt.call_evidence
    assert log10K_from_delta_fG_kJ_mol(
        Decimal("-100"), Decimal("1000")
    ).quantize(Decimal("0.001")) == Decimal("5.223")


def test_t2074_ellingham_delta_fg_log10_kf_uses_shared_helper() -> None:
    gibbs_observation = F.observation(
        "t2074-na2o-delta-fg-golden",
        "exp-1",
        _na2o_liquid(Quantity.DELTA_FG),
        _PRINTED_DFG,
    )
    logk_observation = F.observation(
        "t2074-na2o-log10-kf-golden",
        "exp-1",
        _na2o_liquid(Quantity.LOG10_KF),
        Decimal("0"),
    )

    gibbs = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, gibbs_observation)
    logk = predict_thermo_attempt(Engine.INTERNAL_ANALYTICAL, logk_observation)

    assert gibbs.value is not None
    assert logk.value == log10K_from_delta_fG_kJ_mol(
        gibbs.value, Decimal("2200")
    )


@functools.lru_cache(maxsize=None)
def _stored_observation(relative: str, observation_id: str):
    """One real store observation. Not a factory row."""

    from simulator.battery.migrate import load_yaml, observation_from_plain

    payload = load_yaml(_OBS_V2 / relative)
    for item in payload["observations"]:
        if item.get("observation_id") == observation_id:
            return observation_from_plain(item)
    raise AssertionError(f"{observation_id} is not in {relative}")


def _routed_series_cell_at(observation, temperature: Decimal):
    for cell in _iter_compilation_series_cells(
        observation, observation.observation_id
    ):
        state = cell.identity.temperature_K
        if getattr(state, "is_value", False) and state.value == temperature:
            return cell
    raise AssertionError(
        f"no cell at {temperature} in {observation.observation_id}"
    )


def _routed_production_engines(cell):
    from simulator.battery.compilation_tier import _compilation_engines_for_pair
    from simulator.battery.score import SCORE_ENGINE_SET
    from simulator.battery.source_declarations import source_rule_enabled

    table = None
    if cell.locator is not None and source_rule_enabled(
        cell.source_id, "janaf_phase_table_id"
    ):
        table = cell.locator.table
    return _compilation_engines_for_pair(
        SCORE_ENGINE_SET,
        cell.identity,
        origin=cell.observation_id,
        source_table_id=table,
    )


def _assert_engines_at_least(cell, expected: tuple[Engine, ...]) -> None:
    routed = _routed_production_engines(cell)
    missing = tuple(engine for engine in expected if engine not in routed)
    assert not missing, tuple(engine.value for engine in routed)


def _janaf_table_id(cell):
    from simulator.battery.source_declarations import source_rule_enabled

    if cell.locator is not None and source_rule_enabled(
        cell.source_id, "janaf_phase_table_id"
    ):
        return cell.locator.table
    return None


def _assert_glass_side_window(cell, temperature: Decimal) -> None:
    """T <= the printed boundary is glass, with or without a table id."""

    from simulator.battery.compilation_tier import (
        _UnroutedEngines,
        _resolve_symbol,
        _source_phase_window,
    )

    table = _janaf_table_id(cell)
    for source_table_id in (table, None):
        window = _source_phase_window(
            cell.identity,
            source_table_id=source_table_id,
            temperature_K=temperature,
        )
        assert window is not None and window[0] is Phase.GLASS, source_table_id
    # Ellingham calls _resolve_symbol with no source_table_id.
    resolution = _resolve_symbol(
        Engine.INTERNAL_ANALYTICAL,
        cell.identity,
        origin=cell.observation_id,
        temperature_K=temperature,
    )
    assert resolution.phase is Phase.GLASS
    assert resolution.defaulted is False
    routed = _routed_production_engines(cell)
    assert isinstance(routed, _UnroutedEngines), tuple(
        engine.value for engine in routed
    )
    assert any(
        decline.startswith(f"{Engine.NASA_CEA_9.value}:") for decline in routed.declines
    )


def _assert_fe006_glass_side_is_not_the_liquid_polynomial() -> None:
    """Fe-006 at 1000 K is the printed glass side, not NG-1477 liquid.

    The store point is Cp 41.355 J/K/mol and H−H298 23.291 kJ/mol.
    NASA NG-1477 is a constant liquid Cp 46.024. Pairing them compares
    different phases. No engine has the glass phase, so the cell is one
    ``compilation-thermo-unrouted`` refusal.
    """

    from simulator.battery.compilation_tier import _ellingham_attempt
    from simulator.battery.score import score_store

    cp = _stored_observation(
        "compilations-janaf/janaf-Fe.yaml",
        "nist-janaf-4th:Fe-006:cp:phase-window:whole",
    )
    enthalpy = _stored_observation(
        "compilations-janaf/janaf-Fe.yaml",
        "nist-janaf-4th:Fe-006:H_minus_H298:phase-window:whole",
    )
    cp_cell = _routed_series_cell_at(cp, Decimal("1000"))
    enthalpy_cell = _routed_series_cell_at(enthalpy, Decimal("1000"))
    assert cp_cell.value.point == Decimal("41.355")
    assert enthalpy_cell.value.point == Decimal("23.291")
    _assert_glass_side_window(cp_cell, Decimal("1000"))
    _assert_glass_side_window(enthalpy_cell, Decimal("1000"))
    nasa = predict_thermo_attempt(Engine.NASA_CEA_9, cp_cell)
    assert nasa.value is None
    assert nasa.refusal_detail["reason"] == "nasa-cea-phase-not-covered"
    ellingham = _ellingham_attempt(
        cp_cell.identity,
        Quantity.DELTA_FG,
        Decimal("1000"),
        origin=cp_cell.observation_id,
    )
    assert ellingham.value is None
    feo = _stored_observation(
        "compilations-janaf/janaf-Fe.yaml",
        "nist-janaf-4th:Fe-019:cp:phase-window:whole",
    )
    feo_cell = _routed_series_cell_at(feo, Decimal("298.15"))
    assert feo_cell.value.point == Decimal("48.116")
    _assert_glass_side_window(feo_cell, Decimal("298.15"))
    experiment = F.tabulation_experiment(experiment_id=cp.experiment_id)
    residuals, _candidates = score_store(
        _context(
            cp,
            experiments={experiment.experiment_id: experiment},
        ),
        engines=(Engine.VAPOROCK, Engine.NASA_CEA_9, Engine.THERMOENGINE),
    )
    matched = [
        row for row in residuals if row.reference == cp_cell.observation_id
    ]
    assert matched, "thermochemistry cell absent from numeric and refusal outputs"
    assert all(row.numeric is None for row in matched)
    assert any(
        row.refusal is not None
        and row.refusal.detail.get("reason") == "compilation-thermo-unrouted"
        for row in matched
    )


def test_fe006_glass_side_pins_the_printed_1000_k_point() -> None:
    _assert_fe006_glass_side_is_not_the_liquid_polynomial()


def test_fe006_manifest_liquid_binding_drops_the_glass_side(monkeypatch) -> None:
    """Binding T <= the boundary to manifest liquid is the failure."""

    import simulator.battery.compilation_tier as compilation_tier

    monkeypatch.setattr(
        compilation_tier,
        "_source_phase_window",
        lambda *_args, **_kwargs: (Phase.L, "mutation: manifest liquid"),
    )
    with pytest.raises(AssertionError):
        _assert_fe006_glass_side_is_not_the_liquid_polynomial()


def _assert_fe006_liquid_side_keeps_nasa() -> None:
    """Above the printed boundary the same table is liquid and NASA stays.

    Fe-006 at 1300 K prints Cp 46.024, the constant liquid value. The
    stored phase token is still unknown. Dropping every unknown token
    before the window removes this route.
    """

    from simulator.battery.compilation_tier import _source_phase_window

    observation = _stored_observation(
        "compilations-janaf/janaf-Fe.yaml",
        "nist-janaf-4th:Fe-006:cp:phase-window:whole",
    )
    cell = _routed_series_cell_at(observation, Decimal("1300"))
    assert cell.value.point == Decimal("46.024")
    window = _source_phase_window(
        cell.identity,
        source_table_id=_janaf_table_id(cell),
        temperature_K=Decimal("1300"),
    )
    assert window is not None and window[0] is Phase.L
    _assert_engines_at_least(cell, (Engine.NASA_CEA_9,))


def test_fe006_above_the_printed_boundary_stays_liquid() -> None:
    _assert_fe006_liquid_side_keeps_nasa()


def test_unknown_phase_prefilter_mutation_drops_fe006_liquid_side(
    monkeypatch,
) -> None:
    import simulator.battery.compilation_tier as compilation_tier
    from simulator.battery.records import phase_token

    original = compilation_tier._compilation_engines_for_pair

    def regressed(engines, identity, **kwargs):
        routed = original(engines, identity, **kwargs)
        species = identity.species
        phase = phase_token(species) if species is not None else None
        if phase is None:
            return ()
        return routed

    monkeypatch.setattr(
        compilation_tier, "_compilation_engines_for_pair", regressed
    )
    with pytest.raises(AssertionError):
        _assert_fe006_liquid_side_keeps_nasa()


def test_ellingham_attempt_keeps_glass_side_without_source_table_id(
    monkeypatch,
) -> None:
    """``_ellingham_attempt`` does not pass ``source_table_id``.

    The glass arm has to answer that call. A manifest-liquid fallback
    never runs, because there is no table id to look up.
    """

    import simulator.battery.compilation_tier as compilation_tier

    observation = _stored_observation(
        "compilations-janaf/janaf-Fe.yaml",
        "nist-janaf-4th:Fe-006:cp:phase-window:whole",
    )
    cell = _routed_series_cell_at(observation, Decimal("1000"))
    seen: dict[str, object] = {}
    original = compilation_tier._resolve_symbol

    def spy(engine, identity, **kwargs):
        resolution = original(engine, identity, **kwargs)
        seen["engine"] = engine
        seen["source_table_id"] = kwargs.get("source_table_id")
        seen["phase"] = resolution.phase
        seen["defaulted"] = resolution.defaulted
        return resolution

    monkeypatch.setattr(compilation_tier, "_resolve_symbol", spy)
    attempt = compilation_tier._ellingham_attempt(
        cell.identity,
        Quantity.DELTA_FG,
        Decimal("1000"),
        origin=cell.observation_id,
    )
    assert seen["engine"] is Engine.INTERNAL_ANALYTICAL
    assert seen["source_table_id"] is None
    assert seen["phase"] is Phase.GLASS
    assert seen["defaulted"] is False
    assert attempt.value is None


def _assert_fe001_wustite_is_a_visible_refusal() -> None:
    """Known wustite that no engine can call must still be a refusal.

    d89649a90c and 8dcfaf14d both routed Fe-001 cp at 1100 K to no engine
    (``nasa-cea-formula-not-covered``, ``pure-phase-symbol-unmapped``). The
    scorer emitted neither a number nor a refusal.
    """

    from simulator.battery.score import score_store

    observation = _stored_observation(
        "compilations-janaf/janaf-Fe.yaml",
        "nist-janaf-4th:Fe-001:cp:phase-window:whole",
    )
    cell = _routed_series_cell_at(observation, Decimal("1100"))
    routed = _routed_production_engines(cell)
    assert not routed
    # The store experiment is not the factory default. Without it, scoring
    # refuses REFERENTIAL_INTEGRITY before the unrouted prediction is read.
    experiment = F.tabulation_experiment(experiment_id=observation.experiment_id)
    residuals, _candidates = score_store(
        _context(
            observation,
            experiments={experiment.experiment_id: experiment},
        ),
        engines=(Engine.NASA_CEA_9, Engine.THERMOENGINE),
    )
    matched = [
        row for row in residuals if row.reference == cell.observation_id
    ]
    assert matched, "thermochemistry cell absent from numeric and refusal outputs"
    assert all(row.numeric is None for row in matched)
    assert any(
        row.refusal is not None
        and row.refusal.detail.get("reason") == "compilation-thermo-unrouted"
        for row in matched
    )


def test_unrouted_thermochemistry_cell_is_a_visible_refusal() -> None:
    _assert_fe001_wustite_is_a_visible_refusal()


def test_plain_empty_route_mutation_drops_the_unrouted_cell(monkeypatch) -> None:
    import simulator.battery.compilation_tier as compilation_tier

    monkeypatch.setattr(
        compilation_tier,
        "_compilation_engines_for_pair",
        lambda *_args, **_kwargs: (),
    )
    with pytest.raises(AssertionError):
        _assert_fe001_wustite_is_a_visible_refusal()


def _assert_unrouted_carrier_is_a_decliner() -> None:
    """The refusal sits on an engine named in the declines.

    ``engine_set[0]`` is AlphaMELTS, which does not emit Cp and is not a
    decliner. Fe-001 wüstite declines are NASA and the pure-phase map.
    """

    from simulator.battery.score import score_store

    observation = _stored_observation(
        "compilations-janaf/janaf-Fe.yaml",
        "nist-janaf-4th:Fe-001:cp:phase-window:whole",
    )
    cell = _routed_series_cell_at(observation, Decimal("1100"))
    engines = (Engine.ALPHAMELTS, Engine.NASA_CEA_9, Engine.THERMOENGINE)
    experiment = F.tabulation_experiment(experiment_id=observation.experiment_id)
    residuals, _candidates = score_store(
        _context(
            observation,
            experiments={experiment.experiment_id: experiment},
        ),
        engines=engines,
    )
    matched = [
        row
        for row in residuals
        if row.reference == cell.observation_id
        and row.refusal is not None
        and row.refusal.detail.get("reason") == "compilation-thermo-unrouted"
    ]
    assert len(matched) == 1
    declines = matched[0].refusal.detail.get("declines")
    assert declines
    decliner = declines[0].split(":", 1)[0]
    assert decliner != Engine.ALPHAMELTS.value
    assert Engine.ALPHAMELTS.value not in {
        item.split(":", 1)[0] for item in declines
    }
    assert matched[0].candidate_request is not None
    assert matched[0].candidate_request.engine.value == decliner
    assert matched[0].candidate_request.engine is not engines[0]


def test_unrouted_refusal_carrier_is_an_engine_in_the_declines() -> None:
    _assert_unrouted_carrier_is_a_decliner()


def test_engine_set_head_mutation_files_the_refusal_on_a_non_decliner(
    monkeypatch,
) -> None:
    import simulator.battery.compilation_tier as compilation_tier

    monkeypatch.setattr(
        compilation_tier._UnroutedEngines,
        "refusal_engine",
        lambda _self, engines: engines[0],
    )
    with pytest.raises(AssertionError):
        _assert_unrouted_carrier_is_a_decliner()


@pytest.mark.parametrize(
    ("relative", "observation_id", "temperature", "expected"),
    (
        (
            "compilations-pankratz-1984-usbm-b677.yaml",
            "pankratz-1984-usbm-b677:table-0010:cp",
            Decimal("1200"),
            (Engine.VAPOROCK, Engine.NASA_CEA_9),
        ),
        (
            "compilations-pankratz-1987-usbm-b689.yaml",
            "pankratz-1987-usbm-b689:page-0003:cp",
            Decimal("400"),
            (Engine.VAPOROCK,),
        ),
        (
            "compilations-pankratz-1994-usbm-b696.yaml",
            "pankratz-1994-usbm-b696:page-0006:H_minus_H298",
            Decimal("1200"),
            (Engine.VAPOROCK,),
        ),
        (
            "compilations-robie-hemingway-1995-usgs-b2131.yaml",
            "robie-hemingway-1995-usgs-b2131:high-temperature-p067:cp:w0",
            Decimal("800"),
            (Engine.NASA_CEA_9,),
        ),
    ),
    ids=("pankratz-1984", "pankratz-1987", "pankratz-1994", "robie-b2131"),
)
def test_compilation_sources_keep_engines_routed_before_phase_prefilter(
    relative: str,
    observation_id: str,
    temperature: Decimal,
    expected: tuple[Engine, ...],
) -> None:
    """Floor for sources whose sampled cells did not go to zero engines.

    These four cells route to the same engines at d89649a90c and at
    8dcfaf14d. The guard fails if a later pre-filter drops one of them.
    """

    observation = _stored_observation(relative, observation_id)
    cell = _routed_series_cell_at(observation, temperature)
    _assert_engines_at_least(cell, expected)
