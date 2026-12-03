"""Pin the existing distinction before moving apparatus-gate ownership."""

from simulator.battery.score import GateCheck, _missing_apparatus_fact
from tests.battery.factories import kems_experiment


def test_apparatus_classifier_accepts_unpublished_kn_but_rejects_low_kn() -> None:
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

    assert (
        _missing_apparatus_fact(
            unpublished,
            experiment=experiment,
            allow_calibration=False,
            allow_unknown_method=False,
        )
        == "orifice_knudsen"
    )
    assert (
        _missing_apparatus_fact(
            explicitly_low,
            experiment=experiment,
            allow_calibration=False,
            allow_unknown_method=False,
        )
        is None
    )
