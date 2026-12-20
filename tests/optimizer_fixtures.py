from __future__ import annotations

from typing import Any

from simulator.optimize.physics import (
    FeasibilityResult,
    GateMargin,
    ThresholdSpec,
    _coating_authority_flags,
)


class StubSmokeConstraintSet:
    """Legacy smoke gate retained only for tests that inject constraints directly."""

    def evaluate(self, trace: Any) -> FeasibilityResult:
        threshold = ThresholdSpec(
            id="stub_smoke_feasible",
            value=1.0,
            units="boolean",
            source="engineering_envelope",
            source_ref="test-only legacy smoke constraint",
        )
        return FeasibilityResult(
            feasible=True,
            margins={
                "stub_smoke": GateMargin(
                    gate="stub_smoke",
                    feasible=True,
                    margin=1.0,
                    threshold=threshold,
                    observed=1.0,
                    detail="test-only legacy smoke gate",
                )
            },
        )


def large_coating_authority(key_count: int = 10_000) -> dict[str, Any]:
    """Build a large run-level authority map for serializer regression tests."""

    return {
        "code": "synthetic_status_bearing_authority",
        "authoritative_for_coating": False,
        "authoritative_for_deposit_mass": False,
        "authoritative_for_resinter": False,
        "output_status": "status_bearing",
        **{
            f"synthetic_species_{index:05d}": {
                "authority": "sourced",
                "source_ref": f"synthetic reference {index:05d}",
                "value": f"provenance payload {index:05d}",
            }
            for index in range(key_count)
        },
        "wall_saturation_pressure_extrapolations_by_species": {
            f"synthetic_species_{index:04d}": {
                "reason": "outside certified range",
                "source_band": "synthetic source band",
            }
            for index in range(300)
        },
    }


def large_coating_margin(
    record_count: int = 200,
    *,
    authority: dict[str, Any] | None = None,
) -> GateMargin:
    """Build repeated coating records that share one large authority object."""

    shared_authority = authority or large_coating_authority()
    shared_flags = _coating_authority_flags(shared_authority)
    warning_records = [
        {
            "reason": "upstream_hot_wall_refused",
            "species": f"synthetic_species_{hour:05d}",
            "segment": "stage_0_to_stage_1",
            "hour": hour,
            "finding": {"hour": hour, "status": "refused"},
            "authority": shared_authority,
            "flags": shared_flags,
        }
        for hour in range(record_count)
    ]
    violation_records = [
        {
            "reason": "positive_upstream_wall_deposit",
            "species": f"synthetic_species_{hour:05d}",
            "hour": hour,
            "deposit_kg_per_campaign": float(hour + 1),
            "authority": shared_authority,
            "flags": shared_flags,
        }
        for hour in range(record_count)
    ]
    return GateMargin(
        gate="coating",
        feasible=False,
        margin=-0.25,
        threshold=ThresholdSpec(
            id="coating-serialization-test",
            value=0.05,
            units="fraction",
            source="engineering_envelope",
            source_ref="synthetic shared authority payload",
        ),
        observed=0.30,
        detail="synthetic coating violation",
        status="warning",
        authoritative=False,
        output_status="status_bearing",
        status_reason="synthetic authority is status-bearing",
        status_payload={
            "sticking_alpha_authority": shared_authority,
            "coating_verdict": "violated",
            "coating_warning_flags": warning_records,
            "coating_violation_reasons": violation_records,
        },
    )
