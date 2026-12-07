from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from simulator.battery.enums import (
    AdmissionStatus,
    Authority,
    Engine,
    EvidenceClass,
    NoticeKind,
    PerBasis,
    Quantity,
    QUANTITY_UNITS,
    RefusalReason,
    ResidualStatus,
)
from simulator.battery.identity import (
    Identity,
    ideal_gas_entropy_pressure_shift_J_per_mol_K,
)
from simulator.battery.records import State, Value
from simulator.battery.score import (
    ScoreContext,
    compile_residual,
    flagged_strata,
    headline_records,
    headline_summary_payload,
    predict_with_engine,
)
from tests.battery import factories as F


def _o2_observation(
    quantity: Quantity,
    *,
    temperature_K: Decimal = Decimal("1000"),
    value: Decimal = Decimal("1"),
    standard_pressure_Pa: State[Decimal] | None = None,
):
    experiment = F.tabulation_experiment(T_K=temperature_K)
    identity = replace(
        F.o2_identity(temperature_K),
        quantity=quantity,
        reaction=State.not_applicable("not a formation quantity"),
        formation_elements=State.not_applicable("not a formation quantity"),
        standard_pressure_Pa=(
            standard_pressure_Pa
            if standard_pressure_Pa is not None
            else State.of(Decimal("100000"))
        ),
    )
    observation = F.observation(
        f"synthetic-nasa-cea::{quantity.value}",
        experiment.experiment_id,
        identity,
        value,
        evidence=EvidenceClass.MEASURED_DIRECT,
        admission=AdmissionStatus.ADMITTED,
        source_id="synthetic-nasa-cea-score",
    )
    context = ScoreContext(
        works={experiment.work_id: F.work(experiment.work_id)},
        experiments={experiment.experiment_id: experiment},
        observations={observation.observation_id: observation},
        extract_review={observation.source_id or "": "reviewed"},
        hostname="test",
        root=Path(__file__).resolve().parents[2],
    )
    return context, observation


def test_nasa_cea_9_scores_supported_synthetic_heat_capacity() -> None:
    context, observation = _o2_observation(
        Quantity.CP, temperature_K=Decimal("298.15")
    )
    assert isinstance(observation.identity, Identity)
    assert observation.identity.per is not None
    assert observation.identity.per.value is PerBasis.MOL_SPECIES

    prediction = predict_with_engine(
        Engine.NASA_CEA_9,
        observation,
        experiment=context.experiments[observation.experiment_id],
    )
    assert prediction.value is not None
    assert abs(prediction.value - Decimal("29.3782")) < Decimal("0.001")
    assert prediction.unit == QUANTITY_UNITS[Quantity.CP]
    assert prediction.authority is Authority.BRIDGE

    reference = replace(
        observation,
        value=Value.point_of(prediction.value + Decimal("1")),
    )
    context = replace(
        context,
        observations={reference.observation_id: reference},
    )
    residual, _candidate = compile_residual(
        reference,
        Engine.NASA_CEA_9,
        context=context,
        prediction=prediction,
        comparison_ids={reference.observation_id},
    )

    assert residual.numeric is not None, residual.refusal
    assert residual.numeric.unit == QUANTITY_UNITS[Quantity.CP]
    assert abs(residual.numeric.value) == Decimal("1")

    records = headline_records(
        (residual,), context=context, engines=(Engine.NASA_CEA_9,)
    )
    summary = headline_summary_payload(records)
    assert summary["kind"] == "battery_headline_summary"
    assert any(
        row["engine"] == Engine.NASA_CEA_9.value
        for row in summary["records"]
    )


def test_nasa_cea_9_gas_entropy_uses_printed_pressure_shift() -> None:
    predictions = {}
    for pressure in (Decimal("100000"), Decimal("101325")):
        context, observation = _o2_observation(
            Quantity.S,
            temperature_K=Decimal("298.15"),
            standard_pressure_Pa=State.of(pressure),
        )
        predictions[pressure] = predict_with_engine(
            Engine.NASA_CEA_9,
            observation,
            experiment=context.experiments[observation.experiment_id],
        )

    at_reference = predictions[Decimal("100000")]
    at_printed = predictions[Decimal("101325")]
    assert at_reference.value is not None
    assert at_printed.value is not None
    expected_shift = ideal_gas_entropy_pressure_shift_J_per_mol_K(
        Decimal("100000"), Decimal("101325")
    )
    # Independent ideal-gas sign pin: with R = 8.31446 J/(mol K),
    # S(1 atm) - S(1 bar) = -R ln(1.01325) = -0.10944 J/(mol K).
    assert abs(expected_shift - Decimal("-0.10944")) < Decimal("0.00005")
    assert abs(at_printed.value - at_reference.value - expected_shift) < Decimal(
        "1e-24"
    )


def test_nasa_cea_9_flags_assumed_gas_entropy_pressure_at_score_time() -> None:
    context, observation = _o2_observation(
        Quantity.S,
        temperature_K=Decimal("298.15"),
        standard_pressure_Pa=State.unknown("source does not report pressure"),
    )
    prediction = predict_with_engine(
        Engine.NASA_CEA_9,
        observation,
        experiment=context.experiments[observation.experiment_id],
    )

    assert prediction.value is not None
    assert prediction.refusal_reason is None
    pressure_flag = next(
        notice
        for notice in prediction.notices
        if notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
    )
    assert "standard-pressure-assumed" in pressure_flag.reason
    assert "0.1094" in pressure_flag.reason
    assert flagged_strata(prediction.notices) == ("out_of_certified_band",)

    bar_context, bar_observation = _o2_observation(
        Quantity.S,
        temperature_K=Decimal("298.15"),
        standard_pressure_Pa=State.of(Decimal("100000")),
    )
    bar_prediction = predict_with_engine(
        Engine.NASA_CEA_9,
        bar_observation,
        experiment=bar_context.experiments[bar_observation.experiment_id],
    )
    assert prediction.value == bar_prediction.value

    residual, _candidate = compile_residual(
        observation,
        Engine.NASA_CEA_9,
        context=context,
        prediction=prediction,
        comparison_ids=set(),
    )
    assert residual.numeric is not None, residual.refusal
    assert residual.status is not ResidualStatus.REFUSED
    assert flagged_strata(residual.notices) == (
        "stated-default",
        "out_of_certified_band",
    )
    stated_default = next(
        notice
        for notice in residual.notices
        if notice.kind is NoticeKind.STATED_DEFAULT
    )
    assert "synthetic-nasa-cea-score has no printed gas-entropy pressure" in (
        stated_default.reason
    )
    assert "IUPAC 1982 1 bar fallback" in stated_default.reason


def test_nasa_cea_9_gas_entropy_still_refuses_nonpositive_pressure() -> None:
    context, observation = _o2_observation(
        Quantity.S,
        temperature_K=Decimal("298.15"),
        standard_pressure_Pa=State.of(Decimal("0")),
    )
    prediction = predict_with_engine(
        Engine.NASA_CEA_9,
        observation,
        experiment=context.experiments[observation.experiment_id],
    )

    assert prediction.value is None
    assert prediction.refusal_reason is RefusalReason.IDENTITY_UNKNOWN
    assert prediction.refusal_detail["reason"] == (
        "nasa-cea-gas-entropy-pressure-not-positive"
    )


def test_nasa_cea_9_refuses_unsupported_quantity_with_typed_reason() -> None:
    context, observation = _o2_observation(Quantity.PARTIAL_MOLAR_ENTHALPY)
    residual, _candidate = compile_residual(
        observation,
        Engine.NASA_CEA_9,
        context=context,
        comparison_ids={observation.observation_id},
    )

    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.UNSUPPORTED


def test_nasa_cea_9_predicts_and_flags_out_of_domain_temperature() -> None:
    _context, observation = _o2_observation(
        Quantity.CP,
        temperature_K=Decimal("25000"),
    )
    prediction = predict_with_engine(Engine.NASA_CEA_9, observation)

    assert prediction.value is not None
    assert prediction.authority is Authority.EXTRAPOLATED
    flag = next(
        notice
        for notice in prediction.notices
        if notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
    )
    assert flag.band is not None
    assert "20000" in flag.band


def test_nasa_cea_9_crystal_resolution_uses_temperature_and_boundary_label() -> None:
    from simulator.battery.compilation_tier import (
        _compilation_engines_for_pair,
        _nasa_cea_9_attempt,
        _nasa_cea_9_record_for_species,
    )
    from simulator.battery.enums import Phase, Polymorph
    from simulator.battery.records import Species

    alpha_ca = Species("Ca", Phase.CR, State.of(Polymorph.ALPHA))
    generic_ca = Species("Ca", Phase.CR)
    assert _nasa_cea_9_record_for_species(
        alpha_ca, Decimal("716")
    ).record["record_id"] == "NG-1366"
    assert _nasa_cea_9_record_for_species(
        generic_ca, Decimal("716")
    ).record["record_id"] == "NG-1367"
    assert _nasa_cea_9_record_for_species(
        Species("C", Phase.CR), Decimal("1000")
    ).record["record_id"] == "NG-2030"

    identity = replace(
        F.o2_identity(Decimal("2500")),
        quantity=Quantity.CP,
        species=generic_ca,
        per=State.of(PerBasis.MOL_SPECIES),
    )
    assert _compilation_engines_for_pair(
        (Engine.NASA_CEA_9,), identity
    ) == (Engine.NASA_CEA_9,)

    attempt = _nasa_cea_9_attempt(
        identity, Quantity.CP, Decimal("2500"), origin="test:Ca(cr)"
    )
    assert attempt.value is not None
    assert attempt.authority is Authority.EXTRAPOLATED
    assert any(
        notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
        for notice in attempt.notices
    )


def test_nasa_cea_9_resolves_reviewed_crystal_ranges_and_flags_substitution() -> None:
    from simulator.battery.compilation_tier import (
        _nasa_cea_9_attempt,
        _nasa_cea_9_record_for_species,
    )
    from simulator.battery.enums import Phase, Polymorph
    from simulator.battery.records import Species
    from simulator.battery.score import _classify_flagged_notice_facts

    znso4 = Species("ZnSO4", Phase.CR)
    for temperature in (Decimal("700"), Decimal("776.5")):
        resolution = _nasa_cea_9_record_for_species(znso4, temperature)
        # NG-2017's condensed interval covers both temperatures. It wins over
        # the equidistant a/b records at 776.5 K because covered records win.
        assert resolution.record is not None
        assert resolution.record["record_id"] == "NG-2017"
        attempt = _nasa_cea_9_attempt(
            replace(
                F.o2_identity(temperature),
                quantity=Quantity.CP,
                species=znso4,
                per=State.of(PerBasis.MOL_SPECIES),
            ),
            Quantity.CP,
            temperature,
            origin=f"test:ZnSO4(cr):{temperature}",
        )
        assert attempt.value is not None
        assert attempt.authority is Authority.BRIDGE
        assert not any(
            notice.kind is NoticeKind.OUT_OF_CERTIFIED_BAND
            for notice in attempt.notices
        )

    srcl2_alpha = Species("SrCl2", Phase.CR, State.of(Polymorph.ALPHA))
    alpha_resolution = _nasa_cea_9_record_for_species(
        srcl2_alpha, Decimal("950")
    )
    assert alpha_resolution.record is not None
    assert alpha_resolution.record["record_id"] == "NG-1905"
    generic_resolution = _nasa_cea_9_record_for_species(
        Species("SrCl2", Phase.CR), Decimal("950")
    )
    assert generic_resolution.reason == "nasa-cea-phase-ambiguous"
    assert {"NG-1905", "NG-1906"} <= {
        record_id
        for candidate in generic_resolution.candidates
        for record_id in ("NG-1905", "NG-1906")
        if record_id in candidate
    }

    ca_alpha = Species("Ca", Phase.CR, State.of(Polymorph.ALPHA))
    ca_attempt = _nasa_cea_9_attempt(
        replace(
            F.o2_identity(Decimal("800")),
            quantity=Quantity.CP,
            species=ca_alpha,
            per=State.of(PerBasis.MOL_SPECIES),
        ),
        Quantity.CP,
        Decimal("800"),
        origin="test:Ca(alpha)",
    )
    assert ca_attempt.value is not None
    substitution_notice = next(
        notice
        for notice in ca_attempt.notices
        if notice.kind is NoticeKind.ISOMER_MISMATCH
    )
    assert "printed_string='alpha'" in substitution_notice.reason
    assert "NG-1367" in substitution_notice.reason
    assert "selected CEA phase=b" in substitution_notice.reason
    assert "nasa-cea-species-identity-inferred" in _classify_flagged_notice_facts(
        tuple(
            (notice.kind.value, notice.reason, notice.band)
            for notice in ca_attempt.notices
        )
    )


def test_nasa_cea_9_equal_distance_crystal_tie_remains_ambiguous() -> None:
    import simulator.battery.compilation_tier as compilation_tier
    from simulator.battery.enums import Phase
    from simulator.battery.records import Species

    def record(record_id: str, phase: str, low: float, high: float):
        return {
            "record_id": record_id,
            "name_as_published": f"ZnO({phase})",
            "formula": "ZnO",
            "phase": phase,
            "intervals": (
                {
                    "T_min_K": {"value": low},
                    "T_max_K": {"value": high},
                },
            ),
        }

    left = record("NG-0001", "a", 300, 500)
    right = record("NG-0002", "b", 700, 900)
    original_index = compilation_tier._nasa_cea_9_record_index
    compilation_tier._nasa_cea_9_record_index = lambda: (
        {"ZnO": (left, right)},
        {"NG-0001": left, "NG-0002": right},
        {},
    )
    try:
        resolution = compilation_tier._nasa_cea_9_record_for_species(
            Species("ZnO", Phase.CR), Decimal("600")
        )
    finally:
        compilation_tier._nasa_cea_9_record_index = original_index

    assert resolution.record is None
    assert resolution.reason == "nasa-cea-phase-ambiguous"
    assert len(resolution.candidates) == 2
    assert "NG-0001" in resolution.candidates[0]
    assert "NG-0002" in resolution.candidates[1]


def test_nasa_cea_9_skips_inverted_interval_with_record_notice() -> None:
    from simulator.battery.compilation_tier import _nasa_cea_9_attempt
    from simulator.battery.enums import Phase
    from simulator.battery.records import Species

    temperature = Decimal("300")
    identity = replace(
        F.o2_identity(temperature),
        quantity=Quantity.CP,
        species=Species("Si", Phase.CR),
        per=State.of(PerBasis.MOL_SPECIES),
    )
    attempt = _nasa_cea_9_attempt(
        identity, Quantity.CP, temperature, origin="test:Si(cr)"
    )
    assert attempt.value is not None
    notice = next(
        notice
        for notice in attempt.notices
        if notice.kind is NoticeKind.ENGINE_MODEL_CAVEAT
    )
    assert "NG-1858" in notice.reason
    assert "[300.0, 298.15] K" in notice.reason


def test_nasa_cea_9_keeps_records_without_usable_intervals_typed() -> None:
    from simulator.battery.compilation_tier import _nasa_cea_9_attempt
    from simulator.battery.enums import Phase
    from simulator.battery.records import Species

    temperature = Decimal("298.15")
    identity = replace(
        F.o2_identity(temperature),
        quantity=Quantity.CP,
        species=Species("LiClO4", Phase.CR),
        per=State.of(PerBasis.MOL_SPECIES),
    )
    attempt = _nasa_cea_9_attempt(
        identity, Quantity.CP, temperature, origin="test:LiClO4(cr)"
    )
    assert attempt.value is None
    assert attempt.refusal_reason is RefusalReason.ATTEMPTED_UNAVAILABLE
    assert (
        attempt.refusal_detail["reason"]
        == "nasa-cea-thermo-evaluation-unavailable"
    )


def test_nasa_cea_9_formation_matches_target_phase_and_keeps_identity_refused() -> None:
    from fractions import Fraction

    from simulator.battery.compilation_tier import (
        _nasa_cea_9_attempt,
        _nasa_cea_9_polynomial,
        _nasa_cea_9_record_for_species,
        _nasa_cea_9_state,
    )
    from simulator.battery.enums import Phase
    from simulator.battery.records import Reaction, ReactionTerm, Species

    temperature = Decimal("1000")
    gas_carbon = Species("C", Phase.G)
    solid_carbon = Species("C", Phase.CR)
    sublimation_identity = replace(
        F.o2_identity(temperature),
        quantity=Quantity.DELTA_FG,
        species=gas_carbon,
        reaction=State.of(
            Reaction(
                (
                    ReactionTerm(gas_carbon, Fraction(1)),
                    ReactionTerm(solid_carbon, Fraction(-1)),
                )
            )
        ),
    )
    sublimation = _nasa_cea_9_attempt(
        sublimation_identity,
        Quantity.DELTA_FG,
        temperature,
        origin="test:C(g)-C(cr)",
    )
    assert sublimation.value is not None
    gas_record = _nasa_cea_9_record_for_species(gas_carbon, temperature).record
    solid_record = _nasa_cea_9_record_for_species(solid_carbon, temperature).record
    assert gas_record is not None and solid_record is not None
    gas_state, _ = _nasa_cea_9_state(
        _nasa_cea_9_polynomial(gas_record["record_id"]), temperature
    )
    solid_state, _ = _nasa_cea_9_state(
        _nasa_cea_9_polynomial(solid_record["record_id"]), temperature
    )
    expected = Decimal(
        str((gas_state.g_J_per_mol - solid_state.g_J_per_mol) / 1000)
    )
    assert abs(sublimation.value - expected) < Decimal("1e-12")

    for species, origin in (
        (gas_carbon, "test:C(g)-C(g)"),
        (Species("W", Phase.CR), "test:W(cr)-W(cr)"),
    ):
        identity = replace(
            F.o2_identity(temperature),
            quantity=Quantity.DELTA_FG,
            species=species,
            reaction=State.of(
                Reaction(
                    (
                        ReactionTerm(species, Fraction(1)),
                        ReactionTerm(species, Fraction(-1)),
                    )
                )
            ),
        )
        attempt = _nasa_cea_9_attempt(
            identity, Quantity.DELTA_FG, temperature, origin=origin
        )
        assert attempt.value is None
        assert attempt.refusal_reason is RefusalReason.IDENTITY_MISMATCH
        assert (
            attempt.refusal_detail["reason"]
            == "nasa-cea-formation-reaction-target-not-single-product"
        )
