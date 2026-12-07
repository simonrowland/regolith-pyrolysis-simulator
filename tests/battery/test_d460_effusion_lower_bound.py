from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

from simulator.battery.enums import (
    EvidenceClass,
    NoticeKind,
    RefusalReason,
    ResidualStatus,
    UncertaintyKind,
)
from simulator.battery.records import Uncertainty
from tests.battery import factories as F
from tests.battery.test_score import _compile, _partial_identity, _predict


def test_unverified_knudsen_pressure_is_scored_as_a_flagged_lower_bound() -> None:
    experiment = F.kems_experiment("unverified-regime-lower-bound", kn=None)
    identity = _partial_identity()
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

    above = compile_at(Decimal("10"))
    below = compile_at(Decimal("0.1"))
    within_uncertainty = compile_at(Decimal("0.8"))

    assert above.numeric is not None
    assert above.numeric.value == Decimal("0")
    assert above.status is not ResidualStatus.MISMATCH
    assert any(
        notice.kind is NoticeKind.UNVERIFIED_APPARATUS
        and "regime_unverified:" in notice.reason
        and "default=authors' molecular-flow Knudsen claim" in notice.reason
        for notice in above.notices
    )
    assert below.numeric is not None
    assert below.numeric.value == Decimal("-1.0")
    assert below.status is ResidualStatus.MISMATCH
    assert within_uncertainty.numeric is not None
    assert abs(within_uncertainty.numeric.value) < Decimal("0.10")
    assert within_uncertainty.status is ResidualStatus.MATCH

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
    assert explicit_failure.numeric is None
    assert explicit_failure.refusal is not None
    assert explicit_failure.refusal.reason is RefusalReason.EFFUSION_REGIME_UNVERIFIED
