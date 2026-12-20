"""Pin the one apparatus scoring decision.

A published sub-threshold Kn, a measured p/d failure, a missing
calibration, and a stated high or straddling background are flags.
Invalid geometry stays a refusal.
"""

from simulator.battery.score import GateCheck, _missing_apparatus_fact
from tests.battery.factories import kems_experiment


def _fact(check: GateCheck, experiment, **kwargs):
    return _missing_apparatus_fact(
        check,
        experiment=experiment,
        allow_calibration=kwargs.get("allow_calibration", False),
        allow_missing_geometry=kwargs.get("allow_missing_geometry", False),
        allow_unknown_method=kwargs.get("allow_unknown_method", False),
    )


def test_apparatus_classifier_flags_published_and_unpublished_kn() -> None:
    experiment = kems_experiment()
    unpublished = GateCheck(
        "orifice_knudsen",
        False,
        {"reason": "orifice Knudsen number not published"},
    )
    explicitly_low = GateCheck(
        "orifice_knudsen",
        False,
        {"knudsen_number_orifice": "0.5", "threshold": "10"},
    )

    assert _fact(unpublished, experiment) == "orifice_knudsen"
    assert _fact(explicitly_low, experiment) == "orifice_knudsen"


def test_apparatus_classifier_flags_measured_pressure_to_diameter() -> None:
    experiment = kems_experiment()
    check = GateCheck(
        "orifice_pressure_to_diameter",
        False,
        {"pressure_limit_Pa": "0.30"},
    )
    assert _fact(check, experiment) == "orifice_pressure_to_diameter"


def test_apparatus_classifier_flags_stated_background_once() -> None:
    experiment = kems_experiment()
    detail = {"lower_bound_Pa": "1", "upper_bound_Pa": "1", "threshold_Pa": "0.01"}
    for name in ("background_pressure", "background_pressure_stated"):
        assert (
            _fact(GateCheck(name, False, detail), experiment) == "background_pressure"
        )


def test_apparatus_classifier_refuses_invalid_geometry() -> None:
    experiment = kems_experiment()
    check = GateCheck(
        "geometry_determinants",
        False,
        {"invalid": ["orifice_area_m2"], "missing": []},
    )
    assert _fact(check, experiment, allow_missing_geometry=True) is None


def test_apparatus_classifier_flags_missing_calibration_for_every_quantity() -> None:
    missing_standard = kems_experiment(calibrated=False)
    recorded_standard = kems_experiment(calibrated=True)
    check = GateCheck(
        "kems_calibration",
        False,
        {"missing": ["calibration"]},
    )
    assert _fact(check, missing_standard) == "calibration_not_grounded"
    assert _fact(check, recorded_standard) is None
