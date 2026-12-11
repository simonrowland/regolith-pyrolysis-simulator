from types import SimpleNamespace

from simulator.core import (
    PyrolysisSimulator,
    _MeltRedoxLiquidusFloorFallback,
)


def _redox_liquid_predicate(curve, *, fe_respeciation=True):
    simulator = SimpleNamespace(
        _resolved_melt_redox_gate_authority=lambda _authority: curve,
        # The floor presumption is admissible only for a Kress91 silicate.
        melt=SimpleNamespace(
            composition_wt_pct=lambda: {
                "SiO2": 50.0,
                "Al2O3": 50.0,
            }
        ),
    )
    # Keep this in-band Kress91 silicate fixture on the real shared liquid
    # predicate used by floor admission; the SimpleNamespace has no mixin.
    simulator._melt_redox_temperature_shift_is_liquid = (
        PyrolysisSimulator._melt_redox_temperature_shift_is_liquid.__get__(
            simulator
        )
    )
    predicate = (
        PyrolysisSimulator._fe_redox_respeciation_has_liquid_authority
        if fe_respeciation
        else PyrolysisSimulator._melt_redox_temperature_shift_is_liquid
    )
    result = predicate(
        simulator,
        1400.0 + 273.15,
        gate_authority=curve,
    )
    return result, simulator._last_melt_regime_diagnostic


def _kress_floor_curve(qualification):
    return {
        "source": "kress91_liquid_calibration_floor",
        "solidus_T_C": 1200.0,
        "liquidus_T_C": 1200.1,
        "path": ((1200.0, 0.0), (1200.1, 1.0)),
        "gate_provider_refusal": {
            "qualification": qualification,
            "reason": "silicate_window",
        },
    }


def test_out_of_domain_kress_floor_does_not_authorize_fe_redox_liquid():
    current_identity = {
        "silica_verdict": "refused",
        "projection_threshold_verdict": "refused",
        "certified_band": None,
        "refusal_reason": "silica_domain",
    }
    composition = {"SiO2": 0.0, "FeO": 1.0}
    simulator = SimpleNamespace(
        _freeze_gate_current_magemin_domain_identity=current_identity,
        _current_melt_redox_fO2_log=lambda: -8.5,
        melt=SimpleNamespace(composition_wt_pct=lambda: composition),
    )
    curve = _kress_floor_curve("out_of_domain_kress91_floor_prediction")
    simulator._resolved_melt_redox_gate_authority = lambda _authority: curve
    is_liquid = PyrolysisSimulator._fe_redox_respeciation_has_liquid_authority(
        simulator,
        1400.0 + 273.15,
        gate_authority=curve,
    )
    diagnostic = simulator._last_melt_regime_diagnostic

    assert not is_liquid
    assert diagnostic["status"] == "liquidus_unavailable_domain_refusal"
    assert diagnostic["reason"] == "silicate_window"
    notice = diagnostic["liquidus_authority_notice"]
    assert notice["type"] == "no_admissible_liquidus_authority"
    assert notice["status"] == "action_withheld"
    assert notice["reason"] == "no_admissible_liquidus_authority"
    assert notice["held_curve_rejection"] == "no_matching_held_curve"
    assert notice["kress_floor_rejection"] == "out_of_domain"
    assert notice["current_magemin_identity"] == current_identity
    assert notice["held_magemin_identity"] is None
    assert notice["current_redox_state_identity"]["kind"] == "absolute"
    assert notice["current_redox_state_identity"]["log_fO2"] == -8.5
    assert notice["composition_wt_pct"] == composition

    # d-496's no-authority action is specific to Fe respeciation. Other
    # melt-redox actions retain the Kress floor behavior above its threshold.
    is_liquid, _diagnostic = _redox_liquid_predicate(
        _kress_floor_curve("out_of_domain_kress91_floor_prediction"),
        fe_respeciation=False,
    )
    assert is_liquid

    first_call_floor = _MeltRedoxLiquidusFloorFallback(
        source="none:liquidus_unavailable",
        reason="first-call liquidus provider unavailable",
        liquidus_status="unavailable",
    )
    is_liquid, _diagnostic = _redox_liquid_predicate(first_call_floor)
    assert is_liquid
