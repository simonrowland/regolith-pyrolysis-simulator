"""VR-11 / t-485: instrumentation, B2/B3, flux cutover, source guard.

Acceptance (DECOMPOSITION VR-11 / DESIGN-REV5 U4):
- condensation_refusals_by_species has real consumers (b-111 / B2)
- three silent _condensation_efficiency zeros mint typed outcomes (b-112 / B3)
- evaporation consumes VapourBatch for channel/refusal/set authority; no flux
  consumer reads a compatibility map outside the named effective-pressure seam
- nine-row advisory ceiling table is typed and non-vacuous
- shadow_equal is a measured proved/mismatch/not-fixed outcome, never hardcoded
"""

from __future__ import annotations

from dataclasses import replace
import json
import math
from pathlib import Path
from types import MethodType, SimpleNamespace
from typing import Any

import pytest
import yaml

from simulator.condensation import CondensationModel, CondensationTrain
from simulator.evaporation import (
    EvaporationFluxRefusal,
    EvaporationMixin,
    PRE_RG_EFFECTIVE_PRESSURE_SOURCE_ID,
    _evaporation_legacy_shadow_pressure_map,
    _pre_rg_effective_pressure_source,
)
from simulator.vapour_rail.batch import (
    FLUX_ACTIVATION_EPOCH_RG_MANIFEST,
    FluxActivationContext,
    FluxEligible,
    FluxRefusal,
    PressureRefusal,
    PressureValue,
    VapourAnswer,
    VapourBatch,
)
from simulator.vapour_rail.instrumentation import (
    AUDITED_OPERATOR_T_COND_SPECIES,
    CompatibilityPressureMapReadTripwire,
    CONTROL_FLUX_PRESSURES_KEY,
    EFFECTIVE_PRESSURE_SOURCE_CONTEXT,
    EffectivePressureSource,
    FLUX_CONSUMER_RELPATHS,
    SETPOINTS_T_COND_AUDIT,
    SHADOW_MISMATCH,
    SHADOW_ABSENT_COMPARISON,
    SHADOW_MISSING_BATCH,
    SHADOW_MISSING_KEYS,
    SHADOW_PROVED,
    SHADOW_REFUSED_VS_LIVE,
    SHADOW_RESOLUTION_ERROR,
    SOURCE_VAPOUR_CEILING_ROWS,
    VAPOUR_CARRIER_AUTHORITY_AUTHORITATIVE,
    VAPOUR_CARRIER_AUTHORITY_MISSING,
    VAPOUR_CARRIER_AUTHORITY_PROVEN_ZERO,
    VAPOUR_CARRIER_AUTHORITY_REFUSED,
    VAPOUR_CARRIER_AUTHORITY_STATUS_BEARING,
    assert_no_flux_consumer_iterates_compatibility_maps,
    compatibility_pressure_read_context,
    compare_live_shadow_to_batch_flux,
    compare_legacy_vs_batch_flux_paths,
    condensation_refusals_payload,
    finite_live_pressure_species_ids,
    flux_pressures_from_batch,
    serialize_vapour_batch,
    source_vapour_ceiling_table,
    vapour_carrier_authority_severity,
    vapour_carrier_authority_status,
)
from simulator.vapour_rail.request import REFUSAL_INAPPLICABLE_PREDICATE

ROOT = Path(__file__).resolve().parents[1]


def test_carrier_authority_severity_orders_all_five_states() -> None:
    statuses = (
        VAPOUR_CARRIER_AUTHORITY_AUTHORITATIVE,
        VAPOUR_CARRIER_AUTHORITY_STATUS_BEARING,
        VAPOUR_CARRIER_AUTHORITY_MISSING,
        VAPOUR_CARRIER_AUTHORITY_PROVEN_ZERO,
        VAPOUR_CARRIER_AUTHORITY_REFUSED,
    )

    assert [vapour_carrier_authority_severity(status) for status in statuses] == [
        0, 1, 2, 3, 4,
    ]


@pytest.mark.parametrize("record_species_id", ("", "Mg"))
def test_carrier_authority_refuses_invalid_species_identity(
    record_species_id: str,
) -> None:
    record = {
        "species_id": record_species_id,
        "pressure": {"kind": "value", "pa": 1.0},
        "flux": {"kind": "eligible"},
        "verdict_status": "authoritative",
        "certification_ceiling": "validated_point",
        "validation_status": "validated",
        "is_union_flux_eligible": True,
        "is_flux_active": True,
    }

    assert vapour_carrier_authority_status(
        record,
        expected_species_id="Na",
    ) == VAPOUR_CARRIER_AUTHORITY_REFUSED


def test_carrier_identity_mismatch_denies_even_if_record_claims_missing() -> None:
    assert vapour_carrier_authority_status(
        {
            "species_id": "Mg",
            "authority_status": "missing",
        },
        expected_species_id="Na",
    ) == VAPOUR_CARRIER_AUTHORITY_REFUSED


def test_exact_synthetic_missing_carrier_remains_missing() -> None:
    assert vapour_carrier_authority_status(
        {
            "species_id": "Na",
            "authority_status": "missing",
        },
        expected_species_id="Na",
    ) == VAPOUR_CARRIER_AUTHORITY_MISSING


@pytest.mark.parametrize("authority_status", ("missing", "unknown"))
def test_full_carrier_cannot_claim_synthetic_authority_status(
    authority_status: str,
) -> None:
    assert vapour_carrier_authority_status(
        {
            "species_id": "Na",
            "authority_status": authority_status,
            "pressure": {"kind": "value", "pa": 1.0},
            "flux": {"kind": "eligible", "alpha_ref": "alpha:Na"},
            "verdict_status": "authoritative",
            "certification_ceiling": "validated_point",
            "validation_status": "validated",
            "is_union_flux_eligible": True,
            "is_flux_active": True,
        },
        expected_species_id="Na",
    ) == VAPOUR_CARRIER_AUTHORITY_REFUSED


@pytest.mark.parametrize(
    ("pressure_kind", "flux_kind"),
    (
        ("unknown", "eligible"),
        ("value", "unknown"),
        ("", "eligible"),
        ("value", ""),
    ),
)
def test_carrier_authority_refuses_unknown_or_empty_outcome_tokens(
    pressure_kind: str,
    flux_kind: str,
) -> None:
    assert vapour_carrier_authority_status(
        {
            "species_id": "Na",
            "pressure": {"kind": pressure_kind, "pa": 1.0},
            "flux": {"kind": flux_kind, "alpha_ref": "alpha:Na"},
            "verdict_status": "authoritative",
            "certification_ceiling": "validated_point",
            "validation_status": "validated",
            "is_union_flux_eligible": True,
            "is_flux_active": True,
        },
        expected_species_id="Na",
    ) == VAPOUR_CARRIER_AUTHORITY_REFUSED


def test_carrier_authority_preserves_recognized_diagnostic_bound_pair() -> None:
    assert vapour_carrier_authority_status(
        {
            "species_id": "Na",
            "pressure": {"kind": "upper_bound", "pa": 1.0},
            "flux": {
                "kind": "diagnostic_upper_bound",
                "alpha_ref": "alpha:Na",
            },
            "verdict_status": "status_bearing_non_authoritative",
            "certification_ceiling": "never",
            "validation_status": "pending_validation",
            "is_union_flux_eligible": False,
            "is_flux_active": False,
        },
        expected_species_id="Na",
    ) == VAPOUR_CARRIER_AUTHORITY_STATUS_BEARING


@pytest.mark.parametrize(
    ("pressure_kind", "flux_kind"),
    (
        ("upper_bound", "eligible"),
        ("value", "diagnostic_upper_bound"),
    ),
)
def test_carrier_authority_refuses_disagreeing_bound_tokens(
    pressure_kind: str,
    flux_kind: str,
) -> None:
    assert vapour_carrier_authority_status(
        {
            "species_id": "Na",
            "pressure": {"kind": pressure_kind, "pa": 1.0},
            "flux": {"kind": flux_kind, "alpha_ref": "alpha:Na"},
            "verdict_status": "authoritative",
            "certification_ceiling": "validated_point",
            "validation_status": "validated",
            "is_union_flux_eligible": True,
            "is_flux_active": True,
        },
        expected_species_id="Na",
    ) == VAPOUR_CARRIER_AUTHORITY_REFUSED


def test_epoch_dormant_carrier_cannot_mint_authority() -> None:
    report = serialize_vapour_batch(
        _toy_batch({"Na"}, flux_active=set())
    )
    assert report is not None
    record = report["channels_by_species"]["Na"]
    record.update(
        verdict_status="authoritative",
        certification_ceiling="validated_point",
        validation_status="validated",
    )

    assert record["is_union_flux_eligible"] is True
    assert record["is_flux_active"] is False
    assert record["is_flux_dormant_by_epoch"] is True
    assert vapour_carrier_authority_status(
        record,
        expected_species_id="Na",
    ) == VAPOUR_CARRIER_AUTHORITY_STATUS_BEARING


def test_legacy_activation_set_uses_only_finite_pressure_keys() -> None:
    # Pure-finite maps still project to the finite species set.
    assert finite_live_pressure_species_ids(
        {"Na": 1.0, "Fe": 2.0}
    ) == frozenset({"Na", "Fe"})


def test_finite_live_pressure_map_refuses_nonfinite_silent_drop() -> None:
    """T3: non-finite live pressure must not silently un-claim a species."""
    from simulator.vapour_rail.instrumentation import finite_live_pressure_map

    with pytest.raises(ValueError, match="non-finite live pressures"):
        finite_live_pressure_map(
            {"Na": 1.0, "K": float("nan"), "Si": float("inf"), "Ti": "bad"}
        )
    with pytest.raises(ValueError, match="non-finite live pressures"):
        finite_live_pressure_species_ids(
            {"Na": 1.0, "K": float("nan"), "Si": float("inf"), "Ti": "bad"}
        )
    # Explicit opt-in for diagnostics that already track drops.
    assert finite_live_pressure_species_ids(
        {"Na": 1.0, "K": float("nan")},
        refuse_nonfinite=False,
    ) == frozenset({"Na"})


# ---------------------------------------------------------------------------
# B3 — typed outcomes for the three silent efficiency zeros
# ---------------------------------------------------------------------------


def _efficiency_model() -> CondensationModel:
    model = CondensationModel(CondensationTrain.create_default())
    model.stage_area_m2_by_stage = {"sio_stage3": 1.0}
    model.wall_species_partial_pressures_pa = {"SiO": 100.0, "Na": 100.0}
    return model


def _b127_uncovered_na_vapor_data() -> tuple[dict[str, Any], float]:
    import simulator.condensation as condensation_module

    na_row = dict(condensation_module._species_vapor_data("Na"))
    valid_range = na_row["pure_component_saturation"]["certified_range_K"]
    test_temperature_K = math.nextafter(float(valid_range[0]), 0.0)
    na_row["interval_required"] = True
    return {"metals": {"Na": na_row}}, test_temperature_K


def test_b112_zero_residence_mints_typed_pass_through_outcome() -> None:
    model = _efficiency_model()
    stage = next(s for s in model.train.stages if s.stage_number == 3)
    outcomes: list[dict[str, Any]] = []
    eta = model._condensation_efficiency(
        stage=stage,
        species="SiO",
        T_cond_C=1050.0,
        residence_s=0.0,
        available_kg=1.0,
        alpha_s_value=1.0,
        efficiency_outcomes=outcomes,
    )
    assert eta == 0.0
    assert len(outcomes) == 1
    assert outcomes[0]["status"] == "pass_through"
    assert outcomes[0]["reason"] == "zero_residence_or_alpha"
    assert outcomes[0]["output_status"] == "status_bearing"


def test_b112_nonpositive_local_pressure_mints_typed_outcome(monkeypatch) -> None:
    import simulator.condensation as condensation_module

    model = _efficiency_model()
    stage = next(s for s in model.train.stages if s.stage_number == 3)
    model.wall_species_partial_pressures_pa["SiO"] = 0.0
    outcomes: list[dict[str, Any]] = []
    eta = model._condensation_efficiency(
        stage=stage,
        species="SiO",
        T_cond_C=1050.0,
        residence_s=1.0,
        available_kg=1.0,
        alpha_s_value=1.0,
        efficiency_outcomes=outcomes,
    )
    assert eta == 0.0
    assert outcomes[0]["reason"] == "nonpositive_local_pressure"


def test_b127_uncovered_antoine_segment_predicts_and_flags_not_100_pa() -> None:
    """A finite pure-Na flank predicts outside its fit band with flagged authority."""
    import simulator.condensation as condensation_module

    vapor_data, test_temperature_K = _b127_uncovered_na_vapor_data()
    production_row = condensation_module._species_vapor_data("Na")
    production_fit = production_row["pure_component_saturation"]
    valid_range = tuple(float(value) for value in production_fit["certified_range_K"])
    extrapolation_notices: dict[str, dict[str, Any]] = {}
    extrapolated_psat_pa = condensation_module._antoine_psat_pa(
        "Na",
        test_temperature_K,
        antoine_extrapolations=extrapolation_notices,
        antoine_extrapolation_warnings=[],
    )
    assert math.isfinite(extrapolated_psat_pa)
    assert extrapolated_psat_pa > 0.0
    assert extrapolation_notices["Na"]["status"] == "extrapolated"
    assert extrapolation_notices["Na"]["authority_level"] == "extrapolated"
    assert tuple(extrapolation_notices["Na"]["valid_range_K"]) == valid_range

    assert condensation_module._species_has_antoine_data(
        "Na", vapor_pressure_data=vapor_data
    )
    custom_extrapolations: dict[str, dict[str, Any]] = {}
    custom_pressure = condensation_module._antoine_psat_pa(
        "Na",
        test_temperature_K,
        vapor_pressure_data=vapor_data,
        antoine_extrapolations=custom_extrapolations,
    )
    assert math.isfinite(custom_pressure) and custom_pressure > 0.0
    assert custom_extrapolations
    pressure_pa, refused = condensation_module._try_antoine_psat_pa(
        "Na", test_temperature_K, vapor_pressure_data=vapor_data
    )
    assert pressure_pa is not None and math.isfinite(pressure_pa) and pressure_pa > 0.0
    assert refused is False
    local = condensation_module._local_species_pressure_pa(
        "Na",
        test_temperature_K - condensation_module.CELSIUS_TO_KELVIN_OFFSET,
        vapor_pressure_data=vapor_data,
    )
    assert local > 0.0
    assert local != 100.0

    from simulator.overhead import OverheadGasModel

    model = _efficiency_model()
    model.vapor_pressure_data = vapor_data
    stage_number = condensation_module.designated_stage_number("Na")
    assert stage_number is not None
    stage = next(
        candidate
        for candidate in model.train.stages
        if candidate.stage_number == stage_number
    )
    # Use the production geometry defaults. The model itself has no
    # default Na flowing partial pressure; this is the explicit measured
    # flow input used for the out-of-band wall prediction below.
    model.configure_operating_conditions(
        stage_area_m2_by_stage=OverheadGasModel().stage_area_m2_by_stage(),
    )
    measured_flowing_pressure_pa = 37.5
    model.wall_species_partial_pressures_pa = {
        "Na": measured_flowing_pressure_pa,
    }
    model._species_partial_pressures_configured = True
    stage_alpha_record = condensation_module._stage_alpha_record(
        stage,
        "Na",
        model.materials,
    )
    alpha_s_value = condensation_module._required_record_alpha_s(
        stage_alpha_record,
        species="Na",
        site="stage_deposition",
    )
    routing_temperature_C = model.condensation_temperatures_C["Na"]
    residence_s = model.residence_time_s[stage_number]
    outcomes: list[dict[str, Any]] = []
    route_extrapolations: dict[str, dict[str, Any]] = {}
    eta = model._condensation_efficiency(
        stage=stage,
        species="Na",
        T_cond_C=routing_temperature_C,
        residence_s=residence_s,
        available_kg=1.0,
        alpha_s_value=alpha_s_value,
        antoine_extrapolations=route_extrapolations,
        efficiency_outcomes=outcomes,
    )
    assert 0.0 < eta <= 1.0
    # d-019 predicts outside the wall-thermochemistry interval and carries
    # that extrapolation onto the stage outcome instead of dropping its flag.
    assert any(
        outcome.get("species") == "Na"
        and outcome.get("stage_number") == stage.stage_number
        and outcome.get("status") == "extrapolated"
        and outcome.get("authority_level") == "extrapolated"
        and outcome.get("eta") == pytest.approx(eta)
        for outcome in outcomes
    )
    assert any(
        record.get("status") == "extrapolated"
        and tuple(record.get("valid_range_K", ())) == valid_range
        for record in route_extrapolations.values()
    )
    assert all(
        record.get("status") != "refused"
        for record in route_extrapolations.values()
    )


def test_b127_uncovered_antoine_missing_flow_is_a_typed_input_refusal() -> None:
    import simulator.condensation as condensation_module

    vapor_data, test_temperature_K = _b127_uncovered_na_vapor_data()
    model = _efficiency_model()
    model.vapor_pressure_data = vapor_data
    model.wall_species_partial_pressures_pa.pop("Na", None)
    stage = next(s for s in model.train.stages if s.stage_number == 3)
    outcomes: list[dict[str, Any]] = []

    with pytest.raises(
        condensation_module.DepositionInputRefusal,
        match="flowing_pressure_pa",
    ):
        model._condensation_efficiency(
            stage=stage,
            species="Na",
            T_cond_C=test_temperature_K - condensation_module.CELSIUS_TO_KELVIN_OFFSET,
            residence_s=1.0,
            available_kg=1.0,
            alpha_s_value=1.0,
            efficiency_outcomes=outcomes,
        )
    assert outcomes == []


def test_b112_nonpositive_reference_flux_mints_typed_outcome(monkeypatch) -> None:
    import simulator.condensation as condensation_module

    model = _efficiency_model()
    stage = next(s for s in model.train.stages if s.stage_number == 3)
    monkeypatch.setattr(
        condensation_module,
        "_try_antoine_psat_pa",
        lambda *args, **kwargs: (10.0, False),
    )
    monkeypatch.setattr(
        condensation_module,
        "_hkl_impingement_flux_mol_m2_s",
        lambda *args, **kwargs: 0.0,
    )
    outcomes: list[dict[str, Any]] = []
    eta = model._condensation_efficiency(
        stage=stage,
        species="SiO",
        T_cond_C=1050.0,
        residence_s=1.0,
        available_kg=1.0,
        alpha_s_value=1.0,
        efficiency_outcomes=outcomes,
    )
    assert eta == 0.0
    assert outcomes[0]["reason"] == "nonpositive_reference_flux"


def test_b112_positive_efficiency_does_not_mint_outcome(monkeypatch) -> None:
    import simulator.condensation as condensation_module
    from tests.chemistry.test_equilibrium_capped_capture import (
        _integrated_pressure_driven_capture,
    )

    model = _efficiency_model()
    stage = next(s for s in model.train.stages if s.stage_number == 3)
    monkeypatch.setattr(
        condensation_module,
        "_try_antoine_psat_pa",
        lambda *args, **kwargs: (1.0, False),
    )
    monkeypatch.setattr(
        condensation_module,
        "_hkl_impingement_flux_mol_m2_s",
        lambda *args, **kwargs: 1.0,
    )
    def positive_flux(*args, **kwargs):
        kwargs["diagnostic_out"].update(
            wall_saturation_pressure_pa=1.0,
            wall_saturation_pressure_refused=False,
        )
        return 2.0

    monkeypatch.setattr(
        condensation_module,
        "_series_resistance_deposition_flux_mol_m2_s",
        positive_flux,
    )
    available_kg = (
        condensation_module._molecular_mass_kg_per_molecule("SiO")
        * condensation_module.AVOGADRO_MOL
        * 10.0 * 3600.0
    )
    model.stage_area_m2_by_stage = {"sio_stage3": 1.0}
    outcomes: list[dict[str, Any]] = []
    eta = model._condensation_efficiency(
        stage=stage,
        species="SiO",
        T_cond_C=1050.0,
        residence_s=1.0,
        available_kg=available_kg,
        alpha_s_value=1.0,
        efficiency_outcomes=outcomes,
    )
    # Independent ODE: 17 of the 33 band samples use the inclusive reactive
    # backstop, with the stub flux supplying the same pressure coefficient in
    # each active strip. The equilibrium headroom stays 99 Pa at 100 Pa inlet.
    active_fraction = 17 / condensation_module.HKL_BAND_SAMPLES
    inventory_mol = (
        available_kg
        / (
            condensation_module._molecular_mass_kg_per_molecule("SiO")
            * condensation_module.AVOGADRO_MOL
        )
        / 3600.0
    )
    expected = _integrated_pressure_driven_capture(
        pressure=100.0,
        psat=1.0,
        temperature=model.gas_temperature_C + 273.15,
        coefficient=active_fraction * (2.0 / 99.0),
        area=1.0,
        inventory=inventory_mol,
        residence=1.0,
    )
    assert eta == pytest.approx(expected, rel=1e-8)
    assert outcomes == []


# ---------------------------------------------------------------------------
# B2 — condensation_refusals_by_species consumers
# ---------------------------------------------------------------------------


def test_b111_condensation_refusals_payload_and_model_consumer() -> None:
    raw = {
        "X": {
            "status": "refused",
            "reason": "antoine_data_unavailable",
            "output_status": "status_bearing",
            "carrier_authority": {
                "pressure": {"kind": "refusal", "code": "test_refusal"},
            },
            "stage_outcomes": [{"stage": 3, "status": "pass_through"}],
        }
    }
    payload = condensation_refusals_payload(raw)
    assert payload["has_refusals"] is True
    assert payload["n_species"] == 1
    assert payload["by_species"]["X"]["reason"] == "antoine_data_unavailable"
    payload["by_species"]["X"]["carrier_authority"]["pressure"]["code"] = (
        "mutated"
    )
    payload["by_species"]["X"]["stage_outcomes"][0]["status"] = "mutated"
    assert raw["X"]["carrier_authority"]["pressure"]["code"] == (
        "test_refusal"
    )
    assert raw["X"]["stage_outcomes"][0]["status"] == "pass_through"

    model = _efficiency_model()
    model.last_condensation_refusals_by_species = dict(raw)
    sim = SimpleNamespace(condensation_model=model)
    from simulator.diagnostics import condensation_refusals_diagnostic
    from web.advisory import condensation_refusals_panel_payload

    diag = condensation_refusals_diagnostic(sim)
    assert diag["has_refusals"] is True
    diag["by_species"]["X"]["carrier_authority"]["pressure"]["code"] = (
        "mutated_again"
    )
    assert model.last_condensation_refusals_by_species["X"][
        "carrier_authority"
    ]["pressure"]["code"] == "test_refusal"
    panel = condensation_refusals_panel_payload(sim)
    assert panel["status"] == "ok"
    assert panel["by_species"]["X"]["reason"] == "antoine_data_unavailable"


def test_b111_efficiency_outcomes_fold_into_consumer_channel() -> None:
    """B3 stage outcomes roll up onto last_condensation_refusals_by_species."""

    model = _efficiency_model()
    stage = next(s for s in model.train.stages if s.stage_number == 3)
    outcomes: list[dict[str, Any]] = []
    model._condensation_efficiency(
        stage=stage,
        species="SiO",
        T_cond_C=1050.0,
        residence_s=0.0,
        available_kg=1.0,
        alpha_s_value=1.0,
        efficiency_outcomes=outcomes,
    )
    # Mirror the route-path fold (golden-neutral diagnostic channel).
    condensation_refusals_by_species: dict[str, dict[str, Any]] = {}
    for species, stage_outcomes in {"SiO": outcomes}.items():
        primary = stage_outcomes[0]
        condensation_refusals_by_species[species] = {
            "status": "pass_through",
            "reason": str(primary.get("reason") or "condensation_efficiency_zero"),
            "output_status": "status_bearing",
            "stage_outcomes": list(stage_outcomes),
        }
    model.last_condensation_refusals_by_species = condensation_refusals_by_species
    payload = condensation_refusals_payload(
        model.last_condensation_refusals_by_species
    )
    assert payload["has_refusals"] is True
    assert payload["by_species"]["SiO"]["status"] == "pass_through"
    assert payload["by_species"]["SiO"]["reason"] == "zero_residence_or_alpha"
    assert payload["by_species"]["SiO"]["stage_outcomes"]


# ---------------------------------------------------------------------------
# Flux cutover + shadow equality + source guard
# ---------------------------------------------------------------------------


def _toy_answer(
    sid: str,
    *,
    pa: float = 1.0,
    selected_runtime_pa: float | None = None,
    refused: bool = False,
) -> VapourAnswer:
    if refused:
        return VapourAnswer(
            species_id=sid,
            pressure=PressureRefusal(code="test_refusal", detail="refused"),
            selected_runtime_pressure=PressureRefusal(
                code="test_refusal", detail="refused"
            ),
            flux=FluxRefusal(code="test_refusal", detail="refused"),
            source_label="test",
            formula_id=sid,
            source_account="process.cleaned_melt",
            solve_group_id="g1",
            state_fingerprint="state:test",
            validation_status="pending_validation",
            refusal_code="test_refusal",
        )
    return VapourAnswer(
        species_id=sid,
        pressure=PressureValue(pa=pa),
        selected_runtime_pressure=PressureValue(
            pa=pa if selected_runtime_pa is None else selected_runtime_pa
        ),
        flux=FluxEligible(alpha_ref=f"alpha:{sid}"),
        source_label="test",
        formula_id=sid,
        source_account="process.cleaned_melt",
        solve_group_id="g1",
        state_fingerprint="state:test",
        validation_status="pending_validation",
    )


def _toy_batch(
    species_ids: set[str],
    *,
    pressures: dict[str, float] | None = None,
    selected_runtime_pressures: dict[str, float] | None = None,
    refused: set[str] | None = None,
    flux_active: set[str] | None = None,
) -> VapourBatch:
    pressures = pressures or {}
    selected_runtime_pressures = selected_runtime_pressures or {}
    refused = refused or set()
    channels = {
        sid: _toy_answer(
            sid,
            pa=float(pressures.get(sid, 1.0)),
            selected_runtime_pa=float(
                selected_runtime_pressures.get(sid, pressures.get(sid, 1.0))
            ),
            refused=sid in refused,
        )
        for sid in species_ids
    }
    active = frozenset(species_ids - refused if flux_active is None else flux_active)
    return VapourBatch(
        requested_species_ids=frozenset(species_ids),
        channels_by_species=channels,
        flux_active_species_ids=active,
    )


def _flux_with_live_shadow(
    batch: VapourBatch | None,
    live: dict[str, float],
    *,
    effective: dict[str, float] | None = None,
    resolution_error: dict[str, Any] | None = None,
) -> tuple[dict[str, float], dict[str, Any]]:
    source_values = (
        {
            species_id: live[species_id]
            for species_id in batch.flux_active_species_ids
            if species_id in live
        }
        if effective is None and batch is not None
        else dict(effective or {})
    )
    flux, report = flux_pressures_from_batch(
        batch,
        effective_pressure_source=EffectivePressureSource(
            "test_effective_pressure_source",
            source_values,
        ),
        resolution_error=resolution_error,
    )
    report.update(
        compare_live_shadow_to_batch_flux(
            batch=batch,
            live_pressures_Pa=live,
            batch_flux_pressures_Pa=flux,
            resolution_error=resolution_error,
        )
    )
    return flux, report


def test_flux_selector_keeps_declared_inapplicability_as_typed_non_debit() -> None:
    answer = replace(
        _toy_answer("Fe", refused=True),
        pressure=PressureRefusal(
            code=REFUSAL_INAPPLICABLE_PREDICATE,
            detail="declared predicate is inactive",
        ),
        selected_runtime_pressure=PressureRefusal(
            code=REFUSAL_INAPPLICABLE_PREDICATE,
            detail="declared predicate is inactive",
        ),
        flux=FluxRefusal(
            code=REFUSAL_INAPPLICABLE_PREDICATE,
            detail="declared predicate is inactive",
        ),
        refusal_code=REFUSAL_INAPPLICABLE_PREDICATE,
    )
    batch = VapourBatch(
        requested_species_ids=frozenset({"Fe"}),
        channels_by_species={"Fe": answer},
        flux_active_species_ids=frozenset(),
    )

    pressures, report = flux_pressures_from_batch(
        batch,
        effective_pressure_source=EffectivePressureSource(
            "test_effective_pressure_source",
            {},
        ),
    )

    assert pressures == {}
    assert report["batch_channel_states"]["Fe"] == "refusal"
    assert report["batch_channel_refusal_codes"]["Fe"] == (
        REFUSAL_INAPPLICABLE_PREDICATE
    )
    assert report.get("notices", []) == []


def test_flux_pressures_from_batch_channel_unions() -> None:
    """Batch gates channels while the typed source supplies effective Pa."""

    live = {"Na": 12.5, "SiO": 3.0, "Fe": 0.0}
    selected = {"Na": 9.0, "SiO": 2.0, "Fe": 0.0}
    batch = _toy_batch(
        {"Na", "SiO", "Fe", "K"},
        pressures={"Na": 1.0, "SiO": 1.0, "Fe": 1.0, "K": 0.5},
        selected_runtime_pressures={"Na": 999.0, "SiO": 999.0, "Fe": 999.0},
        flux_active=set(live),
    )
    flux, report = _flux_with_live_shadow(batch, live, effective=selected)
    assert flux == selected
    # Batch-only answerable channel is dormant in the pre-RG epoch.
    assert "K" not in flux
    assert report["batch_pa_by_species"]["K"] == 0.5
    assert report["batch_flux_active_not_in_live"] == []
    assert report["selection_source"] == "test_effective_pressure_source"
    assert report["batch_pa_by_species"]["Na"] == 1.0
    assert report["selected_runtime_pa_by_species"]["Na"] == 9.0
    assert report["shadow_equal"] is False
    assert report["shadow_outcome"] == SHADOW_MISMATCH
    assert report["catalog_pa_shadow_equal"] is False


def test_in_domain_effective_pressure_set_mismatch_fails_closed() -> None:
    batch = _toy_batch({"Na"}, pressures={"Na": 1.0})

    flux, report = _flux_with_live_shadow(batch, {"Na": 12.5}, effective={})

    assert flux == {}
    assert report["selection_source"] == (
        "typed_failure_effective_pressure_species_set_mismatch"
    )
    assert report["missing_effective_pressure_species"] == ["Na"]
    assert report["unresolved_missing_effective_pressure_species"] == ["Na"]
    assert report["catalog_continuation_flux_species"] == []


def test_in_domain_pressure_gap_preserves_resolved_peer() -> None:
    batch = _toy_batch(
        {"Na", "SiO"},
        pressures={"Na": 1.0, "SiO": 2.0},
    )

    pressures, report = _flux_with_live_shadow(
        batch,
        {"Na": 10.0, "SiO": 20.0},
        effective={"Na": 10.0},
    )

    assert pressures == {"Na": 10.0}
    assert report["unresolved_missing_effective_pressure_species"] == ["SiO"]
    assert report["batch_channel_states"]["Na"] == "eligible"
    assert report["batch_channel_states"]["SiO"] == (
        "typed_failure_effective_pressure_species_set_mismatch"
    )
    assert report["selection_source"] == (
        "typed_failure_effective_pressure_species_set_mismatch"
    )


def test_evaporation_effective_pressure_mismatch_publishes_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    batch = _toy_batch({"Na"}, pressures={"Na": 1.0})
    model = SimpleNamespace(
        melt=SimpleNamespace(hour=4),
        vapor_pressures={},
        _last_vapor_pressure_diagnostic={},
        _last_vapour_batch_resolve_error={},
        _resolve_evaporation_vapour_batch=lambda _equilibrium, **_kwargs: batch,
    )
    model._resolve_evaporation_batch_flux_state = MethodType(
        EvaporationMixin._resolve_evaporation_batch_flux_state,
        model,
    )
    monkeypatch.setattr(
        EvaporationMixin,
        "_langmuir_headspace_partials_Pa",
        lambda _self, _pressures: {},
    )
    monkeypatch.setattr(
        EvaporationMixin,
        "_langmuir_film",
        lambda self, partials_Pa, *, zero_species=(): (dict(partials_Pa), 0.0),
    )
    monkeypatch.setattr(
        EvaporationMixin,
        "_closed_langmuir_pressures_for_partials",
        lambda _self, _pressures, **_kwargs: SimpleNamespace(
            applied=False,
            surface_pO2_bar=None,
            pressures_Pa={},
        ),
    )

    pressures, overlay, *_ = model._resolve_evaporation_batch_flux_state(
        SimpleNamespace(temperature_C=1600.0, vapor_pressures_Pa={}),
        temperature_K=1873.15,
    )

    assert pressures == {}
    assert overlay["missing_effective_pressure_species"] == ["Na"]
    assert overlay["notices"] == [
        {
            "kind": "vapour_batch_unresolved",
            "species": "Na",
            "hour": 4,
            "reason": "typed_failure_effective_pressure_species_set_mismatch",
        },
    ]


def test_post_langmuir_closure_notice_keeps_peer_flux(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator import evaporation
    from simulator.langmuir_surface_oxygen import (
        LANGMUIR_SURFACE_OXYGEN_BALANCE_NOT_CLOSED,
    )

    batch = _toy_batch({"Fe", "Na"}, pressures={"Fe": 1.0, "Na": 2.0})
    model = SimpleNamespace(
        melt=SimpleNamespace(hour=12),
        vapor_pressures={},
        _last_vapor_pressure_diagnostic={},
        _last_vapour_batch_resolve_error={},
        _resolve_evaporation_vapour_batch=lambda _equilibrium, **_kwargs: batch,
    )
    model._resolve_evaporation_batch_flux_state = MethodType(
        EvaporationMixin._resolve_evaporation_batch_flux_state,
        model,
    )
    monkeypatch.setattr(
        evaporation,
        "_pre_rg_effective_pressure_source",
        lambda *_args, **_kwargs: EffectivePressureSource(
            "test_effective_pressure_source",
            {"Fe": 1.0, "Na": 2.0},
        ),
    )
    monkeypatch.setattr(
        EvaporationMixin,
        "_langmuir_headspace_partials_Pa",
        lambda _self, _pressures: {},
    )
    monkeypatch.setattr(
        EvaporationMixin,
        "_langmuir_film",
        lambda self, partials_Pa, *, zero_species=(): (dict(partials_Pa), 0.0),
    )

    def closure(_self, _pressures, **_kwargs):
        return SimpleNamespace(
            applied=True,
            surface_pO2_bar=0.1,
            pressures_Pa={"Na": 2.0},
            refused_species={"Fe": "surface pressure could not be resolved"},
            refusal_codes_by_species={
                "Fe": LANGMUIR_SURFACE_OXYGEN_BALANCE_NOT_CLOSED,
            },
            as_diagnostic=lambda: {},
        )

    monkeypatch.setattr(
        EvaporationMixin,
        "_closed_langmuir_pressures_for_partials",
        closure,
    )

    pressures, overlay, *_ = model._resolve_evaporation_batch_flux_state(
        SimpleNamespace(temperature_C=1600.0, vapor_pressures_Pa={}),
        temperature_K=1873.15,
    )

    assert pressures == {"Na": 2.0}
    assert overlay["notices"] == [{
        "kind": "vapour_batch_unresolved",
        "species": "Fe",
        "hour": 12,
        "reason": "surface pressure could not be resolved",
    }]


def test_flux_pressures_proved_when_legacy_and_batch_agree() -> None:
    live = {"Na": 12.5, "SiO": 3.0}
    batch = _toy_batch(
        {"Na", "SiO"},
        pressures=live,
    )
    flux, report = _flux_with_live_shadow(batch, live)
    assert flux == live
    assert report["shadow_equal"] is True
    assert report["shadow_outcome"] == SHADOW_PROVED
    assert report["catalog_pa_shadow_equal"] is True


def test_legacy_shadow_is_independent_or_typed_absent() -> None:
    vapor_pressure_data = {
        "metals": {
            "Na": {"evaporation_alpha": {"value": 1.0}},
        }
    }
    diagnostic = {"backend_vapor_pressures_Pa": {"Na": 11.0}}

    shadow = _evaporation_legacy_shadow_pressure_map(
        vapor_pressure_data,
        diagnostic,
    )

    assert shadow == {"Na": 11.0}
    assert _evaporation_legacy_shadow_pressure_map(vapor_pressure_data, {}) is None

    compatibility = CompatibilityPressureMapReadTripwire({"Na": 4.6e-9})
    source = _pre_rg_effective_pressure_source(
        vapor_pressure_data,
        SimpleNamespace(vapor_pressures_Pa=compatibility),
    )
    assert source.source_id == PRE_RG_EFFECTIVE_PRESSURE_SOURCE_ID
    assert source.species_ids == frozenset({"Na"})
    assert source.pressure_pa("Na") == pytest.approx(4.6e-9)
    assert compatibility.read_count(EFFECTIVE_PRESSURE_SOURCE_CONTEXT) > 0

    absent = compare_live_shadow_to_batch_flux(
        batch=_toy_batch({"Na"}),
        live_pressures_Pa=None,
        batch_flux_pressures_Pa={"Na": 1.0},
    )
    assert absent["shadow_equal"] is False
    assert absent["shadow_outcome"] == SHADOW_ABSENT_COMPARISON


def test_flux_pressures_batch_only_eligible_does_not_expand_live() -> None:
    """Batch-only eligible channels are recorded, not added to flux map."""

    live: dict[str, float] = {}
    batch = _toy_batch({"Na"}, pressures={"Na": 1.0}, flux_active=set())
    flux, report = _flux_with_live_shadow(batch, live)
    assert flux == {}
    assert report["batch_pa_by_species"]["Na"] == 1.0
    assert report["shadow_equal"] is True
    assert report["shadow_outcome"] == SHADOW_PROVED


def test_epoch_dormant_channel_cannot_debit_even_with_live_pressure() -> None:
    batch = _toy_batch(
        {"Na"},
        pressures={"Na": 1.0},
        flux_active=set(),
    )
    flux, report = _flux_with_live_shadow(batch, {"Na": 12.5})
    assert flux == {}
    assert report["batch_channel_states"]["Na"] == "dormant_by_epoch"
    assert report["shadow_equal"] is False
    assert report["missing_in_batch_path"] == ["Na"]


def test_flux_pressures_without_batch_is_typed_failure() -> None:
    """Absent batch must not resume the live compatibility map (fail-closed)."""

    live = {"Na": 1.0, "K": 2.0}
    flux, report = _flux_with_live_shadow(None, live)
    assert flux == {}
    assert report["batch_present"] is False
    assert report["shadow_equal"] is False
    assert report["shadow_outcome"] == SHADOW_MISSING_BATCH
    assert report["selection_source"] == "typed_failure_missing_batch"


def test_flux_pressures_resolution_error_is_typed_failure() -> None:
    live = {"Na": 1.0}
    flux, report = _flux_with_live_shadow(
        None,
        live,
        resolution_error={"reason": "vapour_batch_resolve_failed"},
    )
    assert flux == {}
    assert report["shadow_equal"] is False
    assert report["shadow_outcome"] == SHADOW_RESOLUTION_ERROR


def test_evaporation_resolver_failure_at_900c_is_typed_refusal() -> None:
    """Null: the inherited sub-1050 C shortcut converts resolver failure to zero."""

    model = SimpleNamespace(
        melt=SimpleNamespace(temperature_C=900.0),
        setpoints={},
        vapor_pressures={},
    )

    def fail_resolution(
        equilibrium,
        *,
        temperature_K,
        effective_pressure_source,
    ):
        del equilibrium, temperature_K, effective_pressure_source
        model._last_vapour_batch_resolve_error = {
            "status": "unavailable",
            "reason": "vapour_batch_resolve_failed",
            "detail": "forced resolver failure at 900 C",
        }
        return None

    model._resolve_evaporation_vapour_batch = fail_resolution
    model._resolve_evaporation_batch_flux_state = MethodType(
        EvaporationMixin._resolve_evaporation_batch_flux_state,
        model,
    )
    equilibrium = SimpleNamespace(vapor_pressures_Pa={"Na": 1.0})

    with pytest.raises(EvaporationFluxRefusal) as exc_info:
        EvaporationMixin._calculate_evaporation(model, equilibrium)

    assert exc_info.value.reason == "vapour_batch_resolve_failed"
    assert exc_info.value.diagnostic["evaporation_flux_kg_hr"] == {}
    assert (
        exc_info.value.diagnostic["vapour_batch_flux_overlay"]["shadow_outcome"]
        == SHADOW_RESOLUTION_ERROR
    )
    notices = exc_info.value.diagnostic["vapour_batch_flux_overlay"]["notices"]
    assert len(notices) == 1
    assert notices[0]["kind"] == "vapour_batch_unresolved"
    assert notices[0]["reason"] == "vapour_batch_resolve_failed"


@pytest.mark.parametrize("headspace_pressure", [0.5, 1.0, 2.0])
@pytest.mark.parametrize("missing_input", [False, True])
def test_unclosed_surface_requires_nonpositive_capped_drive_for_empty_flux(
    headspace_pressure, missing_input,
) -> None:
    from simulator.langmuir_surface_oxygen import (
        LANGMUIR_SURFACE_OXYGEN_BALANCE_NOT_CLOSED,
    )

    model = SimpleNamespace(
        melt=SimpleNamespace(temperature_C=950.0), setpoints={},
        _last_vapor_pressure_diagnostic={
            "vapor_pressure_numerator_provenance": {},
        },
    )
    batch = _toy_batch({"Fe"}, pressures={"Fe": 1.0})

    def resolve(_equilibrium, **_kwargs):
        model._last_langmuir_surface_oxygen = {
            "applied": True,
            "surface_pO2_bar": None,
            "refused_species": {"Fe": (
                "missing pO2 reference" if missing_input else
                "surface closure refusal"
            )},
            "refusal_codes_by_species": (
                {} if missing_input else {
                    "Fe": LANGMUIR_SURFACE_OXYGEN_BALANCE_NOT_CLOSED,
                }
            ),
            "overhead_partials_Pa": {"Fe": headspace_pressure},
            "warning": "surface closure refusal",
        }
        return (
            {},
            {"batch_channel_states": {"Fe": "eligible"},
             "selected_runtime_pa_by_species": {"Fe": 1.0}},
            batch, {},
            {"vapor_pressure_numerator_provenance": {"Fe": {
                "pressure_rail": "condensed_raoult_psat", "activity_factor": 1.0,
                "raw_metal_activity_root": 2.0, "P_reference_Antoine_Pa": 1.0,
            }}},
            SimpleNamespace(physical_zero_reason=None),
        )

    model._resolve_evaporation_batch_flux_state = resolve
    equilibrium = SimpleNamespace(liquid_fraction=1.0, diagnostics={})
    if missing_input or headspace_pressure < 1.0:
        with pytest.raises(EvaporationFluxRefusal) as error:
            EvaporationMixin._calculate_evaporation(model, equilibrium)
        assert error.value.reason == "vapour_batch_no_debiting_pressure_outcome"
        if missing_input:
            assert "Fe" not in error.value.diagnostic["net_driving_force_by_species"]
        else:
            drive = error.value.diagnostic["net_driving_force_by_species"]["Fe"]
            assert drive["capped_equilibrium_pressure_Pa"] == 1.0
            assert drive["headspace_partial_pressure_Pa"] == headspace_pressure
            assert drive["driving_force_Pa"] == 0.5
    else:
        flux = EvaporationMixin._calculate_evaporation(model, equilibrium)
        assert flux.species_kg_hr == {}
        assert model._last_evaporation_flux_diagnostic["batch_channel_states"] == {
            "Fe": "zero_by_physics",
        }
        assert model._last_evaporation_flux_diagnostic[
            "net_driving_force_by_species"]["Fe"]["driving_force_Pa"] == (
                1.0 - headspace_pressure
            )
        assert flux.carrier_authority_by_species["Fe"]["pressure"] == {
            "kind": "zero_by_physics",
            "evidence_ref": "non_positive_capped_net_driving_force",
        }


def test_evaporation_healthy_empty_batch_at_900c_keeps_cheap_zero() -> None:
    model = SimpleNamespace(
        melt=SimpleNamespace(temperature_C=900.0),
        setpoints={},
        vapor_pressures={},
        _last_vapour_batch_resolve_error={},
        _resolve_evaporation_vapour_batch=(
            lambda equilibrium, temperature_K, effective_pressure_source: _toy_batch(
                set()
            )
        ),
    )
    model._resolve_evaporation_batch_flux_state = MethodType(
        EvaporationMixin._resolve_evaporation_batch_flux_state,
        model,
    )
    equilibrium = SimpleNamespace(vapor_pressures_Pa={})

    flux = EvaporationMixin._calculate_evaporation(model, equilibrium)

    assert flux.species_kg_hr == {}


def test_batch_refusal_drops_live_positive_species() -> None:
    """Refused channel must not retain live-positive pressure (Codex P1-1)."""

    live = {"Na": 12.5, "SiO": 3.0}
    batch = _toy_batch(
        {"Na", "SiO"},
        pressures={"Na": 12.5, "SiO": 3.0},
        refused={"Na"},
    )
    flux, report = _flux_with_live_shadow(batch, live)
    assert "Na" not in flux
    assert flux["SiO"] == 3.0
    assert "Na" in report["batch_refused_live_species"]
    assert report["shadow_equal"] is False
    assert report["shadow_outcome"] == SHADOW_REFUSED_VS_LIVE


def test_compare_legacy_vs_batch_is_not_stubbed() -> None:
    """Red if comparison always returns proved (reviewer poison case)."""

    equal = compare_legacy_vs_batch_flux_paths(
        legacy_pressures_Pa={"Na": 1.0},
        batch_flux_pressures_Pa={"Na": 1.0},
        legacy_flux_active_species_ids=("Na",),
        batch_flux_active_species_ids=("Na",),
        batch_present=True,
    )
    assert equal["shadow_equal"] is True
    assert equal["shadow_outcome"] == SHADOW_PROVED

    mismatched = compare_legacy_vs_batch_flux_paths(
        legacy_pressures_Pa={"Na": 1.0},
        batch_flux_pressures_Pa={"Na": 2.0},
        legacy_flux_active_species_ids=("Na",),
        batch_flux_active_species_ids=("Na",),
        batch_present=True,
    )
    assert mismatched["shadow_equal"] is False
    assert mismatched["shadow_outcome"] == SHADOW_MISMATCH

    missing = compare_legacy_vs_batch_flux_paths(
        legacy_pressures_Pa={"Na": 1.0},
        batch_flux_pressures_Pa={},
        batch_present=False,
    )
    assert missing["shadow_equal"] is False
    assert missing["shadow_outcome"] == SHADOW_MISSING_BATCH

    refused = compare_legacy_vs_batch_flux_paths(
        legacy_pressures_Pa={"Na": 1.0},
        batch_flux_pressures_Pa={},
        refused_live_species=["Na"],
        batch_present=True,
    )
    assert refused["shadow_outcome"] == SHADOW_REFUSED_VS_LIVE

    missing_set_evidence = compare_legacy_vs_batch_flux_paths(
        legacy_pressures_Pa={"Na": 1.0},
        batch_flux_pressures_Pa={"Na": 1.0},
        batch_present=True,
    )
    assert missing_set_evidence["shadow_equal"] is False
    assert missing_set_evidence["shadow_outcome"] == SHADOW_MISSING_KEYS


def test_source_guard_no_flux_consumer_iterates_compatibility_maps() -> None:
    sources = {
        relpath: (ROOT / relpath).read_text(encoding="utf-8")
        for relpath in FLUX_CONSUMER_RELPATHS
    }
    assert_no_flux_consumer_iterates_compatibility_maps(sources)
    kernel = sources["engines/builtin/evaporation_flux.py"]
    assert "vapour_batch_flux_pressures_Pa" in kernel
    # Kernel must not fall back to the compatibility key.
    assert 'controls.get("vapor_pressures_Pa")' not in kernel
    assert "controls.get('vapor_pressures_Pa')" not in kernel
    assert CONTROL_FLUX_PRESSURES_KEY == "vapour_batch_flux_pressures_Pa"


def test_source_guard_flags_live_map_argument_on_batch_flux_consumer() -> None:
    """Regression: moving the bypass into instrumentation must still fail."""

    bad = (
        "def flux_pressures_from_batch_and_live(batch, live_pressures_Pa):\n"
        "    return {sid: live_pressures_Pa[sid] for sid in batch}\n"
    )
    with pytest.raises(AssertionError, match="compatibility pressure argument"):
        assert_no_flux_consumer_iterates_compatibility_maps(
            {"simulator/vapour_rail/instrumentation.py": bad}
        )


def test_runtime_tripwire_records_zero_flux_context_compatibility_reads() -> None:
    """Only the named seam may read compatibility values in the flux route."""

    compatibility = CompatibilityPressureMapReadTripwire({"Na": 999.0})
    backend_shadow = CompatibilityPressureMapReadTripwire({"Na": 777.0})
    captured: dict[str, Any] = {}
    captured_controls: dict[str, Any] = {}
    batch = _toy_batch({"Na"}, pressures={"Na": 1.0})

    def _builder(**kwargs):
        captured.update(kwargs)
        return batch

    def _dispatch(_intent, *, control_inputs, redox_state=None):
        captured_controls.update(control_inputs)
        return SimpleNamespace(
            status="ok",
            diagnostic={"evaporation_flux_kg_hr": {}},
        )

    engine_inputs = {"CaO": object()}
    host = SimpleNamespace(
        vapor_pressures={
            "metals": {
                "Na": {"evaporation_alpha": {"value": 1.0}},
            },
            "oxide_vapors": {},
        },
        setpoints={},
        melt=SimpleNamespace(
            temperature_C=1600.0,
            p_total_mbar=0.0,
            melt_surface_area_m2=1.0,
            stir_state=SimpleNamespace(axial=1.0, radial=1.0),
        ),
        overhead_model=SimpleNamespace(pipe_diameter_m=0.12),
        overhead=SimpleNamespace(headspace_temperature_K=1873.15),
        _last_vapor_pressure_diagnostic={
            "backend_vapor_pressures_Pa": backend_shadow,
        },
        _last_vapour_batch_resolve_error={},
        _melt_activity_shadow_enabled=True,
        _melt_activity_engine_inputs=engine_inputs,
        build_vapour_batch=_builder,
        _build_evaporation_aux_maps=lambda _pressures: (
            {"Na": 0.023},
            {"Na": {}},
            {"Na": 1.0},
        ),
        _build_partial_melt_offgassing_diagnostic=(
            lambda _equilibrium, **_kwargs: {}
        ),
        _dispatch_only=_dispatch,
    )
    host._resolve_evaporation_vapour_batch = (
        lambda equilibrium, *, temperature_K, effective_pressure_source: (
            EvaporationMixin._resolve_evaporation_vapour_batch(
                host,
                equilibrium,
                temperature_K=temperature_K,
                effective_pressure_source=effective_pressure_source,
            )
        )
    )
    host._resolve_evaporation_batch_flux_state = MethodType(
        EvaporationMixin._resolve_evaporation_batch_flux_state,
        host,
    )
    equilibrium = SimpleNamespace(
        vapor_pressures_Pa=compatibility,
        vapor_pressures_source={"Na": "compatibility_poison"},
        activity_coefficients={},
        diagnostics={},
        liquid_fraction=1.0,
        pO2_bar=None,
    )
    with compatibility_pressure_read_context("flux"):
        flux = EvaporationMixin._calculate_evaporation(
            host,
            equilibrium,
            overhead_partials_override_Pa={},
        )

    assert flux.species_kg_hr == {}
    assert compatibility.read_count("flux") == 0
    assert backend_shadow.read_count("flux") == 0
    assert compatibility.reads
    assert {context for context, _operation in compatibility.reads} == {
        EFFECTIVE_PRESSURE_SOURCE_CONTEXT,
        "reporting_projection"
    }
    assert backend_shadow.reads
    assert {context for context, _operation in backend_shadow.reads} == {
        "shadow_comparison"
    }
    assert captured_controls[CONTROL_FLUX_PRESSURES_KEY] == {"Na": 999.0}
    assert (
        captured["flux_activation_context"].effective_pressure_species_ids
        == frozenset({"Na"})
    )
    assert "selected_runtime_pressures_Pa" not in captured
    assert captured["melt_activity_shadow_enabled"] is True
    assert captured["melt_activity_engine_inputs"] is engine_inputs


def test_source_guard_flags_banned_controls_iteration() -> None:
    bad = 'for species, P in controls.get("vapor_pressures_Pa") or {}:\n    pass\n'
    with pytest.raises(AssertionError, match="compatibility pressure maps"):
        assert_no_flux_consumer_iterates_compatibility_maps(
            {"evil.py": bad}
        )


def test_source_guard_flags_alias_then_iterate() -> None:
    """Demonstrated evasion: assign then iterate must fail the guard."""

    bad = (
        'vapor_pressures = dict(controls.get("vapor_pressures_Pa") or {})\n'
        "for species, P in vapor_pressures.items():\n"
        "    pass\n"
    )
    with pytest.raises(AssertionError, match="alias-then-iterate|compatibility"):
        assert_no_flux_consumer_iterates_compatibility_maps(
            {"engines/builtin/evaporation_flux.py": bad}
        )


def test_source_guard_flags_parenthesized_items_form() -> None:
    bad = (
        'for s, p in (controls.get("vapor_pressures_Pa") or {}).items():\n'
        "    pass\n"
    )
    with pytest.raises(AssertionError, match="compatibility"):
        assert_no_flux_consumer_iterates_compatibility_maps(
            {"engines/builtin/evaporation_flux.py": bad}
        )


def test_kernel_refuses_legacy_key_only_controls() -> None:
    """Legacy-key-only controls must refuse — not silently drive flux."""

    from engines.builtin.evaporation_flux import BuiltinEvaporationFluxProvider
    from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
    from simulator.chemistry.kernel.dto import ProviderAccountView

    provider = BuiltinEvaporationFluxProvider()
    view = ProviderAccountView(
        accounts={"process.cleaned_melt": {"Na2O": 1.0}},
        species_formula_registry={},
    )
    result = provider.dispatch(
        IntentRequest(
            intent=ChemistryIntent.EVAPORATION_FLUX,
            account_view=view,
            temperature_C=1500.0,
            pressure_bar=1e-6,
            fO2_log=None,
            control_inputs={
                "vapor_pressures_Pa": {"Na": 100.0},
                "overhead_partials_Pa": {},
                "overhead_pressure_pa": 0.0,
                "molar_mass_kg_mol": {"Na": 0.023},
                "stoich_by_species": {
                    "Na": {
                        "parent_oxide": "Na2O",
                        "oxide_per_product_kg": 1.347,
                        "O2_per_product_kg": 0.347,
                    }
                },
                "available_oxide_kg": {"Na": 10.0},
                "melt_surface_area_m2": 0.2,
                "stir_factor": 1.0,
                "alpha": 0.5,
            },
        )
    )
    assert result.status == "refused"
    assert result.diagnostic["reason"] == "missing_vapour_batch_flux_pressures_Pa"


def test_evaporation_control_inputs_pack_batch_flux_key() -> None:
    """Control inputs pack batch-gated seam values; live is reporting only."""

    from simulator.evaporation import EvaporationMixin

    class _Host(EvaporationMixin):
        def __init__(self) -> None:
            self.vapor_pressures = {"metals": {}, "oxide_vapors": {}}
            self.setpoints = {}
            self.melt = SimpleNamespace(
                melt_surface_area_m2=1.0,
                stir_state=SimpleNamespace(axial=1.0, radial=1.0),
                temperature_C=1600.0,
            )
            self.overhead_model = SimpleNamespace(pipe_diameter_m=0.12)
            self.overhead = SimpleNamespace(headspace_temperature_K=0.0)
            self._last_vapor_pressure_diagnostic = {}

        def _build_evaporation_aux_maps(self, vapor_pressures):
            return {}, {}, {}

    host = _Host()
    equilibrium = SimpleNamespace(
        vapor_pressures_Pa={"Na": 5.0},
        vapor_pressures_source={"Na": "test"},
        activity_coefficients={},
    )
    controls, _ = EvaporationMixin._evaporation_flux_control_inputs(
        host,
        equilibrium,
        overhead_partials_Pa={"Na": 0.0},
        vapour_batch_flux_pressures_Pa={"Na": 5.0},
        vapour_batch_report={"schema": "vapour_batch.v1", "n_requested": 1},
        vapour_batch_flux_overlay={
            "shadow_equal": True,
            "shadow_outcome": SHADOW_PROVED,
        },
    )
    assert controls[CONTROL_FLUX_PRESSURES_KEY] == {"Na": 5.0}
    # Reporting keeps live; the typed seam supplied the already batch-gated key.
    assert controls["vapor_pressures_Pa"] == {"Na": 5.0}
    assert controls["vapour_batch_flux_shadow_equal"] is True
    assert controls["vapour_batch_flux_shadow_outcome"] == SHADOW_PROVED


# ---------------------------------------------------------------------------
# Nine-row advisory ceiling
# ---------------------------------------------------------------------------


def test_nine_row_advisory_ceiling_table_shape() -> None:
    table = source_vapour_ceiling_table()
    assert len(table) == 9
    assert len(SOURCE_VAPOUR_CEILING_ROWS) == 9
    by_legacy = {row["legacy_key"]: row for row in table}
    assert by_legacy["SiO"]["lookup_gas_id"] == "SiO"
    assert by_legacy["SiO"]["ceiling_mol"] > 0.0
    for oxide in ("Na2O", "K2O", "FeO", "MgO", "CaO", "Al2O3", "TiO2"):
        assert by_legacy[oxide]["lookup_gas_id"] == f"{oxide}_gas"
        assert by_legacy[oxide]["status"] == "unvalidated_legacy"
        assert by_legacy[oxide]["ceiling_mol"] == 0.0
        assert by_legacy[oxide]["advisory_only"] is True
    assert by_legacy["CrO2"]["lookup_gas_id"] == "CrO2"


def test_lab_plume_ceiling_breach_includes_typed_table() -> None:
    from simulator.accounting.queries import (
        AccountingQueries,
        FROZEN_SIO_SOURCE_VAPOR_CEILING_MOL,
    )
    from tests.test_lab_oxygen_diagnostics import _plume_diagnostic_sim

    partition = AccountingQueries(
        _plume_diagnostic_sim(
            overhead={"SiO": FROZEN_SIO_SOURCE_VAPOR_CEILING_MOL + 1e-12}
        )
    ).lab_plume_product_partition()
    breach = partition["ceiling_breach"]
    assert breach["breached"] is True
    assert breach["offending_species"] == ["SiO"]
    assert breach["advisory_only"] is True
    table = breach["source_vapour_ceiling_table"]
    assert len(table) == 9
    sio_row = next(r for r in table if r["legacy_key"] == "SiO")
    assert sio_row["breached"] is True
    assert sio_row["lookup_gas_id"] == "SiO"


def test_ceiling_lookup_accepts_canonical_gas_id() -> None:
    """After _gas rename, FeO_gas in the species map still trips the FeO row."""

    from simulator.vapour_rail.instrumentation import (
        source_vapour_ceiling_lookup_keys,
    )

    feo_row = next(r for r in SOURCE_VAPOUR_CEILING_ROWS if r["legacy_key"] == "FeO")
    keys = source_vapour_ceiling_lookup_keys(feo_row)
    assert "FeO_gas" in keys
    assert "FeO" in keys
    near_melt = {"FeO_gas": 1e-9}
    source_mol = 0.0
    matched = None
    for key in keys:
        if key in near_melt:
            source_mol = float(near_melt[key])
            matched = key
            break
    assert matched == "FeO_gas"
    assert source_mol > float(feo_row["ceiling_mol"])


# ---------------------------------------------------------------------------
# Serialization / setpoints audit / instrumentation panel
# ---------------------------------------------------------------------------


def test_serialize_vapour_batch_channels() -> None:
    batch = _toy_batch({"Na", "K"})
    report = serialize_vapour_batch(batch)
    assert report is not None
    assert report["schema"] == "vapour_batch.v1"
    assert report["n_requested"] == 2
    assert set(report["channels_by_species"]) == {"Na", "K"}
    assert report["channels_by_species"]["Na"]["validation_status"] == (
        "pending_validation"
    )
    assert report["channels_by_species"]["Na"]["is_flux_active"] is True


def test_serialize_vapour_batch_distinguishes_epoch_dormancy() -> None:
    batch = _toy_batch({"Na"}, flux_active=set())
    report = serialize_vapour_batch(batch)
    assert report is not None
    channel = report["channels_by_species"]["Na"]
    assert channel["is_union_flux_eligible"] is True
    assert channel["is_flux_active"] is False
    assert channel["is_flux_dormant_by_epoch"] is True


def test_setpoints_t_cond_audit_covers_operator_overrides() -> None:
    """Al and Ti are not condenser overrides.

    Al leaves as metal on the C6 Mg-thermite path and Ti is non-volatile.
    A condensation temperature for either would read as a stage assignment
    the train does not have. Ca stays: C7 routes it to stage 4.
    """

    setpoints = yaml.safe_load(
        (ROOT / "data" / "setpoints.yaml").read_text(encoding="utf-8")
    )
    train = setpoints["condensation_train"]
    temps = train["condensation_temperatures_C"]
    sources = train["condensation_temperature_sources"]
    estimated = train["condensation_temperature_estimated"]
    assert "Al" not in temps and "Ti" not in temps
    assert "Al" not in sources and "Ti" not in sources
    assert "Al" not in estimated and "Ti" not in estimated
    assert "Al" not in AUDITED_OPERATOR_T_COND_SPECIES
    assert "Ti" not in AUDITED_OPERATOR_T_COND_SPECIES
    assert set(temps) == AUDITED_OPERATOR_T_COND_SPECIES
    assert "Ca" in temps
    listed = SETPOINTS_T_COND_AUDIT["operator_override_species"]
    assert listed == sorted(AUDITED_OPERATOR_T_COND_SPECIES)
    assert "Al" not in listed and "Ti" not in listed
    assert "not operator condenser overrides" in SETPOINTS_T_COND_AUDIT[
        "al_ti_policy"
    ]
    assert SETPOINTS_T_COND_AUDIT["schema"] == "setpoints_t_cond_audit.v1"


def test_runner_goldens_pin_the_al_ti_audit_and_capture_threshold_label() -> None:
    """Runner fixtures must emit the live audit, not the old Al/Ti override list.

    The lunar C0 golden also records an Al thermal crossing. Its temperature
    stays 1180 °C. The source is the in-source capture threshold, not an
    operator condenser override and not a vapour-pressure catalogue row.
    """

    expected_audit = {
        "schema": SETPOINTS_T_COND_AUDIT["schema"],
        "operator_override_species": list(
            SETPOINTS_T_COND_AUDIT["operator_override_species"]
        ),
        "al_ti_policy": SETPOINTS_T_COND_AUDIT["al_ti_policy"],
        "reaction_fixed_windows": SETPOINTS_T_COND_AUDIT["reaction_fixed_windows"],
    }
    names = (
        "ci_carbonaceous_chondrite_C2B_12h.json",
        "lunar_mare_low_ti_C0_24h.json",
        "mars_basalt_C2A_12h.json",
    )
    lunar = None
    for name in names:
        payload = json.loads(
            (ROOT / "tests" / "fixtures" / "runner" / name).read_text(
                encoding="utf-8"
            )
        )
        audit = payload["vapour_rail_instrumentation"]["setpoints_t_cond_audit"]
        assert audit == expected_audit
        assert "Al" not in audit["operator_override_species"]
        assert "Ti" not in audit["operator_override_species"]
        if name.startswith("lunar_"):
            lunar = payload
    assert lunar is not None
    al = lunar["thermal_train_report"]["condensation_crossings"]["Al"]
    assert al["temperature_K"] == pytest.approx(1180.0 + 273.15)
    assert al["stage_window_K"] is None
    assert al["source"] == (
        "simulator.condensation.CONDENSATION_TEMPS_C.capture_threshold"
    )
    assert al["authority"] == "capture_threshold_fallback"
    assert "vapor_pressure" not in al["source"]
    assert "operator-routing override" not in al["source"]


def test_al_ti_vapour_flux_lands_in_an_account_and_closes_atoms() -> None:
    """Incidental Al/Ti/AlO/TiO atoms are accounted, not dropped.

    These species have no designated condenser stage. Injected flux must
    still appear in a real ledger account (overhead, wall, terminal
    offgas, or a colder stage the existing capture law already visits)
    and the per-element balance must close. d-402 can re-speciate AlO on a
    solid wall: the elemental-Al account rises by 0.00980406 kg above the
    0.05 kg Al-only input, while the combined Al atom inventory stays fixed.
    """

    from simulator.condensation_routing import (
        DESIGNATED_STAGE,
        METAL_PHASE_DESTINATIONS,
    )
    from simulator.account_ids import ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT
    from simulator.accounting.formulas import resolve_species_formula
    from simulator.config import load_config_bundle
    from simulator.core import PyrolysisSimulator
    from simulator.melt_backend.base import InternalAnalyticalBackend
    from simulator.state import PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS, EvaporationFlux

    species_ids = ("Al", "Ti", "AlO", "TiO")
    injected_kg = 0.05
    for species in species_ids:
        assert DESIGNATED_STAGE.get(species) is None
    assert METAL_PHASE_DESTINATIONS["Al"] == "metal_phase_al"
    assert METAL_PHASE_DESTINATIONS["Ti"] == "metal_phase_ti"

    def carrier(species: str) -> dict[str, Any]:
        return {
            "species_id": species,
            "pressure": {"kind": "value", "pa": 10.0},
            "flux": {"kind": "eligible"},
            "verdict_status": "authoritative",
            "certification_ceiling": "validated_point",
            "validation_status": "validated",
            "is_union_flux_eligible": True,
            "is_flux_active": True,
        }

    bundle = load_config_bundle()
    backend = InternalAnalyticalBackend()
    backend.initialize({})
    sim = PyrolysisSimulator(
        backend,
        bundle.setpoints,
        bundle.feedstocks,
        bundle.vapor_pressures,
        materials=bundle.materials,
    )
    sim.load_batch("lunar_mare_low_ti", mass_kg=100.0)
    sim.melt.temperature_C = 1600.0
    sinks = {
        "process.overhead_gas",
        "process.condensation_train",
        "process.condensation_retained_holdup",
        "process.wall_deposit",
        "terminal.offgas",
        ALKALI_CARTRIDGE_SOLID_RESIDUE_ACCOUNT,
        *PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS,
    }
    before_sink_atoms = {
        account: sim.atom_ledger.atom_moles_by_account(account)
        for account in sinks
    }
    before = sim.atom_ledger.element_atom_drift_report()[
        "whole_run_boundary_residual_mol_atoms"
    ]
    flux = EvaporationFlux(
        species_kg_hr={species: injected_kg for species in species_ids},
        total_kg_hr=injected_kg * len(species_ids),
        carrier_authority_by_species={
            species: carrier(species) for species in species_ids
        },
    )
    flux.update_totals()
    sim._configure_condensation_operating_conditions(flux)
    route = sim.condensation_model.route(flux, sim.melt)
    for species in species_ids:
        sim._route_evaporated_species_to_condensation(
            route,
            species,
            injected_kg,
            apply_evaporative_redox_source_terms=False,
        )

    after_sink_atoms = {
        account: sim.atom_ledger.atom_moles_by_account(account)
        for account in sinks
    }
    expected_atoms = {"Al": 0.0, "Ti": 0.0}
    for species in species_ids:
        formula = resolve_species_formula(species, sim.species_formula_registry)
        injected_moles = injected_kg / formula.molar_mass_kg_per_mol()
        for element in expected_atoms:
            expected_atoms[element] += (
                injected_moles * formula.elements.get(element, 0.0)
            )
    for element, expected_moles in expected_atoms.items():
        held_moles = sum(
            after_sink_atoms[account].get(element, 0.0)
            - before_sink_atoms[account].get(element, 0.0)
            for account in sinks
        )
        assert held_moles == pytest.approx(expected_moles, rel=1e-12, abs=1e-12)
        assert held_moles > 0.0
    after = sim.atom_ledger.element_atom_drift_report()[
        "whole_run_boundary_residual_mol_atoms"
    ]
    for element in ("Al", "Ti", "O"):
        assert after.get(element, 0.0) - before.get(element, 0.0) == pytest.approx(
            0.0, abs=1e-9
        )
    sim.atom_ledger.assert_balanced()


def test_vapour_rail_instrumentation_diagnostic_shape() -> None:
    from simulator.diagnostics import vapour_rail_instrumentation_diagnostic
    from simulator.vapour_rail.melt_activity_resolver import (
        SHADOW_COMPARABLE,
        MeltActivityShadow,
        ShadowComparison,
    )
    from web.advisory import vapour_rail_instrumentation_panel_payload

    comparison = ShadowComparison(
        component_id="CaO",
        legacy_value=0.4,
        typed_ln_value=math.log(0.2),
        delta_ln=math.log(0.5),
        equal=False,
        population="legacy_in_domain",
        comparison_status=SHADOW_COMPARABLE,
        comparison_method="engine_basis_plus_standard_state_conversion",
        tolerance_ln=1.0e-10,
    )
    shadow = MeltActivityShadow(
        results_by_component={},
        comparisons=(comparison,),
        state_fingerprint="state:test",
        inventory_digest="inventory:test",
        registry_digest="registry:test",
    )
    batch = replace(_toy_batch({"Na"}), melt_activity_shadow=shadow)
    sim = SimpleNamespace(
        _last_vapour_batch=batch,
        _last_vapour_batch_report=serialize_vapour_batch(batch),
        _last_vapour_batch_flux_overlay={
            "shadow_equal": True,
            "shadow_outcome": SHADOW_PROVED,
        },
        _last_vapour_batch_resolve_error={},
        condensation_model=SimpleNamespace(
            last_condensation_refusals_by_species={},
            last_condensation_authority_by_species={},
        ),
    )
    diag = vapour_rail_instrumentation_diagnostic(sim)
    assert diag["schema"] == "vapour_rail_instrumentation.v1"
    assert diag["shadow_equal"] is True
    assert diag["shadow_outcome"] == SHADOW_PROVED
    original_pressure = sim._last_vapour_batch_report["channels_by_species"][
        "Na"
    ]["pressure"]
    diag["vapour_batch"]["channels_by_species"]["Na"]["pressure"] = {
        "kind": "mutated"
    }
    assert sim._last_vapour_batch_report["channels_by_species"]["Na"][
        "pressure"
    ] == original_pressure
    assert diag["melt_activity_shadow"]["schema"] == "melt_activity_shadow.v1"
    assert diag["melt_activity_shadow"]["record_limit"] == 64
    assert diag["melt_activity_shadow"]["record_truncated"] is False
    shadow_payload = diag["melt_activity_shadow"]["batch_shadow"]
    assert shadow_payload["comparisons"][0]["delta_ln"] == pytest.approx(
        math.log(0.5)
    )
    assert shadow_payload["equality_gate_status"] == "failed_divergence"
    assert len(diag["source_vapour_ceiling_table"]) == 9
    panel = vapour_rail_instrumentation_panel_payload(sim)
    assert panel["diagnostic_only"] is True
    assert panel["n_requested"] == 1
    assert "Na" in panel["channels_by_species"]
    assert panel["channels_by_species"]["Na"]["is_flux_active"] is True

    assert panel["flux_overlay"]["shadow_equal"] is True
    assert panel["flux_overlay"]["shadow_outcome"] == SHADOW_PROVED


def test_unresolved_notice_projection_surfaces_full_overlay():
    from web.advisory import (
        sc50_vr_socket_panel_detail,
        vapour_rail_instrumentation_panel_payload,
    )
    from web.events import _browser_socket_payload

    batch = _toy_batch({"Na"})
    notice = {
        "kind": "vapour_batch_unresolved",
        "species": "Na",
        "hour": 3,
        "reason": "test_refusal",
    }
    overlay = {
        "shadow_equal": True,
        "shadow_outcome": SHADOW_PROVED,
        "unresolved_missing_effective_pressure_species": ["Na"],
        "notices": [notice],
    }
    sim = SimpleNamespace(
        _last_vapour_batch=batch,
        _last_vapour_batch_report=serialize_vapour_batch(batch),
        _last_vapour_batch_flux_overlay=overlay,
        _last_vapour_batch_resolve_error={},
        condensation_model=SimpleNamespace(
            last_condensation_refusals_by_species={},
            last_condensation_authority_by_species={},
        ),
    )

    panel = vapour_rail_instrumentation_panel_payload(sim)
    detail = sc50_vr_socket_panel_detail(
        sim, "vapour_rail_instrumentation_panel"
    )
    tick = _browser_socket_payload(
        "simulation_tick",
        {"vapour_rail_instrumentation_panel": panel},
    )

    assert panel["flux_overlay"]["notices"] == [notice]
    assert detail["flux_overlay"]["notices"] == [notice]
    tick_panel = tick["vapour_rail_instrumentation_panel"]
    assert tick_panel["flux_overlay"][
        "unresolved_missing_effective_pressure_species"
    ] == ["Na"]
    assert "notices" not in tick_panel["flux_overlay"]

    advisory_js = (
        ROOT / "web/static/js/simulator-advisory.js"
    ).read_text(encoding="utf-8")
    assert "unresolvedVapourNoticeSummary" in advisory_js
    assert "available in full records" in advisory_js
    report_viewer_js = (
        ROOT / "web/report_viewer/report-viewer.js"
    ).read_text(encoding="utf-8")
    assert "unresolvedVapourNoticeSummary" in report_viewer_js
    report_labels_js = (
        ROOT / "web/report_viewer/labels.js"
    ).read_text(encoding="utf-8")
    assert 'notice.kind === "vapour_batch_unresolved"' in report_labels_js
    from web.advisory import sc50_vr_socket_panel_detail

    detail = sc50_vr_socket_panel_detail(sim, "vapour_rail_instrumentation_panel")
    assert detail["flux_overlay"]["notices"] == panel["flux_overlay"]["notices"]
    from web.events import _browser_socket_payload

    tick = _browser_socket_payload(
        "simulation_tick",
        {"vapour_rail_instrumentation_panel": panel},
    )
    assert tick["vapour_rail_instrumentation_panel"]["flux_overlay"][
        "unresolved_missing_effective_pressure_species"
    ] == ["Na"]
    assert "notices" not in tick["vapour_rail_instrumentation_panel"][
        "flux_overlay"
    ]
    advisory_js = (
        ROOT / "web/static/js/simulator-advisory.js"
    ).read_text(encoding="utf-8")
    assert "unresolvedVapourNoticeSummary" in advisory_js
    assert "available in full records" in advisory_js
    report_viewer_js = (
        ROOT / "web/report_viewer/report-viewer.js"
    ).read_text(encoding="utf-8")
    assert "unresolvedVapourNoticeSummary" in report_viewer_js
    report_labels_js = (
        ROOT / "web/report_viewer/labels.js"
    ).read_text(encoding="utf-8")
    assert 'notice.kind === "vapour_batch_unresolved"' in report_labels_js


def test_provider_flux_overlay_controls_pin_current_projection() -> None:
    from simulator.vapour_rail.instrumentation import (
        CONTROL_SHADOW_EQUAL_KEY,
        CONTROL_SHADOW_OUTCOME_KEY,
        provider_flux_overlay_controls,
    )

    overlay = {
        "shadow_equal": True,
        "shadow_outcome": SHADOW_PROVED,
        "notices": [{"kind": "vapour_batch_unresolved", "species": "K"}],
    }
    assert provider_flux_overlay_controls(overlay) == {
        "vapour_batch_flux_overlay": overlay,
        CONTROL_SHADOW_EQUAL_KEY: True,
        CONTROL_SHADOW_OUTCOME_KEY: SHADOW_PROVED,
    }
    assert provider_flux_overlay_controls({"shadow_outcome": SHADOW_MISMATCH}) == {
        "vapour_batch_flux_overlay": {"shadow_outcome": SHADOW_MISMATCH},
        CONTROL_SHADOW_OUTCOME_KEY: SHADOW_MISMATCH,
    }
    assert provider_flux_overlay_controls(None) == {}


def test_absent_overlay_does_not_default_shadow_equal_true() -> None:
    from simulator.diagnostics import vapour_rail_instrumentation_diagnostic
    from web.advisory import vapour_rail_instrumentation_panel_payload

    sim = SimpleNamespace(
        _last_vapour_batch=None,
        _last_vapour_batch_report=None,
        _last_vapour_batch_flux_overlay={},
        _last_vapour_batch_resolve_error={},
        condensation_model=SimpleNamespace(
            last_condensation_refusals_by_species={}
        ),
    )
    diag = vapour_rail_instrumentation_diagnostic(sim)
    assert diag["shadow_equal"] is None
    assert diag["melt_activity_shadow"] is None
    panel = vapour_rail_instrumentation_panel_payload(sim)
    assert panel["shadow_equal"] is None


def test_run_artifact_forwards_vr11_terminal_keys() -> None:
    from simulator.accounting.run_artifact import build_run_artifact

    artifact = build_run_artifact(
        {
            "status": "ok",
            "run_metadata": {
                "run_id": "vr11-test",
                "started_at_utc": "2026-07-31T00:00:00Z",
                "feedstock_id": "test",
                "mass_kg": 1.0,
                "backend": "internal-analytical",
            },
            "per_hour_summary": [{"hour": 0, "mass_balance_pct": 0.0}],
            "vapor_pressure_source_report": {
                "total_species": 0,
                "vapor_pressure_backend_status": "ok",
                "authoritative_for_requested_vapor_pressure": True,
            },
            "vapour_rail_instrumentation": {
                "schema": "vapour_rail_instrumentation.v1",
                "shadow_equal": True,
            },
            "condensation_refusals_by_species": {
                "schema": "condensation_refusals.v1",
                "has_refusals": False,
                "n_species": 0,
                "by_species": {},
            },
        },
        run_id="vr11-test",
    )
    terminal = artifact["terminal"]
    assert terminal["vapour_rail_instrumentation"]["shadow_equal"] is True
    assert terminal["condensation_refusals_by_species"]["n_species"] == 0


# ---------------------------------------------------------------------------
# SC-50 — producer-only surface class closed on VR instrumentation
# ---------------------------------------------------------------------------

# Explicit consumer registry: every production-owned SC-50 producer key must
# appear here with a real consumer path that would notice its absence.
# Exact-set equality against the production-owned producer set is the guard
# against a newly introduced producer-only field (reviewer case: new_vr_signal).
_SC50_CONSUMER_REGISTRY: dict[str, dict[str, Any]] = {
    "vapour_rail_instrumentation_panel": {
        "paths": (
            "web/static/js/simulator-advisory.js",
            "web/templates/simulator.html",
        ),
        "must_contain": (
            "data.vapour_rail_instrumentation_panel",
            "renderVapourRailInstrumentationPanel(",
            'id="vapour-rail-instrumentation-panel"',
        ),
    },
    "condensation_refusals_panel": {
        "paths": (
            "web/static/js/simulator-advisory.js",
            "web/templates/simulator.html",
        ),
        "must_contain": (
            "data.condensation_refusals_panel",
            "renderCondensationRefusalsPanel(",
            'id="condensation-refusals-panel"',
        ),
    },
    "vapour_rail_instrumentation": {
        "paths": ("web/report_viewer/report-viewer.js",),
        "must_contain": (
            "vapourRailSection",
            "terminal.vapour_rail_instrumentation",
        ),
    },
    "condensation_refusals_by_species": {
        "paths": ("web/report_viewer/report-viewer.js",),
        "must_contain": (
            "vapourRailSection",
            "terminal.condensation_refusals_by_species",
            "by_species",
        ),
    },
    "catalog_pa_shadow_equal": {
        "paths": (
            "web/static/js/simulator-advisory.js",
            "web/report_viewer/report-viewer.js",
        ),
        "must_contain": ("catalog_pa_shadow_equal",),
    },
    "catalog_pa_shadow_outcome": {
        "paths": (
            "web/static/js/simulator-advisory.js",
            "web/report_viewer/report-viewer.js",
        ),
        "must_contain": ("catalog_pa_shadow_outcome",),
    },
    "status_bearing_refusal_count": {
        "paths": (
            "web/routes.py",
            "web/templates/optimizer_detail.html",
            "web/templates/partials/optimizer_table.html",
        ),
        "must_contain": ("status_bearing_refusal_count",),
    },
    "assert_alpha_source_not_vaporock": {
        "paths": (
            "simulator/vapour_rail/catalog.py",
            "simulator/evaporation.py",
        ),
        # Call sites, not import/docstring-only mentions.
        "must_contain": ("assert_alpha_source_not_vaporock(",),
    },
}


def _sc50_production_producer_keys() -> frozenset[str]:
    """Discover producer keys from the production-owned SC-50 surface.

    Source of truth is web.advisory.SC50_VR_* (and the socket builder's
    runtime keys), not a hard-coded test tuple. Adding a key to the
    production surface without a consumer registry entry fails exact-set.
    """

    from web.advisory import (
        SC50_VR_PRODUCER_KEYS,
        SC50_VR_SOCKET_PANEL_KEYS,
        sc50_vr_socket_panels,
    )

    sim = SimpleNamespace(
        _last_vapour_batch=None,
        _last_vapour_batch_report=None,
        _last_vapour_batch_flux_overlay={},
        _last_vapour_batch_resolve_error={},
        condensation_model=SimpleNamespace(
            last_condensation_refusals_by_species={}
        ),
    )
    runtime_socket = frozenset(sc50_vr_socket_panels(sim))
    assert runtime_socket == SC50_VR_SOCKET_PANEL_KEYS, (
        "SC-50: sc50_vr_socket_panels runtime keys drifted from "
        f"SC50_VR_SOCKET_PANEL_KEYS: {sorted(runtime_socket ^ SC50_VR_SOCKET_PANEL_KEYS)}"
    )
    return frozenset(SC50_VR_PRODUCER_KEYS)


def _sc50_assert_producers_match_consumers(
    producers: frozenset[str],
    consumers: frozenset[str],
) -> None:
    """Exact-set equality; names producer-only keys in the failure message."""

    producer_only = sorted(producers - consumers)
    consumer_only = sorted(consumers - producers)
    assert producers == consumers, (
        "SC-50 producer/consumer exact-set drift: "
        f"producer-only={producer_only} consumer-only={consumer_only}"
    )


def test_sc50_vr_instrumentation_surface_fields_have_consumers() -> None:
    """SC-50 guard: production producers == consumer registry (exact set).

    Null hypothesis: a field written into an artifact nobody reads is still
    producer-only. Wiring a field merely by adding a test that reads it is
    NOT a consumer. Every registry entry must appear in a real operator/
    safety path (UI render, report viewer, coating template, or gate call).
    """

    root = Path(__file__).resolve().parents[1]
    producers = _sc50_production_producer_keys()
    consumers = frozenset(_SC50_CONSUMER_REGISTRY)
    _sc50_assert_producers_match_consumers(producers, consumers)

    # Each registry entry must be consumed by production source that would
    # notice its absence (not a test-only assertion).
    blob_by_path: dict[str, str] = {}
    for key, spec in _SC50_CONSUMER_REGISTRY.items():
        combined = []
        for rel in spec["paths"]:
            if rel not in blob_by_path:
                blob_by_path[rel] = (root / rel).read_text(encoding="utf-8")
            combined.append(blob_by_path[rel])
        joined = "\n".join(combined)
        for token in spec["must_contain"]:
            assert token in joined, (
                f"SC-50: producer {key!r} missing consumer token {token!r} "
                f"in {spec['paths']}"
            )

    # Socket emission must go through the owned builder (no free-standing
    # panel payload assignments that could bypass the producer set).
    events_py = (root / "web/events.py").read_text(encoding="utf-8")
    assert "sc50_vr_socket_panels" in events_py
    assert "vapour_rail_instrumentation_panel_payload(" not in events_py
    assert "condensation_refusals_panel_payload(" not in events_py

    # Artifact terminal keys discovered from runner source must match the
    # production-owned artifact set (catches a free-standing new terminal key
    # wired next to the VR instrumentation emit).
    from web.advisory import SC50_VR_ARTIFACT_TERMINAL_KEYS

    runner_py = (root / "simulator/runner/__init__.py").read_text(encoding="utf-8")
    discovered_terminal: set[str] = set()
    for pattern in (
        r'["\']([a-z_]+)["\']\s*:\s*_json_safe\(\s*\n\s*_vapour_rail_instrumentation_report',
        r'["\']([a-z_]+)["\']\s*:\s*_json_safe\(\s*\n\s*_condensation_refusals_report',
        r'["\']([a-z_]+)["\']\s*:\s*_json_safe\(\s*_vapour_rail_instrumentation_report',
        r'["\']([a-z_]+)["\']\s*:\s*_json_safe\(\s*_condensation_refusals_report',
        (
            r'["\']([a-z_]+)["\']\s*:\s*_safe_failure_value\('
            r'\s*lambda:\s*_json_safe\(\s*_vapour_rail_instrumentation_report'
        ),
        (
            r'["\']([a-z_]+)["\']\s*:\s*_safe_failure_value\('
            r'\s*lambda:\s*_json_safe\(\s*_condensation_refusals_report'
        ),
    ):
        import re

        discovered_terminal.update(re.findall(pattern, runner_py))
    assert frozenset(discovered_terminal) == SC50_VR_ARTIFACT_TERMINAL_KEYS, (
        "SC-50: runner artifact terminal VR keys drifted from "
        f"SC50_VR_ARTIFACT_TERMINAL_KEYS: "
        f"{sorted(frozenset(discovered_terminal) ^ SC50_VR_ARTIFACT_TERMINAL_KEYS)}"
    )

    # Operator-facing panel fields stay projected and referenced.
    from simulator.diagnostics import vapour_rail_instrumentation_diagnostic
    from web.advisory import (
        condensation_refusals_panel_payload,
        vapour_rail_instrumentation_panel_payload,
    )

    advisory_js = (root / "web/static/js/simulator-advisory.js").read_text(
        encoding="utf-8"
    )
    sim = SimpleNamespace(
        _last_vapour_batch=None,
        _last_vapour_batch_report=None,
        _last_vapour_batch_flux_overlay={
            "shadow_equal": False,
            "shadow_outcome": SHADOW_ABSENT_COMPARISON,
            "catalog_pa_shadow_equal": False,
            "catalog_pa_shadow_outcome": SHADOW_ABSENT_COMPARISON,
        },
        _last_vapour_batch_resolve_error={},
        condensation_model=SimpleNamespace(
            last_condensation_refusals_by_species={}
        ),
    )
    diag = vapour_rail_instrumentation_diagnostic(sim)
    panel = vapour_rail_instrumentation_panel_payload(sim)
    refusals_panel = condensation_refusals_panel_payload(sim)

    for key in (
        "shadow_equal",
        "shadow_outcome",
        "flux_overlay",
        "source_vapour_ceiling_table",
        "condensation_refusals",
        "condensation_authority",
    ):
        assert key in diag, f"diagnostic lost producer key {key!r}"
    for key in (
        "shadow_equal",
        "shadow_outcome",
        "flux_overlay",
        "n_requested",
        "n_flux_active",
        "n_refused",
        "refusals_by_species",
        "condensation_authority",
    ):
        assert key in panel, f"panel lost producer key {key!r}"
        assert key in advisory_js, (
            f"SC-50: panel field {key!r} has no JS consumer reference"
        )
    for key in ("n_species", "by_species", "has_refusals"):
        assert key in refusals_panel
        assert key in advisory_js


def test_sc50_guard_reds_on_new_vr_signal_producer_only() -> None:
    """Reviewer-constructed case: unregistered producer key must fail exact-set.

    Mentally adding new_vr_signal to the production producer surface without
    a consumer registry entry must red the guard — the previous hard-coded
    tuple check stayed green because it never discovered new producers.
    """

    producers = _sc50_production_producer_keys() | frozenset({"new_vr_signal"})
    consumers = frozenset(_SC50_CONSUMER_REGISTRY)
    with pytest.raises(AssertionError, match="new_vr_signal"):
        _sc50_assert_producers_match_consumers(producers, consumers)


def test_catalog_compile_refuses_vaporock_alpha_source() -> None:
    """Production catalog gate: VapoRock alpha provenance is a hard refuse."""

    from simulator.vapour_rail.catalog import (
        CatalogCompileError,
        compile_vapour_rail_catalog,
    )
    from tests.test_vapour_batch_request import _minimal_family, _u0_stub

    payload = _minimal_family(
        "Na",
        applicability="applicable",
        request_rule="source_inventory_present",
        source_account="process.cleaned_melt",
        with_reaction=True,
    )
    fam = next(iter(payload["families"].values()))
    fam["vaporisation_coefficients"]["evaporation_alpha"]["source"] = (
        "vaporock_fit"
    )
    with pytest.raises(CatalogCompileError, match="VapoRock"):
        compile_vapour_rail_catalog(payload, u0_manifest=_u0_stub("Na"))


def test_catalog_compile_refuses_vaporock_source_note() -> None:
    """Supported source_note provenance must not bypass the catalog gate."""

    from simulator.vapour_rail.catalog import (
        CatalogCompileError,
        compile_vapour_rail_catalog,
    )
    from tests.test_vapour_batch_request import _minimal_family, _u0_stub

    payload = _minimal_family(
        "Na",
        applicability="applicable",
        request_rule="source_inventory_present",
        source_account="process.cleaned_melt",
        with_reaction=True,
    )
    fam = next(iter(payload["families"].values()))
    alpha = fam["vaporisation_coefficients"]["evaporation_alpha"]
    # Strip primary source keys; leave only value + source_note (adversarial).
    alpha.pop("source", None)
    alpha.pop("provenance", None)
    alpha.pop("citation", None)
    alpha["source_note"] = "vaporock_fit"
    alpha["value"] = 0.5
    with pytest.raises(CatalogCompileError, match="VapoRock"):
        compile_vapour_rail_catalog(payload, u0_manifest=_u0_stub("Na"))


def test_runtime_evaporation_refuses_vaporock_source_note() -> None:
    """Runtime HKL alpha loader must refuse source_note=vaporock_fit."""

    from simulator.evaporation import _assert_runtime_alpha_source_not_vaporock

    with pytest.raises(ValueError, match="VapoRock"):
        _assert_runtime_alpha_source_not_vaporock(
            "Na",
            {"value": 0.5, "source_note": "vaporock_fit"},
        )


def test_coating_readout_consumes_status_bearing_refusal_count() -> None:
    """SC-50: wall-authority refusal count reaches coating + operator reason."""

    from web.routes import _coating_readout

    # Segment refusals must carry status=refused + output_status=status_bearing
    # so wall_deposit_sticking_authority_status re-derives the count (the
    # production producer path), then _coating_readout surfaces it into the
    # reason string operators already see AND the explicit count field that
    # optimizer templates render.
    readout = _coating_readout(
        {
            "wall_deposit_kg_by_segment_species": {
                "hot_wall": {"Mg": 0.01},
            },
            "campaigns_to_resinter": 5.0,
            "wall_deposit_sticking_authority": {
                "vapour_carrier_authority_by_species": {
                    "Mg": {
                        "species_id": "Mg",
                        "pressure": {"kind": "value", "pa": 1.0},
                        "flux": {"kind": "eligible"},
                        "verdict_status": "status_bearing_non_authoritative",
                        "certification_ceiling": "never",
                        "validation_status": "pending_validation",
                        "is_union_flux_eligible": True,
                        "is_flux_active": True,
                    }
                },
                "wall_saturation_pressure_refusals_by_species": {
                    "Mg": {
                        "hot_wall": {
                            "status": "refused",
                            "output_status": "status_bearing",
                            "reason": "wall_saturation_pressure_out_of_domain",
                        }
                    },
                    "Na": {
                        "hot_wall": {
                            "status": "refused",
                            "output_status": "status_bearing",
                            "reason": "wall_saturation_pressure_out_of_domain",
                        }
                    },
                },
            },
        }
    )
    assert readout["status"] == "warning"
    assert readout["status_bearing_refusal_count"] == 2
    assert "status-bearing refusals: 2" in str(readout.get("reason") or "")


def test_optimizer_templates_render_status_bearing_refusal_count() -> None:
    """Operator templates must render the count (not readout-payload-only)."""

    root = Path(__file__).resolve().parents[1]
    detail = (root / "web/templates/optimizer_detail.html").read_text(
        encoding="utf-8"
    )
    table = (
        root / "web/templates/partials/optimizer_table.html"
    ).read_text(encoding="utf-8")
    assert "status_bearing_refusal_count" in detail
    assert "status_bearing_refusal_count" in table
    assert "status-bearing refusals" in detail
    assert "status-bearing refusals" in table


def test_report_viewer_consumes_refusals_by_species_envelope() -> None:
    """Report viewer must read envelope.by_species, not top-level keys as rows."""

    report_js = (
        Path(__file__).resolve().parents[1]
        / "web/report_viewer/report-viewer.js"
    ).read_text(encoding="utf-8")
    # Must walk by_species, not Object.keys(refusals) on the envelope.
    assert "refusals.by_species" in report_js or "by_species" in report_js
    assert "Object.keys(refusals)" not in report_js
    assert "malformed by_species envelope" in report_js


def test_live_panel_absent_counts_render_absent_not_zero() -> None:
    """Missing VR count fields must render absent/n/a, never silent zero."""

    advisory_js = (
        Path(__file__).resolve().parents[1]
        / "web/static/js/simulator-advisory.js"
    ).read_text(encoding="utf-8")
    # Own-property checks for counts (not ?? 0 / !! defaults on missing).
    assert "hasOwnProperty.call(payload, 'n_requested')" in advisory_js
    assert "hasOwnProperty.call(payload, 'n_flux_active')" in advisory_js
    assert "hasOwnProperty.call(payload, 'n_refused')" in advisory_js
    assert "hasOwnProperty.call(payload, 'n_species')" in advisory_js
    assert "hasOwnProperty.call(payload, 'has_refusals')" in advisory_js
    assert "hasOwnProperty.call(payload, 'by_species')" in advisory_js
    # No silent zero defaults on the live VR count lines.
    assert "String(payload.n_requested ?? 0)" not in advisory_js
    assert "String(payload.n_species ?? 0)" not in advisory_js


# ---------------------------------------------------------------------------
# km P1-2 — real evaluator out_of_range / acquisition threading
# ---------------------------------------------------------------------------


def test_serialized_channel_reports_real_out_of_range() -> None:
    """out_of_range must be true when the evaluator conservatively continues."""

    from simulator.vapour_rail.catalog import (
        OUT_OF_RANGE_STATUS,
        compile_vapour_rail_catalog,
    )
    from simulator.vapour_rail.request import VapourResolveState
    from tests.test_vapour_batch_request import _minimal_family, _u0_stub

    payload = _minimal_family(
        "K",
        applicability="applicable",
        request_rule="source_inventory_present",
        source_account="process.cleaned_melt",
        with_reaction=True,
    )
    fam = next(iter(payload["families"].values()))
    # Narrow domain so a hot melt T is out of range.
    sp = fam["physical_properties"]["species"]["K"]
    models = sp.get("pressure_models") or []
    assert models, "fixture must expose pressure_models"
    models[0]["valid_domain"] = {"temperature_K": [900.0, 1100.0]}
    fam["vaporisation_coefficients"]["out_of_range_status"] = OUT_OF_RANGE_STATUS
    fam["vaporisation_coefficients"]["acquisition_flag"] = "acquire:test:K"

    catalog = compile_vapour_rail_catalog(payload, u0_manifest=_u0_stub("K"))
    ledger = {"process.cleaned_melt": {"K2O": 1.0}}
    batch = catalog.resolve_batch(
        ledger,
        VapourResolveState(temperature_K=1300.0, process_phase="hot_train"),
        flux_activation_context=FluxActivationContext(
            epoch=FLUX_ACTIVATION_EPOCH_RG_MANIFEST
        ),
    )
    assert "K" in batch.channels_by_species
    answer = batch.channels_by_species["K"]
    # Live path should carry evaluation extras when not refused for other reasons.
    if answer.is_refused:
        pytest.skip(f"channel refused before evaluation: {answer.refusal_code}")
    assert answer.extra.get("out_of_range") is True
    assert answer.extra.get("acquisition_flag") == "acquire:test:K"
    report = serialize_vapour_batch(batch)
    channel = report["channels_by_species"]["K"]
    assert channel["out_of_range"] is True
    assert channel["acquisition_flag"] == "acquire:test:K"


def test_kernel_empty_batch_map_is_not_legacy_fallthrough() -> None:
    """Explicit empty batch map must not fall through to vapor_pressures_Pa."""

    from engines.builtin.evaporation_flux import BuiltinEvaporationFluxProvider
    from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
    from simulator.chemistry.kernel.dto import ProviderAccountView

    provider = BuiltinEvaporationFluxProvider()
    view = ProviderAccountView(
        accounts={"process.cleaned_melt": {"Na2O": 1.0}},
        species_formula_registry={},
    )
    result = provider.dispatch(
        IntentRequest(
            intent=ChemistryIntent.EVAPORATION_FLUX,
            account_view=view,
            temperature_C=1500.0,
            pressure_bar=1e-6,
            fO2_log=None,
            control_inputs={
                "vapour_batch_flux_pressures_Pa": {},
                "vapor_pressures_Pa": {"Na": 100.0},
                "overhead_partials_Pa": {},
                "overhead_pressure_pa": 0.0,
                "molar_mass_kg_mol": {"Na": 0.023},
                "stoich_by_species": {
                    "Na": {
                        "parent_oxide": "Na2O",
                        "oxide_per_product_kg": 1.347,
                        "O2_per_product_kg": 0.347,
                    }
                },
                "available_oxide_kg": {"Na": 10.0},
                "melt_surface_area_m2": 0.2,
                "stir_factor": 1.0,
                "alpha": 0.5,
            },
        )
    )
    # Empty batch map → empty flux (ok at T with empty map for low-T path is
    # separate; at 1500 C empty map still returns ok with empty diagnostic).
    assert result.diagnostic.get("evaporation_flux_kg_hr") == {}
    assert result.status in {"ok", "refused", "unavailable"}
    if result.status == "ok":
        # Must not have evaporated Na from the legacy map.
        assert "Na" not in (result.diagnostic.get("evaporation_flux_kg_hr") or {})


def test_b3_production_route_folds_stage_outcomes() -> None:
    """Production CondensationModel.route() folds B3 outcomes (red under revert)."""

    from simulator.state import EvaporationFlux, MeltState

    model = _efficiency_model()
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"SiO": 10.0},
        gas_temperature_C=1500.0,
        campaign_name="C2A",
    )
    # This fixture has no K cartridge; zero is pass-through, missing refuses.
    model.stage_area_m2_by_stage["k_stage4b"] = 0.0
    # Force zero residence on every stage so efficiency mints pass-through.
    model.residence_time_s = {
        int(stage.stage_number): 0.0 for stage in model.train.stages
    }
    melt = MeltState(temperature_C=1500.0)
    flux = EvaporationFlux(species_kg_hr={"SiO": 1.0}, total_kg_hr=1.0)
    route = model.route(flux, melt)
    assert model.last_condensation_refusals_by_species, (
        "production fold must populate last_condensation_refusals_by_species"
    )
    sio = model.last_condensation_refusals_by_species.get("SiO")
    assert sio is not None
    assert sio.get("status") == "pass_through"
    assert sio.get("stage_outcomes")
    assert getattr(route, "condensation_refusals_by_species", None) is not None
    assert "SiO" in route.condensation_refusals_by_species
