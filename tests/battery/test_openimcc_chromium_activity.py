"""Chromium activities on OpenIMCC's parent liquid basis."""

import pytest

from simulator.battery.enums import NoticeKind
from simulator.battery.score import _openimcc_chromium_activity


def test_split_uses_total_chromium_and_returns_parent_activity_once(monkeypatch):
    trace = pytest.importorskip("openimcc.trace_components")

    def resolve(oxide, x, composition, temperature, *, fO2_bar):
        assert oxide == "Cr2O3"
        assert composition == {"SiO2": 98, "Cr2O3": 2}
        assert x == 0.02
        assert (temperature, fO2_bar) == (1873, 1e-10)
        return trace.TraceActivityEstimate(
            oxide, 0.04, x, "depends_associate_activity",
            dependency_axes=("redox_composition_model",),
        )

    monkeypatch.setattr(trace, "resolve_trace_activity", resolve)
    value, notice = _openimcc_chromium_activity(
        {"SiO2": 98, "Cr2O3": 2}, 1873, 1e-10, 0.7,
    )
    assert value == 0.04
    assert "Cr(II)/Cr(III) split" in notice.reason
    assert "redox_composition_model" in notice.reason


def test_missing_oxygen_keeps_flagged_bulk_activity():
    value, notice = _openimcc_chromium_activity(
        {"SiO2": 99, "Cr2O3": 1}, 1873, None, 0.7,
    )
    assert value == 0.7
    assert notice.kind is NoticeKind.FALLBACK
    assert "no oxygen pressure" in notice.reason


def test_iron_bearing_keeps_closed_cell_activity():
    assert _openimcc_chromium_activity(
        {"SiO2": 90, "FeO": 9, "Cr2O3": 1}, 1873, 1e-10, 0.3,
    ) == (0.3, None)


@pytest.mark.parametrize("raises", [False, True])
def test_refused_split_keeps_flagged_bulk_activity(monkeypatch, raises):
    trace = pytest.importorskip("openimcc.trace_components")

    def refuse(oxide, x, *args, **kwargs):
        if raises:
            raise trace.ImccRefusal("redox refused")
        return trace.TraceActivityEstimate(oxide, 0.6, x, "published_gamma_x_assumption")

    monkeypatch.setattr(trace, "resolve_trace_activity", refuse)
    value, notice = _openimcc_chromium_activity(
        {"SiO2": 99, "Cr2O3": 1}, 1873, 1e-10, 0.7,
    )
    assert value == 0.7
    assert notice.kind is NoticeKind.FALLBACK
    assert ("redox refused" if raises else "published_gamma_x_assumption") in notice.reason


@pytest.mark.parametrize("chromium", [
    (("CrO", "0.04"),),
    (("CrO", "0.02"), ("Cr2O3", "0.01")),
])
def test_chromium_request_counts_each_cr_atom_once(chromium):
    pytest.importorskip("openimcc")
    from tests.battery.test_melt_activity_requirements import _case, _composition, _melt

    experiment, bench, observation = _case(
        composition=_composition(("SiO2", "0.98"), *chromium),
        formula="Cr2O3",
    )
    request = next(
        item for item in _melt(experiment, bench, observation)
        if item.readiness.engine == "openimcc"
    )
    moles = request.payload["composition_mol"]
    assert "CrO" not in moles
    # Four Cr atoms per 98 Si atoms give two Cr2O3 per 98 SiO2.
    assert moles["Cr2O3"] / moles["SiO2"] == pytest.approx(2 / 98)


def test_liquid_chromium_activity_reaches_imposed_split():
    pytest.importorskip("openimcc")
    from simulator.battery import score
    from simulator.battery.enums import Engine

    context = score.load_score_context(sources=("pretorius-muan-1992",))
    row = next(o for key, o in context.observations.items() if "tii_r02_cro1_5_activity" in key)
    comparison = score.fusion_comparison_reference(row, engine=Engine.OPENIMCC)
    assert comparison.value.point == row.value.point ** 2
    residual, _ = score.compile_residual(row, Engine.OPENIMCC, context=context)
    assert residual.numeric is not None, residual.refusal
    assert any("Cr(II)/Cr(III) split at" in n.reason for n in residual.notices)
