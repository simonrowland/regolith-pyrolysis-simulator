"""Pressure projection cost and parity with raw catalog evaluation."""

from unittest.mock import patch

from simulator.chemistry import ellingham_graph
from simulator.chemistry.melt_activity import predict_oxide_activity_vapour
from simulator.vapour_rail import catalog


def _prediction(evaluations, composition):
    samples = []

    def balance(parents, model):
        for i in range(evaluations):
            samples.append(model(1e-5 / (i + 1)))
        return 1e-5

    result = predict_oxide_activity_vapour(
        "Mg", composition, 2300, None if evaluations else 1e-5,
        original_reason="silicate_window",
        certified_band_wt_pct=(45, 80),
        oxygen_balance=balance,
    )
    assert result.pressure_Pa > 0
    assert len(samples) == evaluations
    return result, samples


def test_projection_digest_count():
    melt = dict(MgO=20, CaO=20, Al2O3=20, SiO2=40)
    _prediction(0, melt)  # Warm the shared catalog.
    counts = []
    for evaluations, composition in ((2, {"MgO": 100}), (2, melt), (20, melt)):
        with patch.object(catalog, "_content_digest", wraps=catalog._content_digest) as digest:
            _prediction(evaluations, composition)
            counts.append(digest.call_count)
        assert counts[-1] == counts[0], counts


def test_projection_matches_raw_pressures():
    melt = dict(MgO=20, CaO=20, Al2O3=20, SiO2=40)
    raw = ellingham_graph._load_default_vapor_pressure_data()
    effective = ellingham_graph.effective_equilibrium_pressure_Pa

    def raw_pressure(*args, **kwargs):
        kwargs["vapor_pressure_data"] = raw
        return effective(*args, **kwargs)

    for evaluations in (0, 1):
        with patch.object(ellingham_graph, "effective_equilibrium_pressure_Pa", raw_pressure):
            expected = _prediction(evaluations, melt)
        assert _prediction(evaluations, melt) == expected
        if evaluations:
            assert {"Mg", "Ca", "Al", "SiO"} <= expected[1][0].keys()
