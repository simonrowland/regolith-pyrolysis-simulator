"""Shared oxygen conditions and independent constraints in the published tables."""

from collections import Counter
from dataclasses import replace
from decimal import Decimal
import gzip
import json
import math
import sqlite3
from types import SimpleNamespace

import pytest

from simulator.battery import score
from simulator.battery.enums import Authority, Engine
from simulator.battery.fo2_ladder import resolve_row_fo2
from simulator.battery.generators.bench import activity_request_for_engine


@pytest.fixture(scope="module")
def context():
    return score.load_score_context(sources=("xiao-2002", "terashima-2026", "sutton-2005", "berry-oneill-2004"))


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


@pytest.fixture(scope="module")
def activity_pairs(context):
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
    return pairs


def test_accuracy_outputs_exclude_dependent_and_calibration_rows(
    context, activity_pairs, tmp_path, monkeypatch, capsys,
):
    from scripts import battery_score as cli
    from scripts import battery_hero_plot as hero, battery_residuals_report as reports
    from scripts.source_battery_report import _score_rows
    from simulator.battery.compilation_tier import compilation_tier_census
    from simulator.battery.leaderboard import leaderboard
    from simulator.battery.reality_panel import reality_panel_report_payloads

    engines = (Engine.OPENIMCC,)
    pairs = activity_pairs
    base = tmp_path / "control.jsonl"
    stamp = score.derive_store_stamp(score.REPO_ROOT)

    (tmp_path / "data" / "battery").mkdir(parents=True)
    monkeypatch.setattr(cli, "_write_compilation_comparisons_jsonl", lambda context, path, **kw: path.touch())
    monkeypatch.setattr(cli, "subprocess", SimpleNamespace(run=lambda *a, **kw: SimpleNamespace(stdout="test")))

    def fallback_count(path, subset):
        def emit(context, output, **kwargs):
            output.with_name(output.name + ".partial").write_bytes(path.read_bytes())
            return len(subset.observations), score._ResidualReportMetadata({}, {}, {})

        monkeypatch.setattr(cli, "_score_store_to_jsonl", emit)
        assert cli._run_measured_headline(tmp_path, engines, subset) == 0
        return int(capsys.readouterr().out.split(" independent=")[1].split()[0])

    def markdown_census(report):
        table = report.split("| rail | engine | numeric events |")[1].split("###")[0]
        return [line.split("|")[1:6] for line in table.splitlines() if "| openimcc |" in line]

    def totals(selected, path):
        residuals = [r for r, _ in selected]
        rows = [score.residual_to_plain(*pair) for pair in selected]
        path.write_text(
            '{"kind":"battery_store_stamp","residual_format":2}\n'
            + "".join(json.dumps(row) + "\n" for row in rows)
        )
        observations = {r.reference: context.observations[r.reference] for r in residuals}
        subset = replace(context, observations=observations)
        aggregate = score._ScorePayloadAccumulator.from_rows(rows, context=subset, engines=engines)
        live = score._render_score_report_from_payloads_legacy(
            rows, context=subset, engines=engines, store_stamp=stamp, _rows_are_public=True,
        )
        replay = score._render_score_report_from_public_payloads(
            rows, hostname=subset.hostname, engines=engines, observations=observations,
            incomplete=Counter(),
            origins=subset.origins,
        )
        for report in (live, replay):
            assert f"Diagnostic residuals in this file: {aggregate.diagnostic_count}." in report
            if path.stem == "fit":
                assert "1 fit-fidelity residual" in report

        # Distinct widths, no flags and a bridge prediction isolate band membership.
        bridge = score.Authority.BRIDGE
        banded = [
            replace(r, notices=(), candidate_authority=bridge, numeric=replace(
                r.numeric, decision_band=score.DecisionBand(Decimal(i), "dimensionless", "fixture"),
            ))
            for i, r in enumerate(residuals, 1)
        ]
        typed = score._ResidualRowsPayloadView(banded, subset)

        def streamed(authority):
            stream = score._ResidualJsonlStream(
                path.with_suffix(f".{authority.value}.bands"), root=tmp_path, store_stamp=stamp,
                observations=observations, identity_index=context._reality_panel_identity_index,
            )
            try:
                for r, (_, candidate) in zip(banded, selected):
                    stream.append(
                        replace(r, candidate_authority=authority),
                        replace(candidate, authority=authority),
                    )
                stream.finalize(context=subset, engines=engines)
            finally:
                stream.close()
            return stream

        stream = streamed(bridge)
        # An extrapolated prediction is not certified, so its width does not count.
        extrapolated = score.Authority.EXTRAPOLATED
        assert not score._ResidualRowsPayloadView(
            [replace(r, candidate_authority=extrapolated) for r in banded], subset
        ).metadata.headline_band_values
        assert not streamed(extrapolated).headline_band_values
        # Supply a matching second engine for every potential pair.
        partner = Engine.INTERNAL_ANALYTICAL.value
        paired = score._paired_engine_rail_comparisons(
            [*rows, *(dict(row, candidate_request={"engine": partner}) for row in rows)],
            primary_engines=[Engine.OPENIMCC.value], comparison_engines=[partner],
            rails=[score.Rail.MELT_ACTIVITY.value, score.Rail.REDOX.value],
        )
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
            "notices": score.notice_backlog(residuals),
            "stream_summary": aggregate.summary_payload(None),
        }, {
            "live": markdown_census(live),
            "replay": markdown_census(replay),
            "independent": fallback_count(path, subset),
            "paired": paired,
            "typed_bands": typed.metadata.headline_band_values,
            "streamed_bands": dict(stream.headline_band_values),
            "headline": score.headline_records(residuals, context=subset, engines=engines),
            "payload": score.headline_payload_records(rows, engines=engines, observations=observations),
            "flagged": score.flagged_stratum_rows(residuals, engines=engines),
            "flagged_payload": score.flagged_stratum_payloads(rows, engines),
            "stream": (aggregate.count, aggregate.flagged_records(), aggregate.headline_records()),
            "source": _score_rows(residuals),
            "hero": hero._hero_metric_records(rows),
            "deck": score._battery_hero_deck_records(rows, observations=observations),
            "plot": hero.read_scores(path, scratch_dir=tmp_path).summaries,
            "collection": collection,
            "funnel": reports.funnel_report(path),
            "band": reports.band_report(path, t_min=Decimal(1600), t_max=Decimal(1900)),
            "diff": reports.rowdiff_report(base, path),
            "leaderboard": leaderboard(rows, feedstock="all", catalog=observations),
            "panel": reality_panel_report_payloads(rows, observations=observations, engines=engines),
        }

    diagnostics, expected = totals(pairs[:1], base)
    assert expected["stream"][0] == expected["band"].rows == len(expected["collection"]) == 1
    assert expected["flagged"] and expected["hero"] and expected["plot"]
    assert expected["live"] == expected["replay"]
    assert any([n.strip() for n in cells[2:]] == ["1", "1", "1"] for cells in expected["live"])
    assert expected["independent"] == 1
    assert [c["n_shared"] for r in expected["paired"] for c in r["comparisons"]] == [1]
    assert expected["typed_bands"] == expected["streamed_bands"]
    assert list(expected["typed_bands"].values()) == [{"1"}]
    berry, = _rows(context, "berry_2004_table3_ad_en_r01::")
    anchor = score.compile_residual(berry, engines[0], context=context)
    assert anchor[0].numeric and anchor[0].source_relation is score.SourceRelation.TRAINING
    for kind, extra in (("dependent", pairs[1:]), ("fit", [anchor])):
        path = tmp_path / f"{kind}.jsonl"
        census, actual = totals([pairs[0], *extra], path)
        assert len(list(score._iter_residuals_jsonl(path))) == 1 + len(extra)
        if kind == "dependent":
            assert census == diagnostics
        else:
            assert any(r.get("population") == "calibration_source_overlap_fit_fidelity"
                       for r in census["measured"])
        assert [name for name in expected if actual[name] != expected[name]] == []


@pytest.mark.parametrize("version", [None, 1])
def test_old_ledger_stops_before_replay(tmp_path, version):
    from scripts import battery_hero_plot as hero, battery_residuals_report as reports
    from scripts import battery_cache_equivalence, battery_score as cli, cache_smoke
    from simulator.battery import leaderboard, reality_panel

    path = tmp_path / "data" / "battery" / "residuals.jsonl"
    path.parent.mkdir(parents=True)
    stamp = {"kind": "battery_store_stamp"}
    if version is not None:
        stamp["residual_format"] = version
    path.write_text(json.dumps(stamp) + '\n{"status":"refused"}\n')
    sidecar = path.with_name("reality-panels.json")
    sidecar.write_text('{"panel_id":"reality-panel-v1","classes":{},"headline_rows":[]}')
    with sqlite3.connect(":memory:") as db, path.open("rb") as stream:
        for read in (
            lambda: score.load_residuals_stamp(path),
            lambda: score.load_residuals_jsonl(path),
            lambda: battery_cache_equivalence._canonical_rows(path),
            lambda: cache_smoke._canonical_rows(path),
            lambda: cli.main(["--report-only", "--root", str(tmp_path)]),
            lambda: hero.read_scores(path, scratch_dir=tmp_path),
            lambda: hero._collection_row_database(path, db, bin_width_K=100),
            lambda: reports.funnel_report(path),
            lambda: reports.band_report(path, t_min=Decimal(1800), t_max=Decimal(1900)),
            lambda: reports.rowdiff_report(path, path),
            lambda: tuple(leaderboard._iter_residual_jsonl_rows(stream, path)),
            lambda: reality_panel.load_reality_panel_report(sidecar),
            lambda: reality_panel.write_reality_panel_report(sidecar, json.loads(sidecar.read_text())),
        ):
            with pytest.raises(ValueError, match="refreshed ledger") as error:
                read()
            assert isinstance(error.value, score.ResidualLedgerFormatError)
            assert str(path) in str(error.value)
            assert f"found {version or 'missing'}, need 2" in str(error.value)
    assert not path.with_name("score-summary.json").exists()


def test_headerless_ledger_is_rejected(tmp_path):
    path = tmp_path / "residuals.jsonl"
    path.write_text('{"status":"refused"}\n')
    with pytest.raises(ValueError, match="found missing, need 2.*refreshed ledger") as error:
        score.load_residuals_jsonl(path)
    assert isinstance(error.value, score.ResidualLedgerFormatError)


def test_concatenated_ledgers_stop_at_second_stamp(tmp_path):
    from scripts import battery_cache_equivalence, battery_residuals_report as reports
    from simulator.battery import reality_panel

    path = tmp_path / "residuals.jsonl"
    stamp = '{"kind":"battery_store_stamp","residual_format":2}\n'
    path.write_text(stamp + '{"key":"a","elapsed_s":1}\n')
    assert battery_cache_equivalence._canonical_rows(path) == ['{"key":"a"}']
    sidecar = path.with_name("reality-panels.json")
    panel = {"panel_id": "reality-panel-v1", "classes": {}, "headline_rows": []}
    reality_panel.write_reality_panel_report(sidecar, panel)
    with path.open("a") as stream:
        stream.write(stamp + '{"key":"b"}\n')
    for read in (
        lambda: score.load_residuals_jsonl(path),
        lambda: reports.funnel_report(path),
        lambda: battery_cache_equivalence._canonical_rows(path),
        lambda: reality_panel.load_reality_panel_report(sidecar),
        lambda: reality_panel.write_reality_panel_report(sidecar, panel),
    ):
        with pytest.raises(ValueError, match="residuals.jsonl:3: second battery_store_stamp") as error:
            read()
        assert isinstance(error.value, score.ResidualLedgerFormatError)


def test_joined_gzip_members_cannot_introduce_old_refusals(tmp_path):
    from scripts import battery_hero_plot as hero
    from simulator.battery import leaderboard

    path = tmp_path / "residuals.jsonl.gz"
    current = b'{"kind":"battery_store_stamp","residual_format":2}\n\n'
    old = b'{"kind":"battery_store_stamp"}\n{"key":"CSC1 c10","status":"refused"}\n'
    path.write_bytes(gzip.compress(current) + gzip.compress(old))
    with sqlite3.connect(":memory:") as db, leaderboard._open_residual_jsonl(path) as stream:
        for read in (
            lambda: tuple(leaderboard._iter_residual_jsonl_rows(stream, path)),
            lambda: hero.read_scores(path, scratch_dir=tmp_path),
            lambda: hero._collection_row_database(path, db, bin_width_K=100),
        ):
            with pytest.raises(ValueError, match=":3: second battery_store_stamp.*refreshed ledger") as error:
                read()
            assert isinstance(error.value, score.ResidualLedgerFormatError)


def test_current_ledger_needs_no_catalog(tmp_path, monkeypatch, activity_pairs):
    from scripts import battery_hero_plot as hero

    path = tmp_path / "residuals.jsonl"
    line = score.dumps_residual_line(*activity_pairs[1])
    path.write_text('{"kind":"battery_store_stamp","residual_format":2}\n' + line + "\n")
    monkeypatch.setattr(hero, "ROOT", tmp_path)
    monkeypatch.setattr(score, "REPO_ROOT", tmp_path)
    row, = score.load_residuals_jsonl(path)
    assert "same_constraint" in row["exclusions"]
    assert not hero.read_scores(path, scratch_dir=tmp_path).summaries
    with path.open("a") as stream:
        stream.write(score.dumps_residual_line(*activity_pairs[0]) + "\n")
    assert hero.read_scores(path, scratch_dir=tmp_path).summaries


def test_report_only_binds_panel_to_all_rows(context, activity_pairs, tmp_path, monkeypatch, capsys):
    from scripts import battery_score as cli
    from simulator.battery.reality_panel import write_reality_panel_report

    stamp = score.derive_store_stamp(score.REPO_ROOT)
    monkeypatch.setattr(cli, "load_score_context", lambda root=None, *, sources=None: context)
    monkeypatch.setattr(cli, "derive_store_stamp", lambda root=None: stamp)
    path = tmp_path / "data" / "battery" / "residuals.jsonl"
    path.parent.mkdir(parents=True)
    panel = {"panel_id": "reality-panel-v1", "classes": {}, "headline_rows": []}

    def summary(pairs):
        path.write_text(
            score.dumps_store_stamp(stamp) + "\n"
            + "".join(score.dumps_residual_line(*pair) + "\n" for pair in pairs)
        )
        write_reality_panel_report(path.with_name("reality-panels.json"), panel)
        assert cli.main(["--report-only", "--root", str(tmp_path), "--engines", "openimcc"]) == 0
        payload = json.loads(path.with_name("score-summary.json").read_text())
        assert payload["reality_panels"] == panel
        return payload["records"]

    control = summary(activity_pairs[:1])
    capsys.readouterr()
    dependent = activity_pairs[1][0]
    legacy = tmp_path / "data" / "literature" / "gibbs_battery_residual_ledger.yaml"
    legacy.parent.mkdir(exist_ok=True)
    legacy.write_text(json.dumps({"points": [
        {"key": dependent.reference, "observation_id": dependent.reference, "status": "excluded"},
    ]}))
    path.with_name("pins.yaml").write_text(json.dumps({"key_map": {dependent.reference: dependent.key}}))
    assert summary(activity_pairs) == control
    assert "residuals=49 independent=1 " in capsys.readouterr().out
    report = path.with_name("score-report.md").read_text()
    assert "Unmapped legacy keys" not in report
    assert f"`{dependent.reference}` | excluded |" in report


@pytest.mark.parametrize("available", [False, True])
def test_proprietary_aggregate_skips_dependent_activity(context, available):
    row, = _rows(context, "p004_t01_r03_c10")

    def scalar(request):
        return score.ProprietaryProduced(
            observation_id=request.observation_id, quantity=request.quantity,
            scalar=Decimal("1"), unit=score.QUANTITY_UNITS[request.quantity],
            engine_version="test", datafile_fingerprint="sha256:test",
        )

    assert score.score_proprietary_aggregate(
        context, engine=Engine.PROPRIETARY_REMOTE, observation_ids=[row.observation_id],
        provider=SimpleNamespace(score=scalar) if available else None,
    ) == ()


@pytest.mark.parametrize("duplicate", ["base", "tip"])
def test_rowdiff_validates_dependent_keys(activity_pairs, tmp_path, duplicate):
    from scripts import battery_residuals_report as reports

    line = score.dumps_residual_line(*activity_pairs[1]) + "\n"
    base, tip = tmp_path / "base", tmp_path / "tip"
    for path in (base, tip):
        path.write_text('{"kind":"battery_store_stamp","residual_format":2}\n' + line * (2 if path.name == duplicate else 1))
    with pytest.raises(reports.DuplicateResidualKey) as error:
        reports.rowdiff_report(base, tip)
    assert error.value.key == activity_pairs[1][0].key


@pytest.mark.parametrize("mode", [[], ["--measured-headline"]])
def test_cli_labels_written_and_independent_counts(
    mode, context, activity_pairs, tmp_path, monkeypatch, capsys,
):
    from scripts import battery_score as cli

    def emit(context, *, engines=None, _stream=None, **kwargs):
        for residual, candidate in activity_pairs:
            _stream.append(residual, candidate)
        _stream.finalize(context=context, engines=engines)
        return (), {}, []

    (tmp_path / "data" / "battery").mkdir(parents=True)
    monkeypatch.setattr(cli, "load_score_context", lambda root=None, *, sources=None: context)
    monkeypatch.setattr(cli, "_write_compilation_comparisons_jsonl", lambda context, path, **kw: path.touch())
    monkeypatch.setattr(cli, "subprocess", SimpleNamespace(run=lambda *a, **kw: SimpleNamespace(stdout="test")))
    stamp = score.derive_store_stamp(score.REPO_ROOT)
    monkeypatch.setattr(cli, "derive_store_stamp", lambda root=None: stamp)
    monkeypatch.setattr(score, "derive_store_stamp", lambda root=None: stamp)
    monkeypatch.setattr(score, "_score_store_with_decisions", emit)
    assert cli.main([*mode, "--root", str(tmp_path), "--engines", "openimcc"]) == 0
    output = capsys.readouterr().out
    ledger, = (tmp_path / "data" / "battery").rglob("residuals.jsonl")
    assert len(list(score._iter_residuals_jsonl(ledger))) == 49
    assert "residuals=49 " in output and "independent=1 " in output


def test_constraint_exclusion_is_an_exact_token():
    assert score.counts_as_constraint({"exclusions": "not_same_constraint"})
    assert not score.counts_as_constraint({"exclusions": "same_constraint"})
