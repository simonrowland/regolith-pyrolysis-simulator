"""Chromium activities on OpenIMCC's parent liquid basis."""

import pytest

from simulator.battery.enums import NoticeKind


@pytest.mark.parametrize("details, kind", [
    ({}, NoticeKind.ENGINE_MODEL_CAVEAT),
    ({"violated_axes": ("temperature_K",)}, NoticeKind.OUT_OF_GAMMA_DOMAIN),
    ({"violated_axes": ("redox_chemistry",)}, NoticeKind.OUT_OF_GAMMA_DOMAIN),
])
def test_split_uses_total_chromium_and_returns_parent_activity_once(monkeypatch, details, kind):
    from simulator.battery.score import _openimcc_chromium_activity

    trace = pytest.importorskip("openimcc.trace_components")

    def resolve(oxide, x, composition, temperature, *, fO2_bar):
        assert oxide == "Cr2O3"
        assert composition == {"SiO2": 98, "Cr2O3": 2}
        assert x == 0.02
        assert (temperature, fO2_bar) == (1873, 1e-10)
        return trace.TraceActivityEstimate(
            oxide, 0.04, x, "depends_associate_activity",
            dependency_axes=("redox_composition_model",), **details,
        )

    monkeypatch.setattr(trace, "resolve_trace_activity", resolve)
    value, notice = _openimcc_chromium_activity(
        {"SiO2": 98, "Cr2O3": 2}, 1873, 1e-10, 0.7,
    )
    assert value == 0.04
    assert notice.kind is kind
    assert "Cr(II)/Cr(III) split" in notice.reason
    assert "redox_composition_model" in notice.reason


def test_package_marks_an_extrapolated_redox_row_by_its_typed_axis():
    """The scorer relies on this axis; the reference text only explains it."""
    trace = pytest.importorskip("openimcc.trace_components")

    estimate = trace.resolve_trace_activity(
        "Cr2O3", 0.005, {"CaO": 40.0, "SiO2": 59.5, "Cr2O3": 0.5}, 2600.0,
        fO2_bar=1e-8,
    )
    assert "rows extrapolated" in (estimate.reference or "")
    assert "temperature_K" in estimate.violated_axes


def test_missing_oxygen_keeps_flagged_bulk_activity():
    from simulator.battery.score import _openimcc_chromium_activity

    value, notice = _openimcc_chromium_activity(
        {"SiO2": 99, "Cr2O3": 1}, 1873, None, 0.7,
    )
    assert value == 0.7
    assert notice.kind is NoticeKind.FALLBACK
    assert "no oxygen pressure" in notice.reason
    assert notice.source and notice.destination


def test_iron_bearing_keeps_closed_cell_activity():
    from simulator.battery.score import _openimcc_chromium_activity

    assert _openimcc_chromium_activity(
        {"SiO2": 90, "FeO": 9, "Cr2O3": 1}, 1873, 1e-10, 0.3,
    ) == (0.3, None)


@pytest.mark.parametrize("raises", [False, True])
def test_refused_split_keeps_flagged_bulk_activity(monkeypatch, raises):
    from simulator.battery.score import _openimcc_chromium_activity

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
    assert request.payload is not None, request.readiness.gaps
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
    residual, candidate = score.compile_residual(row, Engine.OPENIMCC, context=context)
    assert residual.numeric is not None, residual.refusal
    assert any(
        n.kind is NoticeKind.OUT_OF_GAMMA_DOMAIN and "Cr(II)/Cr(III) split at" in n.reason
        for n in residual.notices
    )
    assert any(
        n.kind is NoticeKind.OUT_OF_GAMMA_DOMAIN and "trace-bias class envelope" in n.reason
        for n in residual.notices
    )
    assert not score._headline_payload_admits(
        score.residual_to_plain(residual, candidate), tier="measured",
    )


def test_bulk_chromium_activity_is_numeric_but_uncertified():
    pytest.importorskip("openimcc")
    from simulator.battery import score
    from simulator.battery.enums import Engine

    context = score.load_score_context(sources=("di-donato-granati-2000",))
    row = next(o for key, o in context.observations.items() if "t5_slag3_r6" in key)
    residual, candidate = score.compile_residual(row, Engine.OPENIMCC, context=context)
    assert residual.numeric is not None, residual.refusal
    assert score.FLAGGED_STRATUM_STATED_DEFAULT_ACTIVITY_MODEL in score.flagged_strata(residual.notices)
    assert not score._headline_payload_admits(
        score.residual_to_plain(residual, candidate), tier="measured",
    )


def test_wang_solid_chromia_takes_one_fusion_shift():
    pytest.importorskip("openimcc")
    from decimal import Decimal
    from simulator.battery import score
    from simulator.battery.enums import Engine

    context = score.load_score_context(sources=("wang-2009-cr-slag-kems-original",))
    row = next(o for key, o in context.observations.items()
               if "table5_cr2o3_sample_01" in key and "T=1950" in key)
    comparison = score.fusion_comparison_reference(row, engine=Engine.OPENIMCC)
    temperature = Decimal(1950)
    fusion = score.janaf_owner.janaf_fusion_energy("Cr2O3", temperature)
    assert comparison.value.point == score._liquid_activity_from_solid(
        row.value.point, fusion.delta_g_fus_kJ_per_mol * 1000, temperature,
    )
