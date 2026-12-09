from types import SimpleNamespace

from simulator.core import PyrolysisSimulator


def _redox_liquid_predicate(curve):
    simulator = SimpleNamespace(
        _resolved_melt_redox_gate_authority=lambda _authority: curve,
    )
    result = PyrolysisSimulator._melt_redox_temperature_shift_is_liquid(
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
    is_liquid, diagnostic = _redox_liquid_predicate(
        _kress_floor_curve("out_of_domain_kress91_floor_prediction")
    )

    assert not is_liquid
    assert diagnostic["status"] == "liquidus_unavailable_domain_refusal"
    assert diagnostic["reason"] == "silicate_window"

    is_liquid, _diagnostic = _redox_liquid_predicate(
        _kress_floor_curve("first_call_kress91_floor_prediction")
    )
    assert is_liquid
