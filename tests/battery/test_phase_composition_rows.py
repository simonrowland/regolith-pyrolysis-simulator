"""Phase-composition rows, distribution ratios, and printed S/Cl capacities.

d-223: one scalar row per printed component. The balance is not filled, and pO2
is not taken from a model closure. Scoring is component-wise dex. A printed
experiment total pressure is an input. Distribution ratios sit on redox or
melt activity. A capacity is scored only when the engine adapter declares
dissolved S or Cl, and that refusal is counted.
"""

from __future__ import annotations

import math
import os
import sys
from dataclasses import replace
from decimal import Decimal
from types import MappingProxyType

import pytest
import yaml

from simulator.battery.composition import (
    mole_percent_to_mole_fraction,
    phase_mole_fractions_to_component_wt_percent,
    phase_ppm_mass_as_wt_percent,
    phase_printed_mole_amounts_to_wt_percent,
)
from simulator.battery.enums import (
    QUANTITY_UNITS,
    AmountBasis,
    Authority,
    BenchIdentityBasis,
    Engine,
    EvidenceClass,
    ExecutionState,
    MethodToken,
    MetricOperation,
    NoticeKind,
    Phase,
    PhaseRole,
    Quantity,
    Rail,
    RefusalReason,
    ResidualStatus,
    SourceRelation,
    ValenceDenominatorKind,
    ValenceValueForm,
    effective_phase_basis,
    ppm_mass_to_wt_percent,
)
from simulator.battery.identity import Identity, ValenceBasis, celsius_to_kelvin, profile_for
from simulator.battery.migrate import REPO_ROOT, is_engine_map_oxide_key, migrate
from simulator.battery.records import (
    Bench,
    BenchIdentity,
    Composition,
    Derivation,
    Execution,
    Located,
    Residual,
    ResidualRefusal,
    Species,
    State,
    Value,
    ValueKind,
)
from simulator.battery.score import (
    DECISION_BAND_RATCHET_RELATIVE_PATH,
    EnginePrediction,
    FLAGGED_STRATUM_STATED_DEFAULT_TOTAL_PRESSURE,
    ScoreContext,
    _ScorePayloadAccumulator,
    _alignment_axes,
    _phase_component_reference_wt_percent,
    _phase_mole_sibling_amounts,
    _phase_total_pressure_input,
    _residual_engine_observable,
    compile_residual,
    compute_metric,
    flagged_strata,
    metric_operation_for_identity,
    no_headline_rail_reason,
    populate_numeric,
    predict_with_engine,
    rail_for_quantity,
    refusal_census,
    residual_to_plain,
    score_store,
)
from simulator.melt_backend.base import EquilibriumResult
from tests.battery import factories as F
from tests.battery.test_migrate import _write_min_tree

SULFIDE_EQUATION = (
    "log10 C_S = log10(wt% S) + 0.5 log10(pO2/pS2), Fincham and Richardson"
)
CHLORIDE_EQUATION = (
    "C_Cl = (wt% Cl) * fO2**(1/4) / fCl2**(1/2), "
    "charge-balanced; fugacity over 1 bar"
)
# The sulfide square-root ratio written on chloride. Not a chloride definition.
SULFIDE_EXPONENT_ON_CHLORIDE = (
    "log10 C_Cl = log10(wt% Cl) + 0.5 log10(pO2/pCl2), printed definition"
)
T_C = 1400
P_O2_PA = 10


def test_mass_ppm_phase_reference_converts_to_wt_percent() -> None:
    identity = _phase_identity(
        "O",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.METAL,
        subtype="element_ppm_by_mass",
    )
    assert _phase_component_reference_wt_percent(identity, Decimal("250")) == Decimal("0.025")
    assert _phase_component_reference_wt_percent(
        replace(identity, subtype=State.of("wt_percent")), Decimal("250")
    ) == Decimal("250")


def test_mass_ppm_phase_residual_compiles_against_converted_reference() -> None:
    work = F.work()
    experiment = F.tabulation_experiment(work_id=work.work_id)
    identity = _phase_identity(
        "O",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.METAL,
        subtype="element_ppm_by_mass",
    )
    reference = F.observation(
        "ppm-phase-reference",
        experiment.experiment_id,
        identity,
        Decimal("250"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="ppm-phase-source",
    )
    context = ScoreContext(
        works={work.work_id: work},
        experiments={experiment.experiment_id: experiment},
        observations={reference.observation_id: reference},
        extract_review={reference.source_id: "reviewed"},
        hostname="test",
    )
    prediction = EnginePrediction(
        engine=Engine.INTERNAL_ANALYTICAL,
        channel="ppm-phase-test",
        execution=Execution(
            state=ExecutionState.PRODUCED,
            call_evidence="phase ppm residual test",
        ),
        value=Decimal("0.05"),
        unit=QUANTITY_UNITS[Quantity.EQUILIBRIUM_PHASE_COMPOSITION],
        authority=Authority.CERTIFIED,
        coefficient_sources=(),
        lineage_complete=False,
        identity=identity,
    )

    residual, _ = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        prediction=prediction,
        comparison_ids={reference.observation_id},
    )

    assert residual.numeric is not None
    assert residual.numeric.value == compute_metric(
        MetricOperation.DEX, Decimal("0.05"), Decimal("0.025")
    )


def _located(value: object, *, table: str, page: int) -> dict:
    return {
        "state": {"tag": "value", "value": value},
        "locator": {"table": table, "page": page},
    }


def _observation(
    observation_id: str,
    *,
    quantity: str,
    phase_label: str,
    amount_key: str,
    amount: object,
    table: str,
    page: int,
    basis: str | None = None,
    counter: str | None = None,
    method: str = "measured_direct",
    equation: str | None = None,
    extra: dict | None = None,
    conditions: dict | None = None,
) -> dict:
    values: dict = {
        "quantity": quantity,
        "phase_label": phase_label,
        "T_C": T_C,
        amount_key: amount,
        "method_class": method,
        "admission_status": "admitted",
    }
    if basis is not None:
        values["basis"] = basis
    if counter is not None:
        values["counter_phase_label"] = counter
    if equation is not None:
        values["defining_equation"] = equation
    if extra:
        values.update(extra)
    if conditions is not None:
        values["point_conditions"] = conditions
    return {
        "observation_id": observation_id,
        "experiment": "sample-1",
        "locator": {"table": table, "page": page},
        "values": values,
    }


def _extract() -> dict:
    oxygen = _located(P_O2_PA, table="2", page=14)
    return {
        "schema_version": "literature_extract.v1",
        "source_id": "fixture-source",
        "source": {
            "citation": "Fixture, A. (2026), Test Journal 1:1",
            "doi": "10.1234/FIXTURE",
        },
        "extraction": {"method": "unit_test", "date": "2026-10-21", "worker": "pytest"},
        "review_status": "draft",
        "species": {
            "SiO2": {
                "observations": [
                    _observation(
                        "sample1-sio2-melt",
                        quantity="equilibrium_phase_composition",
                        phase_label="melt",
                        basis="wt_percent",
                        amount_key="component_amount",
                        amount=52.1,
                        table="2",
                        page=14,
                        extra={"printed_sum": 98.4},
                        conditions={
                            "pO2_Pa": oxygen,
                            "gas_mix": _located("CO-CO2", table="2", page=14),
                            "printed_sum": _located(98.4, table="2", page=14),
                        },
                    ),
                    _observation(
                        "reject-balance",
                        quantity="equilibrium_phase_composition",
                        phase_label="melt",
                        basis="wt_percent",
                        amount_key="component_amount",
                        amount=52.1,
                        table="2",
                        page=14,
                        extra={"balance_filled": True, "printed_sum": 98.4},
                        conditions={"pO2_Pa": oxygen},
                    ),
                ]
            },
            "Al2O3": {
                "observations": [
                    _observation(
                        "sample1-al2o3-melt",
                        quantity="equilibrium_phase_composition",
                        phase_label="melt",
                        basis="wt_percent",
                        amount_key="component_amount",
                        amount=18,
                        table="2",
                        page=14,
                        extra={"printed_sum": 97},
                        conditions={"pO2_Pa": oxygen},
                    )
                ]
            },
            "MgO": {
                "observations": [
                    _observation(
                        "reject-renormalized",
                        quantity="equilibrium_phase_composition",
                        phase_label="melt",
                        basis="wt_percent",
                        amount_key="component_amount",
                        amount=10,
                        table="2",
                        page=14,
                        extra={"renormalized": "yes"},
                        conditions={"pO2_Pa": oxygen},
                    )
                ]
            },
            "FeO": {
                "observations": [
                    _observation(
                        "sample1-feo-slag-metal",
                        quantity="distribution_ratio",
                        phase_label="slag",
                        counter="metal",
                        basis="wt_percent",
                        amount_key="distribution_ratio",
                        amount=1.5,
                        table="3",
                        page=15,
                        conditions={
                            "pO2_Pa": _located(P_O2_PA, table="3", page=15)
                        },
                    ),
                    _observation(
                        "reject-backfill",
                        quantity="distribution_ratio",
                        phase_label="slag",
                        counter="metal",
                        basis="wt_percent",
                        amount_key="distribution_ratio",
                        amount=1.5,
                        table="3",
                        page=15,
                        extra={"pO2_from_closure": 1},
                        conditions={
                            "pO2_Pa": _located(P_O2_PA, table="3", page=15)
                        },
                    ),
                    _observation(
                        "reject-same-phase",
                        quantity="distribution_ratio",
                        phase_label="slag",
                        counter="slag",
                        basis="wt_percent",
                        amount_key="distribution_ratio",
                        amount=1.5,
                        table="3",
                        page=15,
                        conditions={
                            "pO2_Pa": _located(P_O2_PA, table="3", page=15)
                        },
                    ),
                ]
            },
            "S": {
                "observations": [
                    _observation(
                        "sample1-log-cs",
                        quantity="sulfide_capacity",
                        phase_label="melt",
                        amount_key="log10_C_S",
                        amount=-2.4,
                        table="4",
                        page=16,
                        method="author_derived",
                        equation=SULFIDE_EQUATION,
                        conditions={
                            "pO2_Pa": _located(P_O2_PA, table="4", page=16),
                            "pS2_Pa": _located(3, table="4", page=16),
                        },
                    ),
                    _observation(
                        "reject-model-po2",
                        quantity="sulfide_capacity",
                        phase_label="melt",
                        amount_key="log10_C_S",
                        amount=-2.4,
                        table="4",
                        page=16,
                        method="author_derived",
                        equation=SULFIDE_EQUATION,
                        extra={"model_pO2_Pa": 1},
                        conditions={
                            "pO2_Pa": _located(P_O2_PA, table="4", page=16)
                        },
                    ),
                ]
            },
            "Cl": {
                "observations": [
                    _observation(
                        "sample1-log-ccl",
                        quantity="chloride_capacity",
                        phase_label="melt",
                        amount_key="log10_C_Cl",
                        amount=-1.2,
                        table="5",
                        page=17,
                        method="author_derived",
                        equation=CHLORIDE_EQUATION,
                        conditions={
                            "pO2_Pa": _located(P_O2_PA, table="5", page=17),
                            "pCl2_Pa": _located(4, table="5", page=17),
                        },
                    ),
                    _observation(
                        "reject-no-equation",
                        quantity="chloride_capacity",
                        phase_label="melt",
                        amount_key="log10_C_Cl",
                        amount=-1.2,
                        table="5",
                        page=17,
                        method="author_derived",
                    ),
                ]
            },
            "CaO": {
                "observations": [
                    _observation(
                        "sample1-cao-glass-gasmix",
                        quantity="equilibrium_phase_composition",
                        phase_label="glass",
                        basis="wt_percent",
                        amount_key="component_amount",
                        amount=12.5,
                        table="6",
                        page=18,
                        conditions={
                            "gas_mix": _located("CO-CO2", table="6", page=18)
                        },
                    )
                ]
            },
        },
    }


def _extract_with_printed_pressure(point: str) -> dict:
    """Same rows, plus the experiment-registry total pressure the migrator reads."""

    doc = _extract()
    doc["experiments"] = [
        {
            "experiment_id": "sample-1",
            "locator": {"page": 3, "section": "Apparatus"},
            "pressure_environment": {
                "total_pressure_Pa": {
                    "state": {
                        "tag": "value",
                        "value": {"kind": "point", "point": point},
                    },
                    "locator": {"page": 3, "section": "Apparatus"},
                },
                "sweep_gas": {
                    "state": {"tag": "unknown", "reason": "not_published"},
                    "locator": {"page": 3, "section": "Apparatus"},
                },
                "regime": {
                    "regime_class": {"tag": "unknown", "reason": "not_published"},
                },
            },
        }
    ]
    return doc


def _row(result, raw_id: str):
    matches = [
        observation
        for observation in result.observations.values()
        if observation.observation_id.endswith(f"::{raw_id}")
    ]
    assert len(matches) == 1, (
        raw_id,
        [observation.observation_id for observation in result.observations.values()],
        [(entry.observation_id, entry.why) for entry in result.queue],
    )
    return matches[0]


def _queue_why(result, raw_id: str) -> str:
    whys = [
        entry.why
        for entry in result.queue
        if entry.observation_id and entry.observation_id.endswith(f"::{raw_id}")
    ]
    assert whys, (
        raw_id,
        [(entry.observation_id, entry.why) for entry in result.queue],
    )
    return " ".join(whys)


def _condition_amount(observation, key: str):
    located = observation.point_conditions[key]
    assert located.state.is_value
    return located.state.value


def test_phase_rows_migrate_printed_components_and_refuse_mutations(tmp_path) -> None:
    root = _write_min_tree(tmp_path / "tree", _extract())
    result = migrate(root, write=False)
    expected_t = celsius_to_kelvin(T_C)

    sio2 = _row(result, "sample1-sio2-melt")
    al2o3 = _row(result, "sample1-al2o3-melt")
    feo = _row(result, "sample1-feo-slag-metal")
    sulfide = _row(result, "sample1-log-cs")
    chloride = _row(result, "sample1-log-ccl")
    glass = _row(result, "sample1-cao-glass-gasmix")
    kept = (sio2, al2o3, feo, sulfide, chloride, glass)

    experiment_ids = {observation.experiment_id for observation in kept}
    assert len(experiment_ids) == 1
    assert next(iter(experiment_ids)).endswith("::experiment::sample-1")

    for observation in kept:
        assert observation.identity.temperature_K.is_value
        assert observation.identity.temperature_K.value == expected_t
        assert _condition_amount(observation, "temperature_K") == expected_t
        assert observation.identity.composition.is_unknown

    assert sio2.identity.quantity.value is Quantity.EQUILIBRIUM_PHASE_COMPOSITION
    assert sio2.identity.species.formula == "SiO2"
    assert sio2.identity.species.phase.value is Phase.L
    assert sio2.identity.phase_role.value is PhaseRole.MELT
    assert sio2.identity.counter_phase_role.is_not_applicable
    assert sio2.identity.subtype.value == "wt_percent"
    assert sio2.value.point == Decimal("52.1")
    assert sio2.identity.fO2_Pa.value == Decimal(str(P_O2_PA))
    assert _condition_amount(sio2, "pO2_Pa") == Decimal(str(P_O2_PA))
    assert _condition_amount(sio2, "gas_mix") == "CO-CO2"
    assert _condition_amount(sio2, "printed_sum") == Decimal("98.4")
    assert sio2.evidence.class_.value is EvidenceClass.MEASURED_DIRECT

    assert al2o3.identity.species.formula == "Al2O3"
    assert al2o3.value.point == Decimal("18")
    assert _condition_amount(al2o3, "printed_sum") == Decimal("97")
    assert al2o3.experiment_id == sio2.experiment_id

    assert feo.identity.quantity.value is Quantity.DISTRIBUTION_RATIO
    assert feo.identity.species.formula == "FeO"
    assert feo.identity.species.phase.value is Phase.L
    assert feo.identity.phase_role.value is PhaseRole.SLAG
    assert feo.identity.counter_phase_role.value is PhaseRole.METAL
    assert feo.identity.subtype.value == "wt_percent"
    assert feo.value.point == Decimal("1.5")
    assert feo.identity.fO2_Pa.value == Decimal(str(P_O2_PA))
    assert _condition_amount(feo, "pO2_Pa") == Decimal(str(P_O2_PA))

    assert sulfide.identity.quantity.value is Quantity.SULFIDE_CAPACITY
    assert sulfide.identity.species.formula == "S"
    assert sulfide.identity.phase_role.value is PhaseRole.MELT
    assert sulfide.identity.subtype.is_not_applicable
    assert sulfide.identity.counter_phase_role.is_not_applicable
    assert sulfide.value.point == Decimal("-2.4")
    assert sulfide.evidence.class_.value is EvidenceClass.AUTHOR_ESTIMATE
    assert sulfide.evidence.model == "author_derived"
    assert sulfide.evidence.original_method_class == "author_derived"
    assert sulfide.derivation is not None
    assert sulfide.derivation.relation == SULFIDE_EQUATION
    assert sulfide.derivation.output_unit == "dimensionless"
    assert _condition_amount(sulfide, "pS2_Pa") == Decimal("3")
    assert sulfide.identity.fO2_Pa.value == Decimal(str(P_O2_PA))

    assert chloride.identity.quantity.value is Quantity.CHLORIDE_CAPACITY
    assert chloride.value.point == Decimal("-1.2")
    assert chloride.evidence.class_.value is EvidenceClass.AUTHOR_ESTIMATE
    assert chloride.evidence.model == "author_derived"
    assert chloride.derivation is not None
    assert chloride.derivation.relation == CHLORIDE_EQUATION
    assert _condition_amount(chloride, "pCl2_Pa") == Decimal("4")

    assert glass.identity.species.phase.value is Phase.GLASS
    assert glass.identity.phase_role.value is PhaseRole.GLASS
    assert glass.identity.fO2_Pa.is_unknown
    assert "pO2_Pa" not in glass.point_conditions
    assert "fO2_Pa" not in glass.point_conditions
    assert _condition_amount(glass, "gas_mix") == "CO-CO2"
    assert glass.value.point == Decimal("12.5")

    emitted = {observation.observation_id for observation in result.observations.values()}
    for raw_id in (
        "reject-balance",
        "reject-renormalized",
        "reject-backfill",
        "reject-model-po2",
        "reject-same-phase",
        "reject-no-equation",
    ):
        assert all(not observation_id.endswith(f"::{raw_id}") for observation_id in emitted)

    assert "balance_filled" in _queue_why(result, "reject-balance")
    assert "filling the balance is refused" in _queue_why(result, "reject-balance")
    assert "renormalized" in _queue_why(result, "reject-renormalized")
    assert "pO2_from_closure" in _queue_why(result, "reject-backfill")
    assert "atmosphere back-fill" in _queue_why(result, "reject-backfill")
    assert "model_pO2_Pa" in _queue_why(result, "reject-model-po2")
    assert "distribution ratio phases are the same" in _queue_why(
        result, "reject-same-phase"
    )
    assert "defining_equation" in _queue_why(result, "reject-no-equation")
    for raw_id in ("sample1-log-cs", "sample1-log-ccl"):
        whys = [
            entry.why
            for entry in result.queue
            if entry.observation_id and entry.observation_id.endswith(f"::{raw_id}")
        ]
        assert not any("lineage" in why for why in whys)


def test_ppm_mass_row_is_stored_as_printed_and_a_foreign_basis_is_refused(
    tmp_path,
) -> None:
    """2500 ppm stays 2500. The wt% scale is a separate function, not a twin."""

    doc = _extract()
    oxygen = _located(P_O2_PA, table="3", page=160)
    doc["species"]["Ni"] = {
        "observations": [
            _observation(
                "sample1-ni-ppm",
                quantity="equilibrium_phase_composition",
                phase_label="melt",
                basis="ppm_mass",
                amount_key="component_amount",
                amount=2500,
                table="3",
                page=160,
                conditions={"pO2_Pa": oxygen},
            ),
            _observation(
                "reject-bare-ppm",
                quantity="equilibrium_phase_composition",
                phase_label="melt",
                basis="ppm",
                amount_key="component_amount",
                amount=2500,
                table="3",
                page=160,
                conditions={"pO2_Pa": oxygen},
            ),
        ]
    }
    root = _write_min_tree(tmp_path / "tree", doc)
    result = migrate(root, write=False)
    row = _row(result, "sample1-ni-ppm")
    assert row.identity.quantity.value is Quantity.EQUILIBRIUM_PHASE_COMPOSITION
    assert row.identity.subtype.value == "ppm_mass"
    assert row.value.point == Decimal("2500")
    assert row.value.point != Decimal("0.25")
    assert row.evidence.class_.value is EvidenceClass.MEASURED_DIRECT
    weight = _phase_identity(
        "Ni", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, role=PhaseRole.MELT
    )
    ppm = _phase_identity(
        "Ni",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        subtype="ppm_mass",
    )
    assert profile_for(ppm).required == profile_for(weight).required
    emitted = {observation.observation_id for observation in result.observations.values()}
    assert all(not observation_id.endswith("::reject-bare-ppm") for observation_id in emitted)
    why = _queue_why(result, "reject-bare-ppm")
    assert "basis is not " in why
    assert "ppm_mass" in why
    assert "wt_percent" in why
    assert "mole_fraction" in why


def test_ppm_mass_to_wt_percent_matches_the_part_scales() -> None:
    """1 wt% is 1 part per 100; 1 ppm is 1 part per 1_000_000.

    10_000 ppm is therefore 1 wt%, and 2500 ppm is 0.25 wt%. These
    expected points are that scale, not a second copy of the divisor.
    """

    assert ppm_mass_to_wt_percent(Decimal("10000")) == Decimal("1")
    assert ppm_mass_to_wt_percent(Decimal("2500")) == Decimal("0.25")
    assert ppm_mass_to_wt_percent(Decimal("1")) == Decimal("0.0001")


def test_ppm_mass_phase_row_is_refused_without_calling_the_assemblage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hook(*args, **kwargs):
        raise AssertionError("phase assemblage must not be called")

    monkeypatch.setattr(
        "simulator.battery.score._equilibrate_phase_assemblage", hook
    )
    identity = _phase_identity(
        "Ni",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        subtype="ppm_mass",
    )
    observation = F.observation(
        "ni-ppm",
        "sample-1",
        identity,
        Decimal("2500"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    prediction = predict_with_engine(Engine.MAGEMIN, observation)
    assert prediction.refusal_reason is RefusalReason.COEFFICIENT_BASIS_MISMATCH
    assert prediction.value is None
    assert prediction.refusal_detail["basis"] == "ppm_mass"
    assert prediction.refusal_detail["engine_basis"] == "wt_percent"
    assert "ppm_mass is not converted to wt%" in prediction.refusal_detail["detail"]
    assert prediction.refusal_detail["reason"] == "element_ppm_not_oxide_wt_percent"
    assert "mole_fraction" not in prediction.refusal_detail["detail"]
    assert metric_operation_for_identity(identity) is MetricOperation.DEX


def _bulk() -> Composition:
    return Composition(
        basis="ordered_complete_mole_inventory",
        components=(("SiO2", Decimal("1")), ("MgO", Decimal("1"))),
        amount_basis=AmountBasis.MOLE_FRACTION,
    )


def _with_bulk(observation):
    """Fill composition after migrate so scoring can reach the pressure check."""

    return replace(
        observation,
        identity=replace(observation.identity, composition=State.of(_bulk())),
    )


def _defining_log10_capacity(
    weight_percent: float, p_o2_pa: Decimal, p_anion_pa: Decimal
) -> Decimal:
    """Fincham-Richardson sulfide capacity, with math.sqrt not Decimal.sqrt.

    C_S = (wt% S) * (pO2 / pS2) ** (1/2). The compared number is log10 C_S.
    """

    capacity = weight_percent * math.sqrt(float(p_o2_pa) / float(p_anion_pa))
    return Decimal(str(math.log10(capacity)))


def _charge_balanced_log10_chloride(
    weight_percent: float, p_o2_pa: Decimal, p_cl2_pa: Decimal
) -> Decimal:
    """Charge-balanced chloride capacity, with float powers not Decimal.sqrt.

    C_Cl = (wt% Cl) * fO2**(1/4) / fCl2**(1/2). Fugacity is over 1 bar.
    """

    bar = 1e5
    f_o2 = float(p_o2_pa) / bar
    f_cl2 = float(p_cl2_pa) / bar
    capacity = weight_percent * (f_o2 ** 0.25) / math.sqrt(f_cl2)
    return Decimal(str(math.log10(capacity)))


def _phase_identity(
    formula: str,
    quantity: Quantity,
    *,
    role: PhaseRole,
    counter: PhaseRole | None = None,
    subtype: str | None = "wt_percent",
    fO2_Pa: Decimal | None = Decimal(str(P_O2_PA)),
    total_pressure_Pa: Decimal | None = Decimal("100000"),
) -> Identity:
    phase = Phase.GLASS if role is PhaseRole.GLASS else Phase.L
    kwargs = {
        "quantity": quantity,
        "species": Species(formula, phase),
        "temperature_K": State.of(celsius_to_kelvin(T_C)),
        "phase_role": State.of(role),
        "composition": State.of(_bulk()),
    }
    if subtype is not None:
        kwargs["subtype"] = State.of(subtype)
    if counter is not None:
        kwargs["counter_phase_role"] = State.of(counter)
    if fO2_Pa is not None:
        kwargs["fO2_Pa"] = State.of(fO2_Pa)
    if total_pressure_Pa is not None:
        kwargs["total_pressure_Pa"] = State.of(total_pressure_Pa)
    return Identity(**kwargs)


def test_component_wt_projects_element_labels_through_shared_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.score as score_module

    calls: list[tuple[dict[str, float], str]] = []

    def project(phase_map, element):
        calls.append((dict(phase_map), element))
        return Decimal("42")

    monkeypatch.setattr(
        score_module,
        "element_wt_percent_of_oxide_phase",
        project,
    )
    amount, notices = score_module._component_wt(
        "Ni",
        {"NiO": 100.0},
        oxide=True,
        phase="liquid",
    )

    assert amount == 42.0
    assert notices == ()
    assert calls == [({"NiO": 100.0}, "Ni")]


def test_component_wt_maps_feot_through_total_iron_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.score as score_module
    from simulator.feedstock_composition import feot_equivalent_wt_pct

    phase_map = {"FeO": 30.0, "Fe2O3": 70.0}
    expected = feot_equivalent_wt_pct(phase_map)
    amount, notices = score_module._component_wt(
        "FeOT",
        phase_map,
        oxide=True,
        phase="liquid",
    )

    assert amount == expected
    assert notices == ()

    monkeypatch.setattr(
        score_module,
        "feot_equivalent_wt_pct",
        lambda _phase_map: 0.0,
    )
    mutated, _ = score_module._component_wt(
        "FeOT",
        phase_map,
        oxide=True,
        phase="liquid",
    )
    with pytest.raises(AssertionError):
        assert mutated == expected


def test_unmodelled_phase_component_never_scores_as_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "simulator.battery.score._equilibrate_phase_assemblage",
        lambda *_args, **_kwargs: EquilibriumResult(
            liquid_fraction=1.0,
            phase_compositions={"liquid": {"NiO": 100.0}},
        ),
    )
    identity = _phase_identity(
        "Cu", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, role=PhaseRole.MELT
    )
    observation = F.observation(
        "unmodelled-cu-phase-component",
        "sample-1",
        identity,
        Decimal("0.1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )

    prediction = predict_with_engine(Engine.ALPHAMELTS, observation)

    assert prediction.refusal_reason is RefusalReason.UNSUPPORTED
    assert prediction.refusal_detail["reason"] == "phase_component_absent"
    assert prediction.value is None


def test_absent_glass_is_a_typed_phase_assemblage_disagreement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    predicted_assemblage = ["olivine", "orthopyroxene"]
    monkeypatch.setattr(
        "simulator.battery.score._equilibrate_phase_assemblage",
        lambda *_args, **_kwargs: EquilibriumResult(
            phases_present=predicted_assemblage,
            phase_compositions={
                "olivine": {"SiO2": 40.0},
                "orthopyroxene": {"SiO2": 50.0},
            },
            liquid_fraction=0.0,
        ),
    )
    identity = _phase_identity(
        "SiO2", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, role=PhaseRole.GLASS
    )
    observation = F.observation(
        "predicted-glass-absent",
        "sample-1",
        identity,
        Decimal("65.4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )

    prediction = predict_with_engine(Engine.ALPHAMELTS, observation)

    assert prediction.refusal_reason is RefusalReason.UNSUPPORTED
    assert prediction.value is None
    assert prediction.refusal_detail == {
        "reason": "predicted_phase_absent",
        "phase_role": "glass",
        "engine": "alphamelts",
        "phase": "glass",
        "converged": True,
        "predicted_assemblage": predicted_assemblage,
    }


def _without_experiment_pressure(experiment):
    return replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=Located(
                State.unknown("not printed"),
                locator=F.loc(page=1, section="apparatus"),
            ),
        ),
    )


def _vacuum_text_phase_case():
    experiment = _without_experiment_pressure(
        F.tabulation_experiment(method=MethodToken.TABULATION)
    )
    bench = Bench(
        "bench-vacuum",
        "work-1",
        BenchIdentity(BenchIdentityBasis.DESCRIBED_IN_THIS_WORK),
        pumping_type=F.located("mechanical vacuum pump", page=1, section="apparatus"),
    )
    identity = replace(
        _phase_identity(
            "SiO2",
            Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
            role=PhaseRole.MELT,
            fO2_Pa=None,
            total_pressure_Pa=None,
        ),
        composition=State.of(
            Composition(
                "oxides",
                (("FeO", Decimal("0.2")), ("SiO2", Decimal("0.8"))),
                AmountBasis.MOLE_FRACTION,
            )
        ),
    )
    observation = F.observation(
        "sio2-vacuum-pump-no-bound",
        experiment.experiment_id,
        identity,
        Decimal("5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    return experiment, bench, observation


def _unit_converted_pressure_phase_case(observation_id: str):
    from simulator.battery.migrate import conversion_derivation

    experiment = _without_experiment_pressure(
        F.tabulation_experiment(method=MethodToken.TABULATION)
    )
    identity = _phase_identity(
        "SiO2",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        fO2_Pa=None,
        total_pressure_Pa=None,
    )
    observation = F.observation(
        observation_id,
        experiment.experiment_id,
        identity,
        Decimal("5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    locator = F.loc(page=2, table="pressure")
    pressure = Located(
        State.of(Value.point_of(Decimal("200"))),
        locator=locator,
        inference=conversion_derivation("bar_to_Pa", Decimal("0.002"), locator),
    )
    observation = replace(
        observation,
        point_conditions={
            **(observation.point_conditions or {}),
            "total_pressure_Pa": pressure,
        },
    )
    return experiment, identity, observation


def _vacuum_upper_bound_phase_case():
    experiment, bench, observation = _vacuum_text_phase_case()
    pressure_bound = F.located(
        Value(
            ValueKind.BOUND,
            bound_operator="<=",
            bound_value=Decimal("100"),
        ),
        page=2,
        section="vacuum pressure",
        note="printed vacuum pressure <= 100 Pa",
    )
    experiment = replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=pressure_bound,
        ),
    )
    return experiment, bench, observation


def _vacuum_phase_system_pressure_case(
    identity_pressure_pa: Decimal,
    system_pressure_pa: Decimal,
    *,
    fO2_pa: Decimal | None = None,
):
    experiment, bench, observation = _vacuum_text_phase_case()
    identity = replace(
        observation.identity,
        total_pressure_Pa=State.of(identity_pressure_pa),
        fO2_Pa=None if fO2_pa is None else State.of(fO2_pa),
    )
    observation = replace(
        observation,
        identity=identity,
        point_conditions={
            **(observation.point_conditions or {}),
            "total_pressure_Pa": F.located(system_pressure_pa),
        },
    )
    return experiment, bench, observation


def _vacuum_phase_system_pressure_bound_case():
    experiment, bench, observation = _vacuum_text_phase_case()
    identity = replace(
        observation.identity,
        total_pressure_Pa=State.of(Decimal("5e-5")),
        fO2_Pa=None,
    )
    observation = replace(
        observation,
        identity=identity,
        point_conditions={
            **(observation.point_conditions or {}),
            "total_pressure_Pa": F.located(
                Value(
                    ValueKind.BOUND,
                    bound_operator="<=",
                    bound_value=Decimal("1e-4"),
                )
            ),
        },
    )
    return experiment, bench, observation


def _dex(candidate: Decimal, reference: Decimal) -> Decimal:
    produced = compute_metric(MetricOperation.DEX, candidate, reference)
    assert produced is not None
    assert produced == Decimal(str(math.log10(float(candidate / reference))))
    return produced


def test_phase_rows_score_component_dex_from_the_assemblage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.score import composition_wt_pct

    calls: list[dict] = []

    def hook(
        engine,
        *,
        temperature_C,
        composition_kg,
        fO2_log,
        pressure_bar,
        handles=None,
    ):
        calls.append(
            {
                "engine": engine,
                "temperature_C": temperature_C,
                "composition_kg": dict(composition_kg),
                "fO2_log": fO2_log,
                "pressure_bar": pressure_bar,
            }
        )
        return EquilibriumResult(
            liquid_fraction=1.0,
            phase_compositions={"liquid": {"SiO2": 10.0, "MgO": 40.0}},
        )

    monkeypatch.setattr(
        "simulator.battery.score._equilibrate_phase_assemblage", hook
    )
    identity = _phase_identity("SiO2", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, role=PhaseRole.MELT)
    observation = F.observation(
        "sio2-melt",
        "sample-1",
        identity,
        Decimal("5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    expected_kg = {
        name: amount / 1000.0
        for name, amount in composition_wt_pct(identity.composition.value).items()
    }
    for engine in (Engine.ALPHAMELTS, Engine.MAGEMIN, Engine.THERMOENGINE):
        prediction = predict_with_engine(engine, observation)
        assert prediction.execution.state is ExecutionState.PRODUCED
        assert prediction.execution.call_evidence == "phase_assemblage"
        assert prediction.authority is Authority.BRIDGE
        assert prediction.value == Decimal("10")
        assert prediction.unit == QUANTITY_UNITS[Quantity.EQUILIBRIUM_PHASE_COMPOSITION]
        numeric, reason, _detail = populate_numeric(
            quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
            candidate=prediction.value,
            reference=Decimal("5"),
            source_relation=SourceRelation.INDEPENDENT,
            operation_override=metric_operation_for_identity(identity),
        )
        assert reason is None
        assert numeric is not None
        assert numeric.operation is MetricOperation.DEX
        assert numeric.value == _dex(Decimal("10"), Decimal("5"))

    assert [call["engine"] for call in calls] == [
        Engine.ALPHAMELTS,
        Engine.MAGEMIN,
        Engine.THERMOENGINE,
    ]
    for call in calls:
        assert call["fO2_log"] == -4.0
        assert call["fO2_log"] != -9.0
        assert call["pressure_bar"] == 1.0
        assert call["pressure_bar"] != 1e-6
        assert call["temperature_C"] == float(
            celsius_to_kelvin(T_C) - Decimal("273.15")
        )
        assert call["composition_kg"] == expected_kg
        assert set(call["composition_kg"]) == {"SiO2", "MgO"}


def test_phase_row_uses_flagged_ambient_air_fO2_when_unprinted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.fo2_ladder import resolve_row_fo2

    calls: list[dict] = []

    def hook(
        _engine,
        *,
        temperature_C,
        composition_kg,
        fO2_log,
        pressure_bar,
        solute_fugacity_bar=None,
        solute_fugacity_parameter=None,
        handles=None,
        redox_mode=None,
    ):
        calls.append({"fO2_log": fO2_log, "pressure_bar": pressure_bar})
        return EquilibriumResult(
            liquid_fraction=1.0,
            phase_compositions={"liquid": {"SiO2": 10.0}},
        )

    monkeypatch.setattr(
        "simulator.battery.score._equilibrate_phase_assemblage", hook
    )
    experiment = _without_experiment_pressure(
        F.tabulation_experiment(method=MethodToken.TABULATION)
    )
    identity = _phase_identity(
        "SiO2",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        fO2_Pa=None,
        total_pressure_Pa=None,
    )
    observation = F.observation(
        "sio2-no-fo2-non-vacuum",
        experiment.experiment_id,
        identity,
        Decimal("5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )

    resolved = resolve_row_fo2(
        experiment,
        None,
        observation,
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
    )
    prediction = predict_with_engine(
        Engine.ALPHAMELTS, observation, experiment=experiment
    )

    assert resolved is not None and resolved.route == "ambient_air_default"
    assert prediction.execution.state is ExecutionState.PRODUCED
    assert len(calls) == 1
    assert calls[0]["fO2_log"] == resolved.log10_fO2_bar
    assert calls[0]["pressure_bar"] == pytest.approx(1.01325)
    assert any(
        notice.origin == "fo2_ladder"
        and "stated_default_fo2:" in notice.reason
        and notice.authority is Authority.EXTRAPOLATED
        for notice in prediction.notices
    )
    assert prediction.identity is not None
    assert prediction.identity.fO2_Pa is not None
    assert prediction.identity.fO2_Pa.is_value
    assert prediction.identity.total_pressure_Pa is not None
    assert prediction.identity.total_pressure_Pa.value == Decimal("101325")
    pressure_notice = next(
        notice
        for notice in prediction.notices
        if "stated_default_total_pressure:" in notice.reason
    )
    assert "defaulted_fields=total_pressure_Pa" in pressure_notice.reason
    assert "original_reason=" in pressure_notice.reason
    assert "default=1 atm = 101325 Pa = 1.01325 bar" in pressure_notice.reason
    assert pressure_notice.authority is Authority.EXTRAPOLATED
    assert (
        FLAGGED_STRATUM_STATED_DEFAULT_TOTAL_PRESSURE
        in flagged_strata((pressure_notice,))
    )


def test_vacuum_pump_text_without_bound_uses_one_bar_and_blocks_ambient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.battery.fo2_ladder import resolve_row_fo2

    calls: list[dict] = []

    def hook(
        _engine,
        *,
        temperature_C,
        composition_kg,
        fO2_log,
        pressure_bar,
        solute_fugacity_bar=None,
        solute_fugacity_parameter=None,
        handles=None,
        redox_mode=None,
    ):
        calls.append({"fO2_log": fO2_log, "pressure_bar": pressure_bar})
        return EquilibriumResult(
            liquid_fraction=1.0,
            phase_compositions={"liquid": {"SiO2": 10.0}},
        )

    monkeypatch.setattr(
        "simulator.battery.score._equilibrate_phase_assemblage", hook
    )
    experiment, bench, observation = _vacuum_text_phase_case()
    resolved = resolve_row_fo2(
        experiment,
        bench,
        observation,
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
    )
    prediction = predict_with_engine(
        Engine.ALPHAMELTS,
        observation,
        experiment=experiment,
        bench=bench,
    )

    assert resolved is not None
    assert resolved.route != "ambient_air_default"
    assert prediction.execution.state is ExecutionState.PRODUCED
    assert calls == [
        {"fO2_log": resolved.log10_fO2_bar, "pressure_bar": 1.0}
    ]
    assert prediction.identity is not None
    assert prediction.identity.total_pressure_Pa is not None
    assert prediction.identity.total_pressure_Pa.value == Decimal("100000")
    pressure_notice = next(
        notice
        for notice in prediction.notices
        if "stated_default_total_pressure:" in notice.reason
    )
    assert "vacuum study; no printed total-pressure point or bound" in pressure_notice.reason
    assert "condensed-phase default" in pressure_notice.reason
    assert "default=1 bar = 100000 Pa" in pressure_notice.reason
    assert pressure_notice.authority is Authority.EXTRAPOLATED
    assert (
        FLAGGED_STRATUM_STATED_DEFAULT_TOTAL_PRESSURE
        in flagged_strata((pressure_notice,))
    )


def test_mutation_dropping_vacuum_text_detection_breaks_both_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.waypoints as waypoints
    from simulator.battery.fo2_ladder import resolve_row_fo2

    experiment, bench, observation = _vacuum_text_phase_case()
    monkeypatch.setattr(waypoints, "_is_vacuum_study", lambda *_args, **_kwargs: False)
    resolved = resolve_row_fo2(
        experiment,
        bench,
        observation,
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
    )
    pressure_input = _phase_total_pressure_input(
        observation.identity,
        observation,
        experiment,
        bench,
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
    )

    assert resolved is not None
    assert pressure_input is not None
    with pytest.raises(AssertionError):
        assert resolved.route != "ambient_air_default"
    with pytest.raises(AssertionError):
        assert pressure_input[0] == Decimal("1")


def test_unit_converted_printed_pressure_reaches_the_phase_scorer() -> None:
    experiment, identity, observation = _unit_converted_pressure_phase_case(
        "sio2-unit-converted-pressure"
    )

    resolved = _phase_total_pressure_input(
        identity,
        observation,
        experiment,
        None,
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
    )

    assert resolved is not None
    pressure_bar, pressure_identity, notice = resolved
    assert pressure_bar == Decimal("0.002")
    assert pressure_identity.total_pressure_Pa is not None
    assert pressure_identity.total_pressure_Pa.value == Decimal("200")
    assert notice is None


def test_unit_converted_pressure_bound_preserves_printed_provenance() -> None:
    from simulator.battery.migrate import conversion_derivation
    from simulator.battery.source_oxygen import pressure_has_only_unit_conversion

    locator = F.loc(page=2, table="pressure")
    pressure = Located(
        State.of(
            Value(
                ValueKind.BOUND,
                bound_operator="<",
                bound_value=Decimal("0.0001"),
            )
        ),
        locator=locator,
        inference=conversion_derivation("bar_to_Pa", Decimal("1e-9"), locator),
    )

    assert pressure_has_only_unit_conversion(pressure)


def test_mutation_dropping_converted_pressure_breaks_printed_point_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.waypoints as waypoints
    experiment, identity, observation = _unit_converted_pressure_phase_case(
        "sio2-mutated-unit-converted-pressure"
    )
    monkeypatch.setattr(
        waypoints, "_printed_total_pressure_evidence_pa", lambda *_args: ()
    )

    mutated = _phase_total_pressure_input(
        identity,
        observation,
        experiment,
        None,
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
    )

    assert mutated is not None
    with pytest.raises(AssertionError):
        assert mutated[0] == Decimal("0.002")


def test_vacuum_upper_bound_above_one_pa_is_the_flagged_engine_pressure() -> None:
    experiment, bench, observation = _vacuum_upper_bound_phase_case()

    resolved = _phase_total_pressure_input(
        observation.identity,
        observation,
        experiment,
        bench,
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
    )

    assert resolved is not None
    pressure_bar, pressure_identity, notice = resolved
    assert pressure_bar == Decimal("0.001")
    assert pressure_identity.total_pressure_Pa is not None
    assert pressure_identity.total_pressure_Pa.value == Decimal("100")
    assert notice is not None
    assert "vacuum_total_pressure_upper_bound" in notice.reason
    assert "printed vacuum total-pressure upper bound=100 Pa" in notice.reason
    assert "default=printed vacuum total-pressure upper bound=100 Pa=0.001 bar" in notice.reason
    assert notice.authority is Authority.EXTRAPOLATED


@pytest.mark.parametrize(
    ("identity_pressure_pa", "system_pressure_pa", "fO2_pa"),
    (
        ("5e-5", "1e-4", None),
        ("0.5", "100000", "5e-6"),
    ),
)
def test_phase_pressure_uses_prediction_selected_point_and_caps_commanded_po2(
    identity_pressure_pa: str,
    system_pressure_pa: str,
    fO2_pa: str | None,
) -> None:
    from simulator.battery.fo2_ladder import resolve_row_fo2
    from simulator.physical_constants import BAR_PA_DECIMAL

    identity_pressure = Decimal(identity_pressure_pa)
    system_pressure = Decimal(system_pressure_pa)
    experiment, bench, observation = _vacuum_phase_system_pressure_case(
        identity_pressure,
        system_pressure,
        fO2_pa=None if fO2_pa is None else Decimal(fO2_pa),
    )

    phase_pressure = _phase_total_pressure_input(
        observation.identity,
        observation,
        experiment,
        bench,
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
    )
    resolved_fo2 = resolve_row_fo2(
        experiment,
        bench,
        observation,
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
    )

    assert phase_pressure is not None
    assert phase_pressure[0] * BAR_PA_DECIMAL == system_pressure
    assert phase_pressure[1].total_pressure_Pa is not None
    assert phase_pressure[1].total_pressure_Pa.value == system_pressure
    assert resolved_fo2 is not None
    commanded_po2_bar = (
        Decimal(str(resolved_fo2.po2_bar))
        if resolved_fo2.po2_bar is not None
        else Decimal(str(math.pow(10.0, resolved_fo2.log10_fO2_bar)))
    )
    assert commanded_po2_bar * BAR_PA_DECIMAL <= phase_pressure[0] * BAR_PA_DECIMAL


def test_phase_pressure_uses_selected_vacuum_bound_and_caps_commanded_po2() -> None:
    from simulator.battery.fo2_ladder import resolve_row_fo2
    from simulator.physical_constants import BAR_PA_DECIMAL

    experiment, bench, observation = _vacuum_phase_system_pressure_bound_case()
    phase_pressure = _phase_total_pressure_input(
        observation.identity,
        observation,
        experiment,
        bench,
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
    )
    resolved_fo2 = resolve_row_fo2(
        experiment,
        bench,
        observation,
        quantity=Quantity.ACTIVITY,
    )

    assert phase_pressure is not None
    assert phase_pressure[0] * BAR_PA_DECIMAL == Decimal("1e-4")
    assert phase_pressure[1].total_pressure_Pa is not None
    assert phase_pressure[1].total_pressure_Pa.value == Decimal("1e-4")
    assert phase_pressure[2] is not None
    assert "vacuum_total_pressure_upper_bound" in phase_pressure[2].reason
    assert resolved_fo2 is not None
    assert resolved_fo2.route == "vacuum_total_pressure_upper_bound"
    assert resolved_fo2.po2_bar is not None
    commanded_po2_pa = Decimal(str(resolved_fo2.po2_bar)) * BAR_PA_DECIMAL
    assert commanded_po2_pa == Decimal("1e-4")
    assert commanded_po2_pa <= phase_pressure[0] * BAR_PA_DECIMAL


@pytest.mark.parametrize(
    ("record_kind", "identity_pressure_pa", "system_pressure_pa", "fO2_pa"),
    (
        ("point", "5e-5", "1e-4", None),
        ("point", "0.5", "100000", "5e-6"),
        ("bound", "5e-5", "1e-4", None),
    ),
)
def test_mutation_identity_first_pressure_breaks_phase_pressure_pin(
    monkeypatch: pytest.MonkeyPatch,
    record_kind: str,
    identity_pressure_pa: str,
    system_pressure_pa: str,
    fO2_pa: str | None,
) -> None:
    import simulator.battery.waypoints as waypoints
    from simulator.physical_constants import BAR_PA_DECIMAL

    identity_pressure = Decimal(identity_pressure_pa)
    system_pressure = Decimal(system_pressure_pa)
    if record_kind == "bound":
        experiment, bench, observation = _vacuum_phase_system_pressure_bound_case()
    else:
        experiment, bench, observation = _vacuum_phase_system_pressure_case(
            identity_pressure,
            system_pressure,
            fO2_pa=None if fO2_pa is None else Decimal(fO2_pa),
        )

    production_selection = waypoints._prediction_pressure_selection

    def identity_first_fallback(identity, observation, experiment, bench):
        selected, _pressure, evidence = production_selection(
            identity, observation, experiment, bench
        )
        values = tuple(value for _source, _candidate, value in evidence)
        return (
            selected,
            waypoints._preferred_printed_total_pressure_point_or_upper_bound_pa(
                values
            ),
            evidence,
        )

    monkeypatch.setattr(
        waypoints, "_prediction_pressure_selection", identity_first_fallback
    )
    mutated = _phase_total_pressure_input(
        observation.identity,
        observation,
        experiment,
        bench,
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
    )

    assert mutated is not None
    with pytest.raises(AssertionError):
        assert mutated[0] * BAR_PA_DECIMAL == system_pressure


def test_mutation_dropping_large_vacuum_bound_breaks_bound_pressure_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.waypoints as waypoints

    experiment, bench, observation = _vacuum_upper_bound_phase_case()
    original = waypoints._printed_total_pressure_evidence_pa
    monkeypatch.setattr(
        waypoints,
        "_printed_total_pressure_evidence_pa",
        lambda *args: tuple(
            evidence
            for evidence in original(*args)
            if evidence[2].kind is ValueKind.POINT
        ),
    )

    mutated = _phase_total_pressure_input(
        observation.identity,
        observation,
        experiment,
        bench,
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
    )

    assert mutated is not None
    with pytest.raises(AssertionError):
        assert mutated[0] == Decimal("0.001")


def test_mutation_using_one_bar_for_non_vacuum_pressure_breaks_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.score as scoring

    experiment = _without_experiment_pressure(
        F.tabulation_experiment(method=MethodToken.TABULATION)
    )
    identity = _phase_identity(
        "SiO2",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        fO2_Pa=None,
        total_pressure_Pa=None,
    )
    observation = F.observation(
        "sio2-mutated-pressure-default",
        experiment.experiment_id,
        identity,
        Decimal("5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )

    monkeypatch.setattr(scoring, "ATM_PA_DECIMAL", scoring.BAR_PA_DECIMAL)
    mutated = _phase_total_pressure_input(
        identity,
        observation,
        experiment,
        None,
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
    )

    assert mutated is not None
    assert mutated[0] == Decimal("1")
    with pytest.raises(AssertionError):
        assert mutated[0] == Decimal("1.01325")


def test_vacuum_pressure_route_supplies_the_phase_pressure_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict] = []

    def hook(
        _engine,
        *,
        temperature_C,
        composition_kg,
        fO2_log,
        pressure_bar,
        solute_fugacity_bar=None,
        solute_fugacity_parameter=None,
        handles=None,
        redox_mode=None,
    ):
        calls.append({"fO2_log": fO2_log, "pressure_bar": pressure_bar})
        return EquilibriumResult(
            liquid_fraction=1.0,
            phase_compositions={"liquid": {"SiO2": 10.0}},
        )

    monkeypatch.setattr(
        "simulator.battery.score._equilibrate_phase_assemblage", hook
    )
    experiment, bench, observation = _vacuum_text_phase_case()
    vacuum_bound = F.located(
        Value(
            ValueKind.BOUND,
            bound_operator="<=",
            bound_value=Decimal("0.1"),
        ),
        page=2,
        section="vacuum pressure",
        note="printed vacuum pressure <= 0.1 Pa",
    )
    experiment = replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=vacuum_bound,
        ),
    )
    prediction = predict_with_engine(
        Engine.ALPHAMELTS,
        observation,
        experiment=experiment,
        bench=bench,
    )

    assert prediction.execution.state is ExecutionState.PRODUCED
    assert calls[0]["pressure_bar"] == pytest.approx(1e-6)
    assert prediction.identity is not None
    assert prediction.identity.total_pressure_Pa is not None
    assert prediction.identity.total_pressure_Pa.value == Decimal("0.1")
    assert any(
        "vacuum_total_pressure_upper_bound" in notice.reason
        for notice in prediction.notices
    )


def test_phase_row_still_refuses_missing_composition_before_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(
        "simulator.battery.score._equilibrate_phase_assemblage",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )
    identity = replace(
        _phase_identity(
            "SiO2",
            Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
            role=PhaseRole.MELT,
            fO2_Pa=None,
            total_pressure_Pa=None,
        ),
        composition=State.unknown("not printed"),
    )
    observation = F.observation(
        "sio2-no-composition",
        "sample-1",
        identity,
        Decimal("5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )

    prediction = predict_with_engine(Engine.ALPHAMELTS, observation)

    assert prediction.refusal_reason is RefusalReason.IDENTITY_INCOMPLETE
    assert prediction.refusal_detail["reason"] == "missing_input"
    assert prediction.refusal_detail["input"] == "composition"
    assert prediction.execution.state is ExecutionState.NOT_PROBED
    assert calls == []


def test_phase_rows_reuse_engine_handle_and_refuse_emfile_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.diagnostic_helpers.binary_pot_battery import EngineHandle
    from simulator.diagnostic_helpers import binary_pot_battery

    opened: list[EngineHandle] = []

    class FakeBackend:
        def __init__(self) -> None:
            self.read_fd, self.write_fd = os.pipe()
            self.closed = False
            self.close_calls = 0

        def equilibrate(self, **_kwargs) -> EquilibriumResult:
            return EquilibriumResult(
                liquid_fraction=1.0,
                phase_compositions={"liquid": {"SiO2": 10.0, "MgO": 40.0}},
            )

        def close(self) -> None:
            self.close_calls += 1
            if self.closed:
                return
            os.close(self.read_fd)
            os.close(self.write_fd)
            self.closed = True

    def open_fake_engine(name: str) -> EngineHandle:
        handle = EngineHandle(
            name=name,
            backend=FakeBackend(),
            available=True,
            unavailable_reason=None,
            takes_fo2=False,
            supports_intrinsic_fo2=False,
        )
        opened.append(handle)
        return handle

    monkeypatch.setattr(binary_pot_battery, "open_battery_engine", open_fake_engine)
    experiment = F.tabulation_experiment()
    work = F.work()
    identity = _phase_identity(
        "SiO2", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, role=PhaseRole.MELT
    )
    observations = {
        f"phase-worker-reuse-{index}": F.observation(
            f"phase-worker-reuse-{index}",
            experiment.experiment_id,
            identity,
            Decimal("5"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id=work.work_id,
        )
        for index in range(32)
    }
    context = ScoreContext(
        works={work.work_id: work},
        experiments={experiment.experiment_id: experiment},
        observations=observations,
    )
    import simulator.battery.score as score_module

    residuals, _candidates, _events = score_module._score_store_with_decisions(
        context,
        engines=(Engine.THERMOENGINE,),
        include_diagnostics=False,
    )
    assert len(residuals) == 32
    assert all(residual.numeric is not None for residual in residuals)
    assert len(opened) == 1, f"opened {len(opened)} engine handles for 32 rows"
    assert opened[0].backend.close_calls == 1
    observation = observations["phase-worker-reuse-0"]

    def fail_to_start(_name: str) -> EngineHandle:
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(binary_pot_battery, "open_battery_engine", fail_to_start)
    failed_prediction = predict_with_engine(
        Engine.THERMOENGINE, observation, handles={}
    )
    context = ScoreContext(
        works={work.work_id: work},
        experiments={experiment.experiment_id: experiment},
        observations={observation.observation_id: observation},
    )
    residual, _candidate = compile_residual(
        observation,
        Engine.THERMOENGINE,
        context=context,
        prediction=failed_prediction,
        comparison_ids={observation.observation_id},
    )
    assert failed_prediction.value is None
    assert failed_prediction.refusal_reason is RefusalReason.ATTEMPTED_UNAVAILABLE
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert not residual.score_eligible
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.ATTEMPTED_UNAVAILABLE


@pytest.mark.parametrize(
    "engine",
    (
        pytest.param(Engine.THERMOENGINE, id="thermoengine"),
        pytest.param(Engine.MAGEMIN, id="magemin"),
    ),
)
def test_phase_rows_reopen_cached_handle_after_transport_death(
    monkeypatch: pytest.MonkeyPatch, engine: Engine
) -> None:
    from simulator.diagnostic_helpers.binary_pot_battery import EngineHandle
    from simulator.diagnostic_helpers import binary_pot_battery
    from simulator.engine_pool import EngineWorkerDied

    opened: list[EngineHandle] = []
    backends: list[object] = []

    class FakeBackend:
        def __init__(self, *, dies: bool) -> None:
            self.live = True
            self.close_calls = 0
            self.dies = dies

        def is_available(self) -> bool:
            return self.live

        def equilibrate(self, **_kwargs) -> EquilibriumResult:
            if self.dies:
                self.dies = False
                self.live = False
                raise EngineWorkerDied("call", "fake worker exited")
            if not self.live:
                raise AssertionError("a closed transport was reused")
            return EquilibriumResult(
                liquid_fraction=1.0,
                phase_compositions={"liquid": {"SiO2": 10.0, "MgO": 40.0}},
            )

        def close(self) -> None:
            self.close_calls += 1
            self.live = False

    def open_fake_engine(name: str) -> EngineHandle:
        backend = FakeBackend(dies=not opened)
        backends.append(backend)
        handle = EngineHandle(
            name=name,
            backend=backend,
            available=True,
            unavailable_reason=None,
            takes_fo2=False,
            supports_intrinsic_fo2=False,
        )
        opened.append(handle)
        return handle

    monkeypatch.setattr(binary_pot_battery, "open_battery_engine", open_fake_engine)
    work = F.work()
    experiment = F.tabulation_experiment()
    identity = _phase_identity(
        "SiO2", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, role=PhaseRole.MELT
    )
    observations = {
        f"phase-worker-death-{index}": F.observation(
            f"phase-worker-death-{index}",
            experiment.experiment_id,
            identity,
            Decimal("5"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id=work.work_id,
        )
        for index in range(2)
    }
    context = ScoreContext(
        works={work.work_id: work},
        experiments={experiment.experiment_id: experiment},
        observations=observations,
    )

    predictions: list[EnginePrediction] = []

    def capture_prediction(engine, observation, *, handles, **kwargs):
        prediction = predict_with_engine(
            engine, observation, handles=handles, **kwargs
        )
        predictions.append(prediction)
        return prediction

    import simulator.battery.score as score_module

    residuals, _candidates, _events = score_module._score_store_with_decisions(
        context,
        engines=(engine,),
        include_diagnostics=False,
        predict=capture_prediction,
    )
    by_id = {residual.reference: residual for residual in residuals}
    assert by_id["phase-worker-death-0"].numeric is None
    assert len(predictions) == 2
    assert predictions[0].value is None
    assert predictions[1].value == Decimal("10")
    assert by_id["phase-worker-death-1"].numeric is not None
    assert len(opened) == 2
    assert backends[0].close_calls >= 1
    assert backends[1].close_calls == 1


def test_magemin_worker_lifecycle_result_is_transport_refusal_in_score_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import Future
    from functools import wraps
    from pathlib import Path
    from types import SimpleNamespace

    from simulator.diagnostic_helpers import binary_pot_battery
    from simulator.diagnostic_helpers.binary_pot_battery import EngineHandle
    from simulator.engine_pool import EngineWorkerDied
    from simulator.melt_backend.magemin import MAGEMinBackend

    class FailedPool:
        def __init__(self) -> None:
            self.close_calls = 0

        def submit(self, *_args, **_kwargs):
            future = Future()
            future.set_exception(
                EngineWorkerDied("call", "fake MAGEMin worker exited")
            )
            return future

        def close(self, *, cancel_pending: bool = False) -> None:
            self.close_calls += 1

    pool = FailedPool()
    backend = MAGEMinBackend()
    backend._available = True
    backend._bridge = "subprocess"
    backend._binary_path = Path("/fake/MAGEMin")
    pool.workers = (SimpleNamespace(
        name="MAGEMin subprocess pool slot 0",
        _bootstrap_args=(
            str(backend._binary_path.resolve()),
            backend._database,
            dict(backend._config),
        ),
    ),)
    backend._subprocess_pool = pool
    results: list[EquilibriumResult] = []
    equilibrate = backend.equilibrate

    @wraps(equilibrate)
    def capture_result(*args, **kwargs):
        result = equilibrate(*args, **kwargs)
        results.append(result)
        return result

    backend.equilibrate = capture_result
    handle = EngineHandle(
        name="magemin",
        backend=backend,
        available=True,
        unavailable_reason=None,
        takes_fo2=False,
        supports_intrinsic_fo2=False,
    )
    monkeypatch.setattr(
        binary_pot_battery, "open_battery_engine", lambda _name: handle
    )

    work = F.work()
    experiment = F.tabulation_experiment()
    identity = _phase_identity(
        "SiO2", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, role=PhaseRole.MELT
    )
    observation = F.observation(
        "magemin-worker-lifecycle",
        experiment.experiment_id,
        identity,
        Decimal("5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=work.work_id,
    )
    context = ScoreContext(
        works={work.work_id: work},
        experiments={experiment.experiment_id: experiment},
        observations={observation.observation_id: observation},
    )
    predictions: list[EnginePrediction] = []

    def capture_prediction(engine, observation, *, handles, **kwargs):
        prediction = predict_with_engine(
            engine, observation, handles=handles, **kwargs
        )
        predictions.append(prediction)
        return prediction

    import simulator.battery.score as score_module

    residuals, _candidates, _events = score_module._score_store_with_decisions(
        context,
        engines=(Engine.MAGEMIN,),
        include_diagnostics=False,
        predict=capture_prediction,
    )

    assert len(results) == 1
    assert results[0].status == "not_converged"
    assert (
        results[0].diagnostics["backend_failure_exception"] == "EngineWorkerDied"
    )
    assert len(predictions) == 1
    prediction = predictions[0]
    assert prediction.refusal_reason is RefusalReason.ATTEMPTED_UNAVAILABLE
    assert (
        prediction.refusal_detail["reason"] == "engine_transport_error:magemin"
    )
    assert prediction.value is None
    assert len(residuals) == 1
    residual = residuals[0]
    assert residual.status is ResidualStatus.REFUSED
    assert residual.numeric is None
    assert residual.refusal is not None
    assert (
        residual.refusal.detail["reason"] == "engine_transport_error:magemin"
    )
    assert not residual.score_eligible
    assert pool.close_calls == 1

    monkeypatch.setattr(
        score_module,
        "_equilibrate_phase_assemblage",
        lambda *_args, **_kwargs: EquilibriumResult(
            status="not_converged",
            diagnostics={"backend_status_reason": "no_convergence"},
        ),
    )
    physical_nonconvergence = predict_with_engine(
        Engine.MAGEMIN, observation, handles={}
    )
    assert physical_nonconvergence.refusal_reason is RefusalReason.UNSUPPORTED
    assert physical_nonconvergence.refusal_detail["reason"] == (
        "phase_assemblage_unavailable"
    )
    assert physical_nonconvergence.refusal_detail["engine_status"] == (
        "not_converged"
    )
    assert physical_nonconvergence.refusal_detail["backend_status_reason"] == (
        "no_convergence"
    )


def test_phase_prediction_closes_replacement_for_read_only_handle_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.diagnostic_helpers.binary_pot_battery import EngineHandle
    from simulator.diagnostic_helpers import binary_pot_battery

    class FakeBackend:
        def __init__(self, *, live: bool) -> None:
            self.live = live
            self.close_calls = 0

        def is_available(self) -> bool:
            return self.live

        def equilibrate(self, **_kwargs) -> EquilibriumResult:
            assert self.live
            return EquilibriumResult(
                liquid_fraction=1.0,
                phase_compositions={"liquid": {"SiO2": 10.0, "MgO": 40.0}},
            )

        def close(self) -> None:
            self.close_calls += 1
            self.live = False

    stale_backend = FakeBackend(live=False)
    stale = EngineHandle(
        name=Engine.THERMOENGINE.value,
        backend=stale_backend,
        available=True,
        unavailable_reason=None,
        takes_fo2=False,
        supports_intrinsic_fo2=False,
    )
    opened: list[EngineHandle] = []

    def open_fake_engine(name: str) -> EngineHandle:
        handle = EngineHandle(
            name=name,
            backend=FakeBackend(live=True),
            available=True,
            unavailable_reason=None,
            takes_fo2=False,
            supports_intrinsic_fo2=False,
        )
        opened.append(handle)
        return handle

    monkeypatch.setattr(binary_pot_battery, "open_battery_engine", open_fake_engine)
    work = F.work()
    experiment = F.tabulation_experiment()
    identity = _phase_identity(
        "SiO2", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, role=PhaseRole.MELT
    )
    observation = F.observation(
        "phase-read-only-handles",
        experiment.experiment_id,
        identity,
        Decimal("5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=work.work_id,
    )

    prediction = predict_with_engine(
        Engine.THERMOENGINE,
        observation,
        handles=MappingProxyType({Engine.THERMOENGINE.value: stale}),
    )

    assert prediction.value == Decimal("10")
    assert len(opened) == 1
    assert opened[0].backend.close_calls == 1


def test_alphamelts_phase_score_surfaces_invalid_oxide_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kill mutation: discard_phase_oxide_projection_notices."""

    def hook(
        engine,
        *,
        temperature_C,
        composition_kg,
        fO2_log,
        pressure_bar,
        handles=None,
    ):
        return EquilibriumResult(
            liquid_fraction=1.0,
            phase_compositions={
                "liquid": {
                    "SiO2_Liq": 10.0,
                    "FeO": float("nan"),
                    "CaO": 0.0,
                }
            },
        )

    monkeypatch.setattr(
        "simulator.battery.score._equilibrate_phase_assemblage", hook
    )
    identity = _phase_identity(
        "SiO2", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, role=PhaseRole.MELT
    )
    observation = F.observation(
        "sio2-melt-repaired-map",
        "sample-1",
        identity,
        Decimal("5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    prediction = predict_with_engine(Engine.ALPHAMELTS, observation)

    assert prediction.execution.state is ExecutionState.PRODUCED
    assert prediction.value == Decimal("10")
    assert [notice.kind for notice in prediction.notices] == [
        NoticeKind.INPUT_OMITTED,
        NoticeKind.INPUT_OMITTED,
    ]
    assert any(
        "phase_compositions field 'FeO'" in notice.reason
        for notice in prediction.notices
    )
    assert any(
        "phase_compositions field 'CaO'" in notice.reason
        for notice in prediction.notices
    )
    assert all(
        notice.origin == "engine:alphamelts" for notice in prediction.notices
    )

    numeric, reason, _detail = populate_numeric(
        quantity=Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        candidate=prediction.value,
        reference=Decimal("5"),
        source_relation=SourceRelation.INDEPENDENT,
        operation_override=metric_operation_for_identity(identity),
    )
    assert reason is None
    assert numeric is not None
    assert numeric.value == _dex(Decimal("10"), Decimal("5"))


def test_closed_phase_residual_keeps_derived_dex_decision_band(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.score as score_module

    # metric_operation_for_identity calls metric_operation in the defining
    # module. Patch that module so the negative control still lands after
    # the score_metrics move.
    owner = sys.modules[score_module.metric_operation.__module__]
    metric_operation = owner.metric_operation
    monkeypatch.setattr(
        owner,
        "metric_operation",
        lambda quantity: (
            MetricOperation.ABSOLUTE
            if quantity is Quantity.EQUILIBRIUM_PHASE_COMPOSITION
            else metric_operation(quantity)
        ),
    )
    work = F.work()
    experiment = F.tabulation_experiment()
    identity = _phase_identity(
        "SiO2", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, role=PhaseRole.MELT
    )
    observations = tuple(
        F.observation(
            f"phase-band-{index}",
            experiment.experiment_id,
            identity,
            Decimal(value),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id=f"phase-source-{index}",
        )
        for index, value in enumerate(("10", "20", "40"))
    )
    context = ScoreContext(
        works={work.work_id: work},
        experiments={experiment.experiment_id: experiment},
        observations={row.observation_id: row for row in observations},
        extract_review={row.source_id: "reviewed" for row in observations},
        hostname="test",
    )

    def predict(engine, reference, **_kwargs):
        return EnginePrediction(
            engine=engine,
            channel="test-phase",
            execution=Execution(
                state=ExecutionState.PRODUCED,
                call_evidence="phase-band-test",
            ),
            value=Decimal("5"),
            unit=QUANTITY_UNITS[Quantity.EQUILIBRIUM_PHASE_COMPOSITION],
            authority=Authority.CERTIFIED,
            coefficient_sources=(),
            lineage_complete=False,
            identity=reference.identity,
        )

    residuals, _candidates = score_store(
        context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        rail=Rail.MELT_ACTIVITY,
        predict=predict,
    )

    residual = next(
        row for row in residuals if row.reference == observations[0].observation_id
    )
    assert residual.numeric is not None
    assert residual.numeric.operation is MetricOperation.DEX
    assert residual.numeric.decision_band is not None
    assert residual.numeric.decision_band.unit == "dimensionless"


def test_distribution_ratio_dex_uses_both_phase_amounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hook(
        engine, *, temperature_C, composition_kg, fO2_log, pressure_bar,
        handles=None,
    ):
        return EquilibriumResult(
            liquid_fraction=1.0,
            phase_compositions={
                "slag": {"FeO": 10.0},
                "metal": {"FeO": 5.0},
            },
        )

    monkeypatch.setattr(
        "simulator.battery.score._equilibrate_phase_assemblage", hook
    )
    identity = _phase_identity(
        "FeO",
        Quantity.DISTRIBUTION_RATIO,
        role=PhaseRole.SLAG,
        counter=PhaseRole.METAL,
    )
    observation = F.observation(
        "feo-l",
        "sample-1",
        identity,
        Decimal("1"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    prediction = predict_with_engine(Engine.MAGEMIN, observation)
    assert prediction.value == Decimal("2")
    numeric, reason, _detail = populate_numeric(
        quantity=Quantity.DISTRIBUTION_RATIO,
        candidate=prediction.value,
        reference=Decimal("1"),
        source_relation=SourceRelation.INDEPENDENT,
        operation_override=metric_operation_for_identity(identity),
    )
    assert reason is None
    assert numeric is not None
    assert numeric.value == _dex(Decimal("2"), Decimal("1"))
    assert rail_for_quantity(Quantity.DISTRIBUTION_RATIO, species_formula="FeO") is Rail.REDOX
    for formula in ("Cr2O3", "MnO", "TiO2", "P2O5"):
        assert (
            rail_for_quantity(Quantity.DISTRIBUTION_RATIO, species_formula=formula)
            is Rail.REDOX
        )
    assert (
        rail_for_quantity(Quantity.DISTRIBUTION_RATIO, species_formula="SiO2")
        is Rail.MELT_ACTIVITY
    )
    assert no_headline_rail_reason(
        Quantity.DISTRIBUTION_RATIO, species_formula="SiO2"
    ) != "distribution_ratio_not_multivalent"
    assert rail_for_quantity(Quantity.EQUILIBRIUM_PHASE_COMPOSITION) is Rail.MELT_ACTIVITY
    assert rail_for_quantity(Quantity.SULFIDE_CAPACITY) is Rail.MELT_ACTIVITY
    assert rail_for_quantity(Quantity.CHLORIDE_CAPACITY) is Rail.MELT_ACTIVITY


def test_non_phase_engines_refuse_and_the_refusal_is_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict] = []

    def hook(
        engine,
        *,
        temperature_C,
        composition_kg,
        fO2_log,
        pressure_bar,
        solute_fugacity_bar=None,
        solute_fugacity_parameter=None,
        handles=None,
        redox_mode=None,
    ):
        calls.append({"engine": engine, "pressure_bar": pressure_bar})
        return EquilibriumResult(
            liquid_fraction=1.0,
            phase_compositions={"liquid": {"SiO2": 10.0}},
        )

    monkeypatch.setattr(
        "simulator.battery.score._equilibrate_phase_assemblage", hook
    )
    composition = _phase_identity(
        "SiO2", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, role=PhaseRole.MELT
    )
    composition_observation = F.observation(
        "sio2-melt",
        "sample-1",
        composition,
        Decimal("5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    mole = _phase_identity(
        "SiO2",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        subtype="mole_fraction",
    )
    mole_observation = F.observation(
        "sio2-mole",
        "sample-1",
        mole,
        Decimal("0.4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    capacity = _phase_identity(
        "S",
        Quantity.SULFIDE_CAPACITY,
        role=PhaseRole.MELT,
        subtype=None,
    )
    capacity_observation = F.observation(
        "log-cs",
        "sample-1",
        capacity,
        Decimal("-2.4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    missing_pressure = _phase_identity(
        "SiO2",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        total_pressure_Pa=None,
    )
    missing_pressure_observation = F.observation(
        "sio2-no-p",
        "sample-1",
        missing_pressure,
        Decimal("5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )

    for engine in (Engine.VAPOROCK, Engine.OPENIMCC, Engine.INTERNAL_ANALYTICAL):
        prediction = predict_with_engine(engine, composition_observation)
        assert prediction.execution.state is ExecutionState.UNSUPPORTED
        assert prediction.refusal_reason is RefusalReason.ENGINE_DOES_NOT_REPORT_PHASE_COMPOSITION
        assert prediction.value is None

    mole_prediction = predict_with_engine(Engine.MAGEMIN, mole_observation)
    assert mole_prediction.refusal_reason is RefusalReason.COEFFICIENT_BASIS_MISMATCH
    assert mole_prediction.value is None

    capacity_prediction = predict_with_engine(Engine.MAGEMIN, capacity_observation)
    assert capacity_prediction.execution.state is ExecutionState.UNSUPPORTED
    assert (
        capacity_prediction.refusal_reason
        is RefusalReason.ENGINE_DOES_NOT_MODEL_SULFUR
    )

    pressure_prediction = predict_with_engine(Engine.ALPHAMELTS, missing_pressure_observation)
    assert pressure_prediction.execution.state is ExecutionState.PRODUCED
    assert pressure_prediction.value == Decimal("10")
    assert calls == [{"engine": Engine.ALPHAMELTS, "pressure_bar": pytest.approx(1.01325)}]
    assert any(
        "stated_default_total_pressure:" in notice.reason
        and notice.authority is Authority.EXTRAPOLATED
        for notice in pressure_prediction.notices
    )

    phase_prediction = predict_with_engine(Engine.VAPOROCK, composition_observation)
    phase_residual = Residual(
        key=f"{composition_observation.observation_id}::{Engine.VAPOROCK.value}",
        reference=composition_observation.observation_id,
        execution=Execution(state=phase_prediction.execution.state),
        rail=Rail.MELT_ACTIVITY,
        status=ResidualStatus.REFUSED,
        source_relation=SourceRelation.INDEPENDENT,
        score_eligible=False,
        exclusions=(),
        notices=(),
        refusal=ResidualRefusal(
            reason=phase_prediction.refusal_reason,
            detail=dict(phase_prediction.refusal_detail),
        ),
    )
    capacity_residual = Residual(
        key=f"{capacity_observation.observation_id}::{Engine.MAGEMIN.value}",
        reference=capacity_observation.observation_id,
        execution=Execution(state=capacity_prediction.execution.state),
        rail=Rail.MELT_ACTIVITY,
        status=ResidualStatus.REFUSED,
        source_relation=SourceRelation.INDEPENDENT,
        score_eligible=False,
        exclusions=(),
        notices=(),
        refusal=ResidualRefusal(
            reason=capacity_prediction.refusal_reason,
            detail=dict(capacity_prediction.refusal_detail),
        ),
    )
    census = refusal_census((phase_residual, capacity_residual))
    assert sum(census.values()) == 2
    assert any(
        RefusalReason.ENGINE_DOES_NOT_REPORT_PHASE_COMPOSITION.value in key
        for key in census
    )
    assert any(
        RefusalReason.ENGINE_DOES_NOT_MODEL_SULFUR.value in key for key in census
    )

    context = ScoreContext(
        works={},
        experiments={},
        observations={
            composition_observation.observation_id: composition_observation,
            capacity_observation.observation_id: capacity_observation,
        },
    )
    accumulator = _ScorePayloadAccumulator(
        context, (Engine.VAPOROCK, Engine.MAGEMIN)
    )
    phase_payload = residual_to_plain(phase_residual)
    capacity_payload = residual_to_plain(capacity_residual)
    assert _residual_engine_observable(phase_payload) is True
    assert _residual_engine_observable(capacity_payload) is True
    accumulator.add(phase_payload)
    accumulator.add(capacity_payload)
    assert sum(accumulator.refusal_counts.values()) == 2


def test_phase_rows_refuse_mass_percent_identity_as_engine_moles() -> None:
    identity = _phase_identity(
        "SiO2", Quantity.EQUILIBRIUM_PHASE_COMPOSITION, role=PhaseRole.MELT
    )
    mass_percent_identity = replace(
        identity,
        composition=State.of(
            Composition(
                basis="printed_phase_composition",
                components=(("SiO2", Decimal("60")), ("MgO", Decimal("40"))),
                amount_basis=AmountBasis.MASS_PERCENT,
            )
        ),
    )
    observation = F.observation(
        "sio2-melt-mass-percent",
        "sample-1",
        mass_percent_identity,
        Decimal("5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )

    prediction = predict_with_engine(Engine.MAGEMIN, observation)

    assert prediction.execution.state is ExecutionState.UNSUPPORTED
    assert prediction.authority is Authority.REFUSED
    assert prediction.refusal_reason is RefusalReason.COEFFICIENT_BASIS_MISMATCH
    assert prediction.refusal_detail["identity_amount_basis"] == "mass_percent"


def test_printed_experiment_pressure_reaches_the_scorer(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []

    def hook(
        engine, *, temperature_C, composition_kg, fO2_log, pressure_bar,
        handles=None,
    ):
        calls.append(
            {
                "engine": engine,
                "pressure_bar": pressure_bar,
                "fO2_log": fO2_log,
                "temperature_C": temperature_C,
            }
        )
        return EquilibriumResult(
            liquid_fraction=1.0,
            phase_compositions={"liquid": {"SiO2": 10.0}},
        )

    monkeypatch.setattr(
        "simulator.battery.score._equilibrate_phase_assemblage", hook
    )
    printed = Decimal("100000")
    root = _write_min_tree(
        tmp_path / "with-pressure", _extract_with_printed_pressure("100000")
    )
    migrated = _with_bulk(_row(migrate(root, write=False), "sample1-sio2-melt"))
    assert migrated.identity.total_pressure_Pa.is_value
    assert migrated.identity.total_pressure_Pa.value == printed
    assert migrated.identity.total_pressure_Pa.is_not_applicable is False
    prediction = predict_with_engine(Engine.ALPHAMELTS, migrated)
    assert prediction.execution.state is ExecutionState.PRODUCED
    assert prediction.value == Decimal("10")
    assert len(calls) == 1
    assert calls[0]["pressure_bar"] == float(printed / Decimal("1e5"))
    assert calls[0]["pressure_bar"] != 1e-6
    assert calls[0]["fO2_log"] == -4.0
    assert calls[0]["fO2_log"] != -9.0

    calls.clear()
    bare = _write_min_tree(tmp_path / "no-pressure", _extract())
    missing = _with_bulk(_row(migrate(bare, write=False), "sample1-sio2-melt"))
    assert missing.identity.total_pressure_Pa.is_unknown
    assert missing.identity.total_pressure_Pa.is_not_applicable is False
    # d-460: absent pressure is a stated default on a callable engine path.
    defaulted = predict_with_engine(Engine.ALPHAMELTS, missing)
    assert defaulted.execution.state is ExecutionState.PRODUCED
    assert defaulted.value == Decimal("10")
    assert len(calls) == 1
    assert calls[0]["pressure_bar"] == pytest.approx(1.01325)
    assert defaulted.identity is not None
    assert defaulted.identity.total_pressure_Pa is not None
    assert defaulted.identity.total_pressure_Pa.value == Decimal("101325")
    pressure_notice = next(
        notice
        for notice in defaulted.notices
        if "stated_default_total_pressure:" in notice.reason
    )
    assert "default=1 atm = 101325 Pa = 1.01325 bar" in pressure_notice.reason
    assert (
        FLAGGED_STRATUM_STATED_DEFAULT_TOTAL_PRESSURE
        in flagged_strata((pressure_notice,))
    )


def test_legacy_alignment_axes_match_the_stored_ratchet() -> None:
    payload = yaml.safe_load(
        (REPO_ROOT / DECISION_BAND_RATCHET_RELATIVE_PATH).read_text(encoding="utf-8")
    )
    groups = payload["groups"]
    assert groups
    stored = tuple(groups[0]["group_key"]["axes"])
    assert "phase_role" not in stored
    assert "counter_phase_role" not in stored
    for group in groups:
        assert tuple(group["group_key"]["axes"]) == stored
    assert _alignment_axes(profile_for(F.o2_identity())) == stored
    phase_axes = _alignment_axes(
        profile_for(
            _phase_identity(
                "SiO2",
                Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
                role=PhaseRole.MELT,
            )
        )
    )
    assert phase_axes == stored + ("phase_role", "counter_phase_role")
    ratio_axes = _alignment_axes(
        profile_for(
            _phase_identity(
                "FeO",
                Quantity.DISTRIBUTION_RATIO,
                role=PhaseRole.SLAG,
                counter=PhaseRole.METAL,
            )
        )
    )
    assert "phase_role" in ratio_axes
    assert "counter_phase_role" in ratio_axes
    assert ratio_axes != stored


def _capacity_observation(
    observation_id: str,
    quantity: Quantity,
    formula: str,
    *,
    fO2_Pa: Decimal,
    anion_key: str,
    anion_pa: Decimal,
    relation: str,
    reference: Decimal,
):
    identity = _phase_identity(
        formula,
        quantity,
        role=PhaseRole.MELT,
        subtype=None,
        fO2_Pa=fO2_Pa,
    )
    observation = F.observation(
        observation_id,
        "sample-1",
        identity,
        reference,
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
        derivation=Derivation(
            relation=relation,
            inputs=(),
            parameters=(),
            output_unit="dimensionless",
        ),
    )
    conditions = dict(observation.point_conditions or {})
    conditions[anion_key] = F.located(anion_pa)
    return replace(observation, point_conditions=conditions)


def test_capacity_scores_only_when_the_adapter_declares_the_solute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend
    from simulator.melt_backend.magemin import MAGEMinBackend
    from simulator.melt_backend.thermoengine import ThermoEngineBackend

    assert AlphaMELTSBackend.models_dissolved_sulfur is False
    assert AlphaMELTSBackend.models_dissolved_chloride is False
    assert MAGEMinBackend.models_dissolved_sulfur is False
    assert ThermoEngineBackend.models_dissolved_chloride is False
    monkeypatch.setattr(AlphaMELTSBackend, "models_dissolved_sulfur", True)
    monkeypatch.setattr(ThermoEngineBackend, "models_dissolved_chloride", True)

    calls: list[dict] = []

    def hook(
        engine,
        *,
        temperature_C,
        composition_kg,
        fO2_log,
        pressure_bar,
        solute_fugacity_bar=None,
        solute_fugacity_parameter=None,
        handles=None,
    ):
        calls.append(
            {
                "engine": engine,
                "pressure_bar": pressure_bar,
                "fO2_log": fO2_log,
                "solute_fugacity_bar": solute_fugacity_bar,
                "solute_fugacity_parameter": solute_fugacity_parameter,
            }
        )
        element = "S" if solute_fugacity_parameter == "sulfur_fugacity_bar" else "Cl"
        return EquilibriumResult(
            liquid_fraction=1.0,
            phase_compositions={"liquid": {element: 1.0}},
        )

    monkeypatch.setattr(
        "simulator.battery.score._equilibrate_phase_assemblage", hook
    )
    sulfur_oxygen = Decimal("10000")
    sulfur_anion = Decimal("100")
    sulfur = _capacity_observation(
        "log-cs",
        Quantity.SULFIDE_CAPACITY,
        "S",
        fO2_Pa=sulfur_oxygen,
        anion_key="pS2_Pa",
        anion_pa=sulfur_anion,
        relation=SULFIDE_EQUATION,
        reference=Decimal("-2.4"),
    )
    chloride_oxygen = Decimal(str(P_O2_PA))
    chloride_anion = Decimal(str(P_O2_PA))
    chloride = _capacity_observation(
        "log-ccl",
        Quantity.CHLORIDE_CAPACITY,
        "Cl",
        fO2_Pa=chloride_oxygen,
        anion_key="pCl2_Pa",
        anion_pa=chloride_anion,
        relation=CHLORIDE_EQUATION,
        reference=Decimal("-1.2"),
    )
    sulfur_expected = _defining_log10_capacity(1.0, sulfur_oxygen, sulfur_anion)
    chloride_expected = _charge_balanced_log10_chloride(
        1.0, chloride_oxygen, chloride_anion
    )
    assert sulfur_expected == Decimal("1.0")
    assert chloride_expected == Decimal("1.0")

    scored = predict_with_engine(Engine.ALPHAMELTS, sulfur)
    assert scored.execution.state is ExecutionState.PRODUCED
    assert scored.execution.call_evidence == "phase_assemblage"
    assert scored.value == sulfur_expected
    sulfur_numeric, sulfur_reason, _detail = populate_numeric(
        quantity=Quantity.SULFIDE_CAPACITY,
        candidate=scored.value,
        reference=Decimal("-2.4"),
        source_relation=SourceRelation.INDEPENDENT,
        operation_override=metric_operation_for_identity(sulfur.identity),
    )
    assert sulfur_reason is None
    assert sulfur_numeric is not None
    assert sulfur_numeric.operation is MetricOperation.ABSOLUTE
    assert sulfur_numeric.value == sulfur_expected - Decimal("-2.4")

    refused = predict_with_engine(Engine.MAGEMIN, sulfur)
    assert refused.execution.state is ExecutionState.UNSUPPORTED
    assert refused.refusal_reason is RefusalReason.ENGINE_DOES_NOT_MODEL_SULFUR
    assert refused.value is None

    chloride_scored = predict_with_engine(Engine.THERMOENGINE, chloride)
    assert chloride_scored.execution.state is ExecutionState.PRODUCED
    assert chloride_scored.value == chloride_expected
    chloride_refused = predict_with_engine(Engine.ALPHAMELTS, chloride)
    assert (
        chloride_refused.refusal_reason
        is RefusalReason.ENGINE_DOES_NOT_MODEL_CHLORIDE
    )
    assert chloride_refused.value is None
    assert [call["engine"] for call in calls] == [
        Engine.ALPHAMELTS,
        Engine.THERMOENGINE,
    ]
    assert calls[0]["solute_fugacity_parameter"] == "sulfur_fugacity_bar"
    assert calls[0]["solute_fugacity_bar"] == float(sulfur_anion / Decimal("1e5"))
    assert calls[0]["fO2_log"] == -1.0
    assert calls[0]["pressure_bar"] == 1.0
    assert calls[1]["solute_fugacity_parameter"] == "chloride_fugacity_bar"
    assert calls[1]["solute_fugacity_bar"] == float(chloride_anion / Decimal("1e5"))
    assert calls[1]["fO2_log"] == -4.0

    sulfur_residual = Residual(
        key=f"{sulfur.observation_id}::{Engine.MAGEMIN.value}",
        reference=sulfur.observation_id,
        execution=Execution(state=refused.execution.state),
        rail=Rail.MELT_ACTIVITY,
        status=ResidualStatus.REFUSED,
        source_relation=SourceRelation.INDEPENDENT,
        score_eligible=False,
        exclusions=(),
        notices=(),
        refusal=ResidualRefusal(
            reason=refused.refusal_reason,
            detail=dict(refused.refusal_detail),
        ),
    )
    chloride_residual = Residual(
        key=f"{chloride.observation_id}::{Engine.ALPHAMELTS.value}",
        reference=chloride.observation_id,
        execution=Execution(state=chloride_refused.execution.state),
        rail=Rail.MELT_ACTIVITY,
        status=ResidualStatus.REFUSED,
        source_relation=SourceRelation.INDEPENDENT,
        score_eligible=False,
        exclusions=(),
        notices=(),
        refusal=ResidualRefusal(
            reason=chloride_refused.refusal_reason,
            detail=dict(chloride_refused.refusal_detail),
        ),
    )
    assert _residual_engine_observable(residual_to_plain(sulfur_residual)) is True
    assert _residual_engine_observable(residual_to_plain(chloride_residual)) is True
    census = refusal_census((sulfur_residual, chloride_residual))
    assert any(
        RefusalReason.ENGINE_DOES_NOT_MODEL_SULFUR.value in key for key in census
    )
    assert any(
        RefusalReason.ENGINE_DOES_NOT_MODEL_CHLORIDE.value in key for key in census
    )


def test_chloride_capacity_sanity_point_is_log10_one() -> None:
    """1 wt% Cl at fO2 = fCl2 = 10 Pa is log10 C_Cl = 1. Same law, any spelling."""

    from simulator.battery.score import (
        _log10_printed_capacity,
        _recognised_capacity_law,
    )

    spellings = (
        CHLORIDE_EQUATION,
        "log10 C_Cl = log10(wt% Cl) + (1/4) log10(fO2) - (1/2) log10(fCl2)",
        "C_Cl = (wt% Cl) / sqrt(f(Cl2)) * f(O2)^(1/4), Thomas and Wood 2021 eq 2",
        "C_Cl = (wt% Cl)·fO2^(1/4)/fCl2^(1/2)",
        "C_Cl = (wt% Cl) * fO2**(0.25) / fCl2**(0.5)",
    )
    independent = _charge_balanced_log10_chloride(
        1.0, Decimal("10"), Decimal("10")
    )
    assert independent == Decimal("1.0")
    laws = []
    for relation in spellings:
        law = _recognised_capacity_law(Quantity.CHLORIDE_CAPACITY, relation)
        assert law is not None
        assert law.identity == "chloride_charge_balance"
        scored = _log10_printed_capacity(
            Decimal("1"), Decimal("10"), Decimal("10"), law
        )
        assert scored == independent
        laws.append(law)
    assert all(law is laws[0] for law in laws)
    assert (
        _recognised_capacity_law(
            Quantity.CHLORIDE_CAPACITY, SULFIDE_EXPONENT_ON_CHLORIDE
        )
        is None
    )
    assert _recognised_capacity_law(Quantity.SULFIDE_CAPACITY, CHLORIDE_EQUATION) is None
    sulfide = _recognised_capacity_law(Quantity.SULFIDE_CAPACITY, SULFIDE_EQUATION)
    assert sulfide is not None
    assert sulfide.identity == "fincham_richardson"
    assert sulfide is not laws[0]


def test_unknown_capacity_equation_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.melt_backend.alphamelts import AlphaMELTSBackend
    from simulator.melt_backend.thermoengine import ThermoEngineBackend

    monkeypatch.setattr(AlphaMELTSBackend, "models_dissolved_sulfur", True)
    monkeypatch.setattr(ThermoEngineBackend, "models_dissolved_chloride", True)
    calls: list[Engine] = []

    def hook(
        engine,
        *,
        temperature_C,
        composition_kg,
        fO2_log,
        pressure_bar,
        solute_fugacity_bar=None,
        solute_fugacity_parameter=None,
    ):
        calls.append(engine)
        return EquilibriumResult(
            liquid_fraction=1.0,
            phase_compositions={"liquid": {"S": 1.0, "Cl": 1.0}},
        )

    monkeypatch.setattr(
        "simulator.battery.score._equilibrate_phase_assemblage", hook
    )
    chloride_rows = (
        SULFIDE_EXPONENT_ON_CHLORIDE,
        "C_Cl = (wt% Cl) * fO2 / fCl2",
        "log CCl = 1.601 + (4470 XCa) / T",
    )
    for relation in chloride_rows:
        observation = _capacity_observation(
            "unknown-ccl",
            Quantity.CHLORIDE_CAPACITY,
            "Cl",
            fO2_Pa=Decimal("10"),
            anion_key="pCl2_Pa",
            anion_pa=Decimal("10"),
            relation=relation,
            reference=Decimal("-1.2"),
        )
        refused = predict_with_engine(Engine.THERMOENGINE, observation)
        assert refused.value is None
        assert refused.authority is Authority.REFUSED
        assert refused.execution.state is ExecutionState.UNSUPPORTED
        assert (
            refused.refusal_reason
            is RefusalReason.CAPACITY_DEFINITION_NOT_IMPLEMENTED
        )
        assert refused.refusal_detail["input"] == "defining_equation"
        assert (
            refused.refusal_detail["reason"]
            == RefusalReason.CAPACITY_DEFINITION_NOT_IMPLEMENTED.value
        )
    sulfide = _capacity_observation(
        "unknown-cs",
        Quantity.SULFIDE_CAPACITY,
        "S",
        fO2_Pa=Decimal("10000"),
        anion_key="pS2_Pa",
        anion_pa=Decimal("100"),
        relation="C_S = (wt% S) * fO2 / fS2",
        reference=Decimal("-2.4"),
    )
    sulfide_refused = predict_with_engine(Engine.ALPHAMELTS, sulfide)
    assert sulfide_refused.value is None
    assert (
        sulfide_refused.refusal_reason
        is RefusalReason.CAPACITY_DEFINITION_NOT_IMPLEMENTED
    )
    assert calls == []


# CIAAW: Si = 28.085, O = 15.999, Ca = 40.078.
# SiO2 = 60.083, CaO = 56.077.
# w(SiO2) = 100 * 0.5 * 60.083 / (0.5 * 60.083 + 0.5 * 56.077)
#         = 3004.15 / 58.08
# The ruling's 51.72 uses rounded masses 60.08 and 56.08. This literal
# does not call oxide_molar_mass.
_HAND_EQUAL_MOLE_SIO2_WT = Decimal("3004.15") / Decimal("58.08")


def _assert_near(got: Decimal, expected: Decimal) -> None:
    assert abs(got - expected) < Decimal("1e-12")


def test_equal_mole_silica_lime_wt_percent_is_the_hand_value() -> None:
    fractions = {"SiO2": Decimal("0.5"), "CaO": Decimal("0.5")}
    wt, reason = phase_mole_fractions_to_component_wt_percent("SiO2", fractions)
    assert reason is None
    assert wt is not None
    _assert_near(wt, _HAND_EQUAL_MOLE_SIO2_WT)
    cao, cao_reason = phase_mole_fractions_to_component_wt_percent("CaO", fractions)
    assert cao_reason is None
    assert cao is not None
    _assert_near(wt + cao, Decimal(100))


def test_prose_mole_percent_divides_by_100_then_uses_the_same_wt_rule() -> None:
    """50 mol% is x = 0.50. t-1600's bulk map converter is not this path."""

    assert mole_percent_to_mole_fraction(Decimal("50")) == Decimal("0.5")
    assert mole_percent_to_mole_fraction(Decimal("66.8")) == Decimal("0.668")
    printed = {"SiO2": Decimal("50"), "CaO": Decimal("50")}
    wt, reason = phase_printed_mole_amounts_to_wt_percent(
        "SiO2", printed, mole_percent=True
    )
    assert reason is None
    assert wt is not None
    _assert_near(wt, _HAND_EQUAL_MOLE_SIO2_WT)


def test_unclosed_mole_fraction_set_stays_refused() -> None:
    """Babaian-shaped liquid: 0.391 + 0.074 + 0.448 = 0.913. Do not renormalise."""

    fractions = {
        "FeO": Decimal("0.391"),
        "MgO": Decimal("0.074"),
        "SiO2": Decimal("0.448"),
    }
    assert sum(fractions.values(), Decimal(0)) == Decimal("0.913")
    wt, reason = phase_mole_fractions_to_component_wt_percent("SiO2", fractions)
    assert wt is None
    assert reason == "phase_mole_fraction_set_unclosed"


def test_non_engine_oxide_sibling_refuses_the_whole_mole_set() -> None:
    fractions = {"SiO2": Decimal("0.5"), "CrO1.5": Decimal("0.5")}
    wt, reason = phase_mole_fractions_to_component_wt_percent("SiO2", fractions)
    assert wt is None
    assert reason == "phase_sibling_not_engine_map_oxide"
    own, own_reason = phase_mole_fractions_to_component_wt_percent(
        "FeO1.5", {"FeO1.5": Decimal(1)}
    )
    assert own is None
    assert own_reason == "phase_component_not_engine_map_oxide"


def test_engine_map_oxide_key_is_the_printed_key_not_an_alias() -> None:
    assert is_engine_map_oxide_key("SiO2") is True
    assert is_engine_map_oxide_key("V2O5") is True
    assert is_engine_map_oxide_key("FeO") is True
    assert is_engine_map_oxide_key("Fe2O3") is True
    assert is_engine_map_oxide_key("CrO1.5") is False
    assert is_engine_map_oxide_key("FeOT") is False
    assert is_engine_map_oxide_key("FeO1.5") is False
    assert is_engine_map_oxide_key("Ni") is False
    assert is_engine_map_oxide_key("Mo") is False
    assert is_engine_map_oxide_key("SnO2") is False
    assert is_engine_map_oxide_key("CaF2") is False


def test_oxide_key_ppm_mass_is_ppm_over_1e4() -> None:
    """2500 ppm = 0.25 wt%. 10000 ppm = 1 wt%. The literal is the scale."""

    wt, reason = phase_ppm_mass_as_wt_percent("SiO2", Decimal("2500"))
    assert reason is None
    assert wt == Decimal("0.25")
    one, one_reason = phase_ppm_mass_as_wt_percent("CaO", Decimal("10000"))
    assert one_reason is None
    assert one == Decimal(1)
    refused, refused_reason = phase_ppm_mass_as_wt_percent("Mo", Decimal("1377"))
    assert refused is None
    assert refused_reason == "element_ppm_not_oxide_wt_percent"


def _assemblage_hook(store: list[dict]):
    def hook(engine, *, temperature_C, composition_kg, fO2_log, pressure_bar, handles=None, **kwargs):
        store.append({"engine": engine})
        return EquilibriumResult(
            liquid_fraction=1.0,
            phase_compositions={"liquid": {"SiO2": 10.0, "CaO": 40.0, "FeO": 20.0}},
        )

    return hook


def test_closed_mole_fraction_reaches_the_assemblage_and_the_hand_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        "simulator.battery.score._equilibrate_phase_assemblage",
        _assemblage_hook(calls),
    )
    work = F.work()
    experiment = F.tabulation_experiment(work_id=work.work_id)
    sio2 = _phase_identity(
        "SiO2",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        subtype="mole_fraction",
    )
    cao = _phase_identity(
        "CaO",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        subtype="mole_fraction",
    )
    metal = _phase_identity(
        "SiO2",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.METAL,
        subtype="mole_fraction",
    )
    sio2_row = F.observation(
        "sio2-melt",
        experiment.experiment_id,
        sio2,
        Decimal("0.5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="mole-phase-source",
    )
    cao_row = F.observation(
        "cao-melt",
        experiment.experiment_id,
        cao,
        Decimal("0.5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="mole-phase-source",
    )
    # A different phase role, and a different experiment, must not enter the sum.
    metal_row = F.observation(
        "sio2-metal",
        experiment.experiment_id,
        metal,
        Decimal("0.9"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="mole-phase-source",
    )
    other = F.observation(
        "sio2-other-run",
        "other-experiment",
        sio2,
        Decimal("0.9"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="mole-phase-source",
    )
    context = ScoreContext(
        works={work.work_id: work},
        experiments={experiment.experiment_id: experiment},
        observations={
            sio2_row.observation_id: sio2_row,
            cao_row.observation_id: cao_row,
            metal_row.observation_id: metal_row,
            other.observation_id: other,
        },
        extract_review={sio2_row.source_id: "reviewed"},
        hostname="test",
    )
    residual, _ = compile_residual(
        sio2_row,
        Engine.MAGEMIN,
        context=context,
        comparison_ids={sio2_row.observation_id},
    )
    assert calls, residual.refusal
    assert residual.numeric is not None
    expected = compute_metric(
        MetricOperation.DEX, Decimal("10"), _HAND_EQUAL_MOLE_SIO2_WT
    )
    assert expected is not None
    assert residual.numeric.value is not None
    _assert_near(residual.numeric.value, expected)


def test_unclosed_mole_fraction_siblings_do_not_call_the_assemblage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hook(*args, **kwargs):
        raise AssertionError("phase assemblage must not be called")

    monkeypatch.setattr("simulator.battery.score._equilibrate_phase_assemblage", hook)
    identity = _phase_identity(
        "SiO2",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        subtype="mole_fraction",
    )
    observation = F.observation(
        "sio2-unclosed",
        "sample-1",
        identity,
        Decimal("0.448"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    prediction = predict_with_engine(
        Engine.MAGEMIN,
        observation,
        phase_siblings={
            "FeO": Decimal("0.391"),
            "MgO": Decimal("0.074"),
            "SiO2": Decimal("0.448"),
        },
    )
    assert prediction.value is None
    assert prediction.refusal_reason is RefusalReason.COEFFICIENT_BASIS_MISMATCH
    assert prediction.refusal_detail["reason"] == "phase_mole_fraction_set_unclosed"


def test_mole_fraction_without_siblings_stays_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hook(*args, **kwargs):
        raise AssertionError("phase assemblage must not be called")

    monkeypatch.setattr("simulator.battery.score._equilibrate_phase_assemblage", hook)
    identity = _phase_identity(
        "SiO2",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        subtype="mole_fraction",
    )
    observation = F.observation(
        "sio2-no-siblings",
        "sample-1",
        identity,
        Decimal("0.5"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    prediction = predict_with_engine(Engine.MAGEMIN, observation)
    assert prediction.value is None
    assert prediction.refusal_reason is RefusalReason.COEFFICIENT_BASIS_MISMATCH
    assert prediction.refusal_detail["reason"] == "phase_mole_fraction_siblings_unavailable"


def test_mole_sibling_rows_keep_experiment_order_and_append_reference() -> None:
    """Foreign experiments are skipped; a missing reference stays last."""

    reference_identity = _phase_identity(
        "SiO2",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        subtype="mole_fraction",
    )
    sibling_identity = _phase_identity(
        "CaO",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        subtype="mole_fraction",
    )
    reference = F.observation(
        "phase-reference",
        "phase-experiment",
        reference_identity,
        Decimal("0.6"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="phase-source",
    )
    foreign = F.observation(
        "foreign-phase-row",
        "other-experiment",
        reference_identity,
        Decimal("0.2"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="phase-source",
    )
    sibling = F.observation(
        "phase-sibling",
        "phase-experiment",
        sibling_identity,
        Decimal("0.4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="phase-source",
    )

    amounts, refusal = _phase_mole_sibling_amounts(
        (foreign, sibling), reference, reference_present=False
    )

    assert refusal is None
    assert amounts is not None
    assert tuple(amounts.items()) == (
        ("CaO", Decimal("0.4")),
        ("SiO2", Decimal("0.6")),
    )


def test_mole_sibling_reference_id_collision_keeps_global_append_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A same-id row in another experiment suppresses the external reference."""

    def hook(*args, **kwargs):
        raise AssertionError("incomplete phase amounts must refuse before assembly")

    monkeypatch.setattr("simulator.battery.score._equilibrate_phase_assemblage", hook)
    work = F.work()
    experiment_a = F.tabulation_experiment(
        experiment_id="phase-experiment-a",
        T_K=celsius_to_kelvin(T_C),
    )
    experiment_b = F.tabulation_experiment(
        experiment_id="phase-experiment-b",
        T_K=celsius_to_kelvin(T_C),
    )
    reference_identity = _phase_identity(
        "SiO2",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        subtype="mole_fraction",
    )
    sibling_identity = _phase_identity(
        "CaO",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        subtype="mole_fraction",
    )
    reference = F.observation(
        "colliding-phase-id",
        experiment_a.experiment_id,
        reference_identity,
        Decimal("0.6"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="phase-collision-source",
    )
    foreign = F.observation(
        reference.observation_id,
        experiment_b.experiment_id,
        reference_identity,
        Decimal("0.6"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=reference.source_id,
    )
    sibling = F.observation(
        "phase-collision-cao",
        experiment_a.experiment_id,
        sibling_identity,
        Decimal("0.4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id=reference.source_id,
    )
    context = ScoreContext(
        works={work.work_id: work},
        experiments={
            experiment_a.experiment_id: experiment_a,
            experiment_b.experiment_id: experiment_b,
        },
        observations={foreign.observation_id: foreign, sibling.observation_id: sibling},
        extract_review={reference.source_id: "reviewed"},
        hostname="test",
    )

    residual, _ = compile_residual(
        reference,
        Engine.MAGEMIN,
        context=context,
        comparison_ids={reference.observation_id},
    )

    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.COEFFICIENT_BASIS_MISMATCH
    assert residual.refusal.detail["reason"] == "phase_mole_fraction_component_absent"


def test_duplicate_mole_fraction_component_stays_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two SiO2 rows in one phase point are not summed twice."""

    def hook(*args, **kwargs):
        raise AssertionError("phase assemblage must not be called")

    monkeypatch.setattr("simulator.battery.score._equilibrate_phase_assemblage", hook)
    identity = _phase_identity(
        "SiO2",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        subtype="mole_fraction",
    )
    work = F.work()
    experiment = F.tabulation_experiment(work_id=work.work_id)
    first = F.observation(
        "sio2-dup-a",
        experiment.experiment_id,
        identity,
        Decimal("0.4"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="dup-mole-source",
    )
    second = F.observation(
        "sio2-dup-b",
        experiment.experiment_id,
        identity,
        Decimal("0.6"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="dup-mole-source",
    )
    context = ScoreContext(
        works={work.work_id: work},
        experiments={experiment.experiment_id: experiment},
        observations={
            first.observation_id: first,
            second.observation_id: second,
        },
        extract_review={first.source_id: "reviewed"},
        hostname="test",
    )
    residual, _ = compile_residual(
        first,
        Engine.MAGEMIN,
        context=context,
        comparison_ids={first.observation_id},
    )
    assert residual.numeric is None
    assert residual.refusal is not None
    assert residual.refusal.reason is RefusalReason.COEFFICIENT_BASIS_MISMATCH
    assert residual.refusal.detail["reason"] == "phase_mole_fraction_duplicate_component"


def test_stored_wt_percent_sentences_match_the_funnelrule_groups() -> None:
    """The table cuts three labels. The stored sentence is that group."""

    stored = (
        "Electron-microprobe wt.% as printed; elemental component in quenched silicate glass.",
        "Analyzed glass composition, mass%; each glass composition is normalized to 100%.",
        "ICP-OES measured oxide wt.% as printed.",
    )
    for text in stored:
        assert effective_phase_basis(text) == "wt_percent"
    assert effective_phase_basis("Cu2O mass percent in Spinel phase") is None
    assert effective_phase_basis("oxide wt.%") is None
    assert effective_phase_basis("oxide mole percent") is None
    assert effective_phase_basis("Si concentration in copper button; wt ppm") is None


def test_prose_weight_percent_is_scored_as_wt_percent_without_rewriting_subtype(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        "simulator.battery.score._equilibrate_phase_assemblage",
        _assemblage_hook(calls),
    )
    identity = _phase_identity(
        "SiO2",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        subtype="oxide wt%",
    )
    token = _phase_identity(
        "SiO2",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        subtype="wt_percent",
    )
    assert "phase_role" in profile_for(token).required
    assert "phase_role" not in profile_for(identity).required
    assert identity.subtype.value == "oxide wt%"
    assert metric_operation_for_identity(identity) is MetricOperation.DEX
    observation = F.observation(
        "sio2-prose-wt",
        "sample-1",
        identity,
        Decimal("30.7"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    prediction = predict_with_engine(Engine.MAGEMIN, observation)
    assert prediction.execution.state is ExecutionState.PRODUCED
    assert prediction.value == Decimal("10")
    assert prediction.identity.subtype.value == "oxide wt%"
    assert calls
    missing_role = replace(identity, phase_role=None)
    missing = F.observation(
        "sio2-prose-no-role",
        "sample-1",
        missing_role,
        Decimal("30.7"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    refused = predict_with_engine(Engine.MAGEMIN, missing)
    assert refused.refusal_reason is RefusalReason.IDENTITY_INCOMPLETE
    assert refused.refusal_detail == {"reason": "missing_input", "input": "phase_role"}


def test_glass_prose_wt_percent_uses_the_existing_liquid_phase_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        "simulator.battery.score._equilibrate_phase_assemblage",
        _assemblage_hook(calls),
    )
    identity = _phase_identity(
        "SiO2",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.GLASS,
        subtype="Analyzed glass composition, mass%",
    )
    observation = F.observation(
        "glass-sio2",
        "sample-1",
        identity,
        Decimal("52"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    prediction = predict_with_engine(Engine.MAGEMIN, observation)
    assert prediction.execution.state is ExecutionState.PRODUCED
    assert prediction.value == Decimal("10")


def test_copper_button_ppm_prose_stays_quantity_not_predicted() -> None:
    identity = _phase_identity(
        "Si",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.METAL,
        subtype="Si concentration in copper button; wt ppm",
    )
    observation = F.observation(
        "cu-button-si",
        "sample-1",
        identity,
        Decimal("77"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    prediction = predict_with_engine(Engine.MAGEMIN, observation)
    assert prediction.refusal_reason is RefusalReason.UNSUPPORTED
    assert prediction.refusal_detail == {
        "reason": "quantity_not_predicted",
        "quantity": "equilibrium_phase_composition",
    }


def test_cheng_style_mole_percent_refuses_when_formula_disagrees_with_the_basis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hook(*args, **kwargs):
        raise AssertionError("phase assemblage must not be called")

    monkeypatch.setattr("simulator.battery.score._equilibrate_phase_assemblage", hook)
    identity = _phase_identity(
        "Fe3O4",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        subtype="CaO mol pct in the phase, Table 5",
    )
    observation = F.observation(
        "cheng-cao",
        "sample-1",
        identity,
        Decimal("66.8"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    prediction = predict_with_engine(Engine.MAGEMIN, observation)
    assert prediction.value is None
    assert prediction.refusal_reason is RefusalReason.COEFFICIENT_BASIS_MISMATCH
    assert prediction.refusal_detail["reason"] == "phase_species_disagrees_with_basis_component"


def test_oxide_ppm_mass_reaches_the_assemblage_on_the_wt_percent_scale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        "simulator.battery.score._equilibrate_phase_assemblage",
        _assemblage_hook(calls),
    )
    identity = _phase_identity(
        "SiO2",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.MELT,
        subtype="ppm_mass",
    )
    observation = F.observation(
        "sio2-ppm",
        "sample-1",
        identity,
        Decimal("2500"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    prediction = predict_with_engine(Engine.MAGEMIN, observation)
    assert prediction.execution.state is ExecutionState.PRODUCED
    assert prediction.value == Decimal("10")
    assert calls
    work = F.work()
    experiment = F.tabulation_experiment(work_id=work.work_id)
    reference = F.observation(
        "sio2-ppm-residual",
        experiment.experiment_id,
        identity,
        Decimal("2500"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="ppm-oxide-source",
    )
    context = ScoreContext(
        works={work.work_id: work},
        experiments={experiment.experiment_id: experiment},
        observations={reference.observation_id: reference},
        extract_review={reference.source_id: "reviewed"},
        hostname="test",
    )
    residual, _ = compile_residual(
        reference,
        Engine.MAGEMIN,
        context=context,
        prediction=prediction,
        comparison_ids={reference.observation_id},
    )
    assert residual.numeric is not None
    assert residual.numeric.value == compute_metric(
        MetricOperation.DEX, Decimal("10"), Decimal("0.25")
    )


def test_sum_near_one_mass_percent_bulk_stays_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Taniguchi metal Fe 0.974 is a mislabelled fraction, not a wt% map."""

    def hook(*args, **kwargs):
        raise AssertionError("phase assemblage must not be called")

    monkeypatch.setattr("simulator.battery.score._equilibrate_phase_assemblage", hook)
    identity = _phase_identity(
        "Fe",
        Quantity.EQUILIBRIUM_PHASE_COMPOSITION,
        role=PhaseRole.METAL,
        subtype="wt_percent",
    )
    mass_percent_identity = replace(
        identity,
        composition=State.of(
            Composition(
                basis="printed_phase_composition",
                components=(("Fe", Decimal("0.974")),),
                amount_basis=AmountBasis.MASS_PERCENT,
            )
        ),
    )
    observation = F.observation(
        "taniguchi-fe",
        "sample-1",
        mass_percent_identity,
        Decimal("0.974"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    prediction = predict_with_engine(Engine.MAGEMIN, observation)
    assert prediction.value is None
    assert prediction.refusal_reason is RefusalReason.COEFFICIENT_BASIS_MISMATCH
    assert prediction.refusal_detail["identity_amount_basis"] == "mass_percent"
    assert prediction.refusal_detail["detail"] == (
        "printed mass-percent phase identity cannot be read as moles"
    )


def _valence_identity(formula: str, basis: ValenceBasis) -> Identity:
    return Identity(
        quantity=Quantity.VALENCE_RATIO,
        species=Species(formula, Phase.L),
        temperature_K=State.of(celsius_to_kelvin(T_C)),
        valence_basis=State.of(basis),
        composition=State.of(_bulk()),
        fO2_Pa=State.of(Decimal(str(P_O2_PA))),
        total_pressure_Pa=State.of(Decimal("100000")),
    )


def _fe_ratio_basis() -> ValenceBasis:
    return ValenceBasis(
        numerator_oxidation_states=(3,),
        denominator_kind=ValenceDenominatorKind.OXIDATION_STATE,
        denominator_oxidation_state=2,
        value_form=ValenceValueForm.RATIO,
    )


def _fe_fraction_basis() -> ValenceBasis:
    return ValenceBasis(
        numerator_oxidation_states=(3,),
        denominator_kind=ValenceDenominatorKind.TOTAL_ELEMENT,
        denominator_oxidation_state=None,
        value_form=ValenceValueForm.FRACTION,
    )


def test_non_fe_valence_stays_refused_and_does_not_call_fe_redox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hook(*args, **kwargs):
        raise AssertionError("_predict_redox must not be called")

    monkeypatch.setattr("simulator.battery.score._predict_redox", hook)
    identity = _valence_identity("Cr", _fe_fraction_basis())
    observation = F.observation(
        "cr-valence",
        "sample-1",
        identity,
        Decimal("0.476"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fixture-phase-source",
    )
    prediction = predict_with_engine(Engine.MAGEMIN, observation)
    assert prediction.value is None
    assert prediction.refusal_reason is RefusalReason.UNSUPPORTED
    assert prediction.refusal_detail["reason"] == "non_fe_valence_not_fe3_fe2"
    assert prediction.refusal_detail["species"] == "Cr"


def test_openimcc_reports_missing_non_fe_redox_couples() -> None:
    missing_bases = (
        (
            "Cr",
            ValenceBasis(
                numerator_oxidation_states=(6,),
                denominator_kind=ValenceDenominatorKind.TOTAL_ELEMENT,
                denominator_oxidation_state=None,
                value_form=ValenceValueForm.FRACTION,
            ),
            "6+/total Cr",
        ),
        (
            "V",
            ValenceBasis(
                numerator_oxidation_states=(4,),
                denominator_kind=ValenceDenominatorKind.OXIDATION_STATE,
                denominator_oxidation_state=5,
                value_form=ValenceValueForm.RATIO,
            ),
            "4+/5+",
        ),
        (
            "V",
            ValenceBasis(
                numerator_oxidation_states=(),
                denominator_kind=ValenceDenominatorKind.TOTAL_ELEMENT,
                denominator_oxidation_state=None,
                value_form=ValenceValueForm.AVERAGE_OXIDATION_STATE,
            ),
            "average oxidation state",
        ),
        (
            "Eu",
            ValenceBasis(
                numerator_oxidation_states=(2,),
                denominator_kind=ValenceDenominatorKind.TOTAL_ELEMENT,
                denominator_oxidation_state=None,
                value_form=ValenceValueForm.FRACTION,
            ),
            "2+/total Eu",
        ),
        (
            "Ce",
            ValenceBasis(
                numerator_oxidation_states=(4,),
                denominator_kind=ValenceDenominatorKind.OXIDATION_STATE,
                denominator_oxidation_state=3,
                value_form=ValenceValueForm.LOG10_RATIO,
            ),
            "4+/3+",
        ),
        (
            "Mn",
            ValenceBasis(
                numerator_oxidation_states=(3,),
                denominator_kind=ValenceDenominatorKind.TOTAL_ELEMENT,
                denominator_oxidation_state=None,
                value_form=ValenceValueForm.FRACTION,
            ),
            "3+/total Mn",
        ),
    )
    for index, (formula, basis, expected_couple) in enumerate(missing_bases):
        observation = F.observation(
            f"missing-openimcc-couple-{index}",
            "sample-1",
            _valence_identity(formula, basis),
            Decimal("0.5"),
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="fixture-phase-source",
        )

        prediction = predict_with_engine(Engine.OPENIMCC, observation)

        assert prediction.value is None
        assert prediction.refusal_reason is RefusalReason.UNSUPPORTED
        assert prediction.refusal_detail["reason"] == (
            "openimcc_redox_couple_not_in_pinned_pack"
        )
        assert expected_couple in prediction.refusal_detail["detail"]


def test_other_fe_valence_forms_stay_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hook(*args, **kwargs):
        raise AssertionError("_predict_redox must not be called")

    monkeypatch.setattr("simulator.battery.score._predict_redox", hook)
    average = ValenceBasis(
        numerator_oxidation_states=(),
        denominator_kind=ValenceDenominatorKind.TOTAL_ELEMENT,
        denominator_oxidation_state=None,
        value_form=ValenceValueForm.AVERAGE_OXIDATION_STATE,
    )
    ferrous = ValenceBasis(
        numerator_oxidation_states=(2,),
        denominator_kind=ValenceDenominatorKind.TOTAL_ELEMENT,
        denominator_oxidation_state=None,
        value_form=ValenceValueForm.FRACTION,
    )
    for basis, point in ((average, Decimal("2.4")), (ferrous, Decimal("0.2"))):
        observation = F.observation(
            "fe-other",
            "sample-1",
            _valence_identity("Fe", basis),
            point,
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="fixture-phase-source",
        )
        prediction = predict_with_engine(Engine.MAGEMIN, observation)
        assert prediction.value is None
        assert prediction.refusal_detail["reason"] == "fe_valence_form_not_fe3_fe2"


def test_fe3_sumfe_outside_unit_interval_does_not_call_the_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hook(*args, **kwargs):
        raise AssertionError("_predict_redox must not be called")

    monkeypatch.setattr("simulator.battery.score._predict_redox", hook)
    for point in (Decimal(0), Decimal(1), Decimal("-0.1")):
        observation = F.observation(
            "fe-fraction-undefined",
            "sample-1",
            _valence_identity("Fe", _fe_fraction_basis()),
            point,
            evidence=EvidenceClass.MEASURED_DIRECT,
            source_id="fixture-phase-source",
        )
        prediction = predict_with_engine(Engine.INTERNAL_ANALYTICAL, observation)
        assert prediction.value is None
        assert prediction.refusal_detail["reason"] == "fe3_sumfe_ratio_undefined"


def test_fe3_sumfe_fraction_reference_becomes_one_third(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """r = 0.25 → R = 1/3. The expected ratio is that quotient, not the helper."""

    def hook(engine, observation, identity, channel, *, handles=None, isolated=None, experiment=None):
        return EnginePrediction(
            engine=engine,
            channel=channel,
            execution=Execution(state=ExecutionState.PRODUCED, call_evidence="fe-redox-test"),
            value=Decimal("2"),
            unit="dimensionless",
            authority=Authority.CERTIFIED,
            coefficient_sources=(),
            lineage_complete=False,
            identity=identity,
        )

    monkeypatch.setattr("simulator.battery.score._predict_redox", hook)
    work = F.work()
    experiment = F.tabulation_experiment(work_id=work.work_id)
    identity = _valence_identity("Fe", _fe_fraction_basis())
    reference = F.observation(
        "fe-fraction",
        experiment.experiment_id,
        identity,
        Decimal("0.25"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fe-valence-source",
    )
    context = ScoreContext(
        works={work.work_id: work},
        experiments={experiment.experiment_id: experiment},
        observations={reference.observation_id: reference},
        extract_review={reference.source_id: "reviewed"},
        hostname="test",
    )
    residual, _ = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        comparison_ids={reference.observation_id},
    )
    assert residual.numeric is not None, residual.refusal
    expected = compute_metric(
        MetricOperation.DEX, Decimal("2"), Decimal(1) / Decimal(3)
    )
    assert expected is not None
    assert residual.numeric.value == expected


def test_fe3_fe2_ratio_form_keeps_the_printed_ratio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hook(engine, observation, identity, channel, *, handles=None, isolated=None, experiment=None):
        return EnginePrediction(
            engine=engine,
            channel=channel,
            execution=Execution(state=ExecutionState.PRODUCED, call_evidence="fe-redox-test"),
            value=Decimal("0.2"),
            unit="dimensionless",
            authority=Authority.CERTIFIED,
            coefficient_sources=(),
            lineage_complete=False,
            identity=identity,
        )

    monkeypatch.setattr("simulator.battery.score._predict_redox", hook)
    work = F.work()
    experiment = F.tabulation_experiment(work_id=work.work_id)
    identity = _valence_identity("Fe", _fe_ratio_basis())
    reference = F.observation(
        "fe-ratio",
        experiment.experiment_id,
        identity,
        Decimal("0.179"),
        evidence=EvidenceClass.MEASURED_DIRECT,
        source_id="fe-valence-source",
    )
    context = ScoreContext(
        works={work.work_id: work},
        experiments={experiment.experiment_id: experiment},
        observations={reference.observation_id: reference},
        extract_review={reference.source_id: "reviewed"},
        hostname="test",
    )
    residual, _ = compile_residual(
        reference,
        Engine.INTERNAL_ANALYTICAL,
        context=context,
        comparison_ids={reference.observation_id},
    )
    assert residual.numeric is not None, residual.refusal
    assert residual.numeric.value == compute_metric(
        MetricOperation.DEX, Decimal("0.2"), Decimal("0.179")
    )
