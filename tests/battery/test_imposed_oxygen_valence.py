"""Imposed-oxygen valence in iron-free melts."""

from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

from simulator.battery import score
from tests.battery.factories import migrate_one_extract


@pytest.mark.parametrize(
    "source, element",
    [
        ("berry-2006-chromium-composition", "Cr"),
        ("berry-oneill-2004-chromium-xanes", "Cr"),
        ("gca-366-210-berry-2024", "Ti"),
        ("tranell-2000-silica-activity-titanium", "Ti"),
        ("schreiber-haskin-1976-plsc7-chromium-in-basalts", "Cr"),
    ],
)
def test_imposed_oxygen_without_iron(source, element):
    pytest.importorskip("openimcc")
    root = Path(__file__).resolve().parents[2]
    migration = migrate_one_extract(root, root / "data/literature/extracts" / f"{source}.yaml")
    migration.finalize()
    row = next(
        o for o in migration.result.observations.values()
        if score.quantity_token(o.identity) is score.Quantity.VALENCE_RATIO
        and o.identity.species.formula == element
        and score._openimcc_candidate_valence_fields(o.identity) is not None
    )
    prediction = score.predict_with_engine(
        score.Engine.OPENIMCC, row, experiment=migration.result.experiments[row.experiment_id],
    )
    assert prediction.value is not None, prediction.refusal_detail
    assert prediction.value > 0
    assert prediction.authority is not score.Authority.CERTIFIED
    reasons = " ".join(n.reason for n in prediction.notices)
    assert "quench" in reasons and "1%" in reasons


def _assert_added_oxide(row, candidate, oxide, expected):
    assert oxide not in dict(row.identity.composition.value.components)
    composition = candidate.identity.composition.value
    assert candidate.engine.requested_composition == candidate.identity.composition
    assert composition.amount_basis is score.AmountBasis.MASS_PERCENT
    assert float(dict(composition.components)[oxide]) == pytest.approx(expected, abs=1e-5)


def test_nominal_titanium_uses_only_resolved_gas_couples():
    pytest.importorskip("openimcc")
    context = score.load_score_context(sources=("johnston-1965",))
    rows = [
        o for o in context.observations.values()
        if "johnston_1965_t1_ti_" in o.observation_id and o.observation_id.endswith("::valence_ratio")
    ]
    assert len(rows) == 7
    for row in rows:
        prediction = score.predict_with_engine(
            score.Engine.OPENIMCC, row, experiment=context.experiments[row.experiment_id],
        )
        if "_r01::" in row.observation_id:
            _, candidate = score.compile_residual(row, score.Engine.OPENIMCC, context=context)
            _assert_added_oxide(row, candidate, "TiO2", 2.5027158585)
        if "_r03::" in row.observation_id:
            assert prediction.refusal_detail["input"] == "printed_fO2"
            continue
        assert prediction.value is not None, prediction.refusal_detail
        assert 0 < prediction.value < 1
        reasons = " ".join(n.reason for n in prediction.notices)
        assert "Nominal total Ti" in reasons
        assert "gas_couple" in reasons or "log10_fo2_c_co_bar" in reasons


@pytest.fixture(scope="module")
def valence_context():
    pytest.importorskip("openimcc")
    return score.load_score_context(sources=("berry-oneill-2004", "gca-366-210", "tranell-2000"))


@pytest.mark.engine_cache_off
@pytest.mark.parametrize(
    "token, temperature, oxygen_bar, inventory, ratio, anchor",
    [
        (
            "berry_2004_table3_ad_en_r01::", 1673.15, 10**-0.68,
            {"Si": 0.90874291, "Al": 0.18242434, "Mg": 0.52848353, "Ca": 0.26392282,
             "Cr": 0.006579415, "O": 2.89339779},
            0.0226234, "Berry & O’Neill (2004)",
        ),
        (
            "tranell_2000_table_ii_ti3_ti4_ratio::T=1873:row=slag-10:", 1873, 1.01325e-12,
            {"Ca": 0.69547230, "Si": 0.64910208, "Ti": 0.27546485, "O": 2.54460614},
            0.07819, None,
        ),
    ],
)
def test_imposed_request_and_membership(
    valence_context, monkeypatch, token, temperature, oxygen_bar, inventory, ratio, anchor,
):
    import math
    import openimcc

    evaluate = openimcc.evaluate_redox
    requests = []

    def capture(amounts, t, mode, **kwargs):
        requests.append((amounts, t, mode, math.exp(kwargs["lambda_imposed"])))
        return evaluate(amounts, t, mode, **kwargs)

    monkeypatch.setattr(openimcc, "evaluate_redox", capture)
    row, = (o for key, o in valence_context.observations.items() if token in key)
    engine = score.Engine.OPENIMCC
    residual, candidate = score.compile_residual(row, engine, context=valence_context)
    assert residual.numeric is not None, residual.refusal
    (amounts, t, mode, pressure), = requests
    assert amounts == pytest.approx(inventory)
    assert (t, mode) == (temperature, "imposed")
    assert pressure == pytest.approx(oxygen_bar, abs=0, rel=1e-9)
    assert float(candidate.value.point) == pytest.approx(ratio, rel=5e-5)
    if "Cr" in inventory:
        assert candidate.engine.version == "openimcc-redox-v6@1.8.0"
        _assert_added_oxide(row, candidate, "Cr2O3", 0.5)
        assert "Berry et al. (2006)" in candidate.engine.coefficient_sources
        role = "Simulator default"
    else:
        assert candidate.engine.version == "openimcc-redox-cr-ti-candidate-v4@1.9.0-cr-ti-candidate"
        role = "Opt-in"
    assert any(n.reason.startswith(f"{role} {candidate.engine.version}.")
               for n in residual.notices if n.kind is score.NoticeKind.OUT_OF_CERTIFIED_BAND)
    assert candidate.authority is score.Authority.EXTRAPOLATED
    trace = "mol% within 1%" if anchor else "mol% exceeds 1%"
    assert any(n.kind is score.NoticeKind.OUT_OF_CERTIFIED_BAND and trace in n.reason
               for n in residual.notices)
    assert not any(n.kind is score.NoticeKind.APPROXIMATE_PRESSURE for n in residual.notices)
    payload = score.residual_to_plain(residual, candidate)
    assert not score._headline_payload_admits(payload, tier="measured")
    assert not score._measured_residuals([residual], valence_context)
    assert (residual.source_relation is score.SourceRelation.TRAINING) == bool(anchor)
    stream = score._ScorePayloadAccumulator(valence_context, [engine])
    stream.add(payload)
    for records in (
        stream.headline_records(),
        score.headline_records([residual], context=valence_context, engines=[engine]),
    ):
        redox, = (r for r in records if r["tier"] == score.ALL_NUMERIC_TIER
                  and r["rail"] == score.Rail.REDOX.value)
        assert redox["n"] == (0 if anchor else 1)
        assert redox["n_certified"] == 0
    if anchor:
        assert not residual.score_eligible
        diagnostics = score.measured_engine_rail_records(
            [payload], context=valence_context, engines=[engine],
        )
        fit, = (r for r in diagnostics if r.get("population") == "calibration_source_overlap_fit_fidelity")
        assert anchor in fit["calibration_source_citation"]
        assert "2024" not in fit["calibration_source_citation"]


@pytest.mark.parametrize("extra", [(), ("reference_measured_evidence",)])
def test_zero_titanium_anchor_has_no_fit_residual(valence_context, extra):
    row, = (o for key, o in valence_context.observations.items()
            if "berry_2024_AD_table2_fit_quoted::T=1673.15:row=1:" in key)
    engine = score.Engine.OPENIMCC
    residual, candidate = score.compile_residual(row, engine, context=valence_context)
    assert residual.source_relation is score.SourceRelation.TRAINING
    assert residual.numeric is None
    plain = score.residual_to_plain(residual, candidate)
    rows = [{**plain, "exclusions": sorted({*(plain.get("exclusions") or ()), *extra})}]
    live = score._ScorePayloadAccumulator.from_rows(rows, context=valence_context, engines=[engine])
    replay = score._render_score_report_from_public_payloads(
        rows, engines=[engine], hostname=valence_context.hostname,
        incomplete=Counter(),
        observations=valence_context.observations, origins=valence_context.origins,
    )
    assert live.fit_count == live.diagnostic_count == 0
    assert "fit-fidelity residual" not in replay
    assert f"Diagnostic residuals in this file: {live.diagnostic_count}." in replay


def test_titanium_anchor_and_assigned_pressure(valence_context):
    for token, anchor in (
        ("berry_2024_AD_En_table2_fit_quoted::T=1673.15:row=10:", True),
        ("tranell_2000_table_iv_ti3_ti4_ratio::T=1873:row=slag-10:", False),
    ):
        row, = (o for key, o in valence_context.observations.items() if token in key)
        residual, candidate = score.compile_residual(row, score.Engine.OPENIMCC, context=valence_context)
        assert residual.numeric is not None, residual.refusal
        assert "Berry et al. (2024)" in candidate.engine.coefficient_sources
        assert "Berry et al. (2006)" not in candidate.engine.coefficient_sources
        assert score.counts_for_accuracy(residual) != anchor
        assert any(n.kind is score.NoticeKind.APPROXIMATE_PRESSURE for n in residual.notices) != anchor


def test_extrapolated_authority_alone_blocks_certified_membership(valence_context):
    row, = (o for key, o in valence_context.observations.items()
            if "tranell_2000_table_ii_ti3_ti4_ratio::T=1873:row=slag-10:" in key)
    engine = score.Engine.OPENIMCC
    residual, candidate = score.compile_residual(row, engine, context=valence_context)
    band = next(n for n in residual.notices if n.origin == "openimcc.evaluate_redox"
                and n.authority is score.Authority.EXTRAPOLATED)
    # Isolate authority from the separate out-of-band stratum.
    clean = replace(residual, notices=())
    assert not score._measured_residuals([clean], valence_context)
    payload = score.residual_to_plain(clean, candidate)
    assert "candidate_authority" not in payload
    assert not score._headline_payload_admits(payload, tier="measured")
    assert not score._headline_payload_admits(score.residual_to_plain(clean), tier="measured")
    # An extrapolated input notice does not make the prediction extrapolated.
    caveat = (replace(band, kind=score.NoticeKind.ENGINE_MODEL_CAVEAT),)
    bridge = score.Authority.BRIDGE
    typed = replace(clean, notices=caveat, candidate_authority=bridge)
    assert score._measured_residuals([typed], valence_context)
    assert score._headline_payload_admits(
        score.residual_to_plain(typed, replace(candidate, authority=bridge)), tier="measured"
    )
    # A refusal that keeps its candidate keeps the candidate's authority.
    refused, kept = score._refused_residual(
        row, engine, score.Quantity.VALENCE_RATIO, residual.rail, "refused-valence",
        score.RefusalReason.METRIC_DOMAIN, {"reason": "test"}, residual.execution, (),
        check_refs=(), candidate=candidate,
    )
    assert score._extrapolated_prediction(refused)
    assert score._extrapolated_prediction(score.residual_to_plain(refused))
    assert score._extrapolated_prediction(score.residual_to_plain(refused, kept))
    stream = score._ScorePayloadAccumulator(valence_context, [engine])
    stream.add(payload)
    fact, = (r for r in stream.headline_records()
             if r["tier"] == score.ALL_NUMERIC_TIER and r["rail"] == score.Rail.REDOX.value)
    assert fact["n"] == 1 and fact["n_certified"] == 0
