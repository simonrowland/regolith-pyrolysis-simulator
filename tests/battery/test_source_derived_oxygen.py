"""Shared oxygen conditions and independent constraints in the published tables."""

from dataclasses import replace
from decimal import Decimal
import json
import math
import sqlite3

import pytest

from simulator.battery import score
from simulator.battery.enums import Authority, Engine
from simulator.battery.fo2_ladder import resolve_row_fo2
from simulator.battery.generators.bench import activity_request_for_engine


@pytest.fixture(scope="module")
def context():
    return score.load_score_context(sources=("xiao-2002", "terashima-2026", "sutton-2005"))


def _rows(context, token):
    return [o for key, o in context.observations.items() if token in key]


def test_chromium_activities_share_one_voltage(context):
    predictions = {}
    for column in ("c11", "c10"):
        row, = _rows(context, "p004_t01_r03_" + column)
        comparison = score.fusion_comparison_reference(row, engine=Engine.OPENIMCC)
        request = activity_request_for_engine(
            context.experiments[row.experiment_id], comparison, "openimcc",
        )
        # Table I CSC1, Eq. 11 inverted with Eq. 6, atm to bar.
        assert request.payload is not None, request.readiness.gaps
        assert request.payload["fO2_bar"] == pytest.approx(1.66971531834e-13, abs=1e-24)
        residual, candidate = score.compile_residual(row, Engine.OPENIMCC, context=context)
        assert residual.numeric is not None, residual.refusal
        predictions[column] = float(candidate.value.point)
        assert candidate.authority is not Authority.CERTIFIED
        reasons = " ".join(n.reason for n in residual.notices)
        assert "same cell voltage" in reasons and "1938" in reasons
        assert ("same_constraint" in residual.exclusions) == (column == "c10")
        payload = score.residual_to_plain(residual, candidate)
        assert not score._headline_payload_admits(payload, tier="measured")
        counted = score._all_numeric_fact(
            payload, engine="openimcc", observation=row, certified=False,
        )
        assert (counted is None) == (column == "c10")

    # CSC1. Convert the liquid dimer back to one solid CrO1.5 before
    # applying the ratio of the two published equilibrium constants.
    fusion = score.janaf_owner.janaf_fusion_energy("Cr2O3", Decimal(1873))
    shift = math.exp(float(fusion.delta_g_fus_kJ_per_mol) * 1000 / (8.31441 * 1873))
    solid = math.sqrt(predictions["c11"] * shift)
    dg = (-554540 + 123.54 * 1873) - (-333898 + 63.74 * 1873)
    expected = solid * math.exp(dg / (8.314 * 1873)) / (1.66971531834e-8 / 101325) ** 0.25
    assert predictions["c10"] == pytest.approx(expected)


def test_titrated_fraction_uses_total_chromium(context):
    row, = _rows(context, "p004_t01_r03_c06")
    residual, candidate = score.compile_residual(row, Engine.OPENIMCC, context=context)
    assert residual.numeric is not None, residual.refusal
    assert "same_constraint" not in residual.exclusions
    assert any("disproportionation" in n.reason for n in residual.notices)
    assert 0 < candidate.value.point < 1
    assert candidate.authority is not Authority.CERTIFIED
    # Swap the two measured inventories while preserving total Cr.
    state = row.identity.composition
    components = dict(state.value.components)
    components["CrO"], components["CrO1.5"] = components["CrO1.5"], components["CrO"]
    changed = replace(state, value=replace(state.value, components=tuple(components.items())))
    other = replace(row, identity=replace(row.identity, composition=changed))
    prediction = score.predict_with_engine(
        Engine.OPENIMCC, other, experiment=context.experiments[row.experiment_id],
    )
    assert prediction.value == candidate.value.point
    assert float(candidate.identity.fO2_Pa.value) == pytest.approx(1.66971531834e-8, abs=1e-19)


def test_only_pressure_unit_inferred(context):
    rows = [o for o in _rows(context, "terashima_2026_sro_t04_") if "_r09_" not in o.observation_id]
    assert len(rows) == 21
    for row in rows:
        resolved = resolve_row_fo2(context.experiments[row.experiment_id], None, row)
        assert resolved is not None and resolved.tier == 1
        assert "100 mL/min" in row.point_conditions["gas_mix"].locator.note
        if "_r02_" in row.observation_id:
            assert 10**resolved.log10_fO2_bar == pytest.approx(9.06e-18 * 1.01325, abs=1e-28)


def test_natural_v_oxybarometer_cannot_test_its_input(context):
    rows = _rows(context, "sutton_2005_table3_natural")
    assert len(rows) == 10
    for row in rows:
        residual, _ = score.compile_residual(row, Engine.INTERNAL_ANALYTICAL, context=context)
        assert residual.numeric is None
        assert residual.refusal.detail["reason"] == "oxygen_inferred_from_predicted_quantity"


def test_dependent_activities_are_diagnostics_only(context, tmp_path):
    from scripts import battery_hero_plot as hero, battery_residuals_report as reports
    from scripts.source_battery_report import _score_rows
    from simulator.battery.compilation_tier import compilation_tier_census
    from simulator.battery.leaderboard import leaderboard
    from simulator.battery.reality_panel import reality_panel_report_payloads

    control, = _rows(context, "p004_t01_r03_c11")
    dependent = [
        row for row in _rows(context, "p004_t01_") if "_c10::" in row.observation_id
    ]
    assert len(dependent) == 48
    engines = (Engine.OPENIMCC,)
    pairs = [
        score.compile_residual(row, engines[0], context=context)
        for row in [control, *dependent]
    ]
    assert all(residual.numeric is not None for residual, _ in pairs)
    base = tmp_path / "control.jsonl"

    def totals(selected, path):
        residuals = [r for r, _ in selected]
        rows = [score.residual_to_plain(*pair) for pair in selected]
        path.write_text(
            '{"kind":"battery_store_stamp"}\n'
            + "".join(json.dumps(row) + "\n" for row in rows)
        )
        observations = {r.reference: context.observations[r.reference] for r in residuals}
        subset = replace(context, observations=observations)
        aggregate = score._ScorePayloadAccumulator.from_rows(rows, context=subset, engines=engines)
        with sqlite3.connect(":memory:") as db:
            hero._collection_row_database(path, db, bin_width_K=100)
            collection = db.execute("SELECT * FROM collection_rows").fetchall()
        return {
            "candidates": score.candidate_rail_census(subset),
            "compilation": compilation_tier_census(
                subset, engines=(Engine.INTERNAL_ANALYTICAL,),
            )["measured_candidates_by_rail"],
            "admission": score.admission_census(residuals, context=subset),
            "eligibility": score.eligibility_failure_census(
                rows, conjunct_names=score.SCORE_ELIGIBLE_CONJUNCTS,
                observations=observations, engine_for_row=score._engine_from_payload,
            ),
            "measured": score.measured_engine_rail_records(rows, context=subset, engines=engines),
            "headline": score.headline_records(residuals, context=subset, engines=engines),
            "payload": score.headline_payload_records(rows, engines=engines, observations=observations),
            "flagged": score.flagged_stratum_rows(residuals, engines=engines),
            "flagged_payload": score.flagged_stratum_payloads(rows, engines),
            "stream": (aggregate.count, aggregate.flagged_records(), aggregate.summary_payload(None)),
            "notices": score.notice_backlog(residuals),
            "source": _score_rows(residuals),
            "hero": hero._hero_metric_records(rows),
            "deck": score._battery_hero_deck_records(rows, observations=observations),
            "plot": hero.read_scores(path, scratch_dir=tmp_path).summaries,
            "collection": collection,
            "funnel": reports.funnel_report(path),
            "band": reports.band_report(path, t_min=Decimal(1800), t_max=Decimal(1900)),
            "diff": reports.rowdiff_report(base, path),
            "leaderboard": leaderboard(rows, feedstock="all", catalog=observations),
            "panel": reality_panel_report_payloads(rows, observations=observations, engines=engines),
        }

    expected = totals(pairs[:1], base)
    assert expected["stream"][0] == 1 and expected["flagged"]
    full = tmp_path / "all.jsonl"
    actual = totals(pairs, full)
    assert len(list(score._iter_residuals_jsonl(full))) == 49
    for name, result in expected.items():
        assert actual[name] == result, name
