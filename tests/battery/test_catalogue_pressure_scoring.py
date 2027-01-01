"""De Maria & Piacente (1973), pp. 175–176, Table I and reference 4."""

import pytest

from simulator.battery import score


@pytest.fixture(scope="module")
def context():
    return score.load_score_context(sources=["kems-022", "kems-023"])


@pytest.mark.parametrize("engine", [score.Engine.INTERNAL_ANALYTICAL, score.Engine.OPENIMCC])
@pytest.mark.parametrize("species,temperature", [("na", 1400)])
def test_only_direct_pressure_contributes_to_flagged_diagnostics(context, engine, species, temperature):
    # The 12022 comparison column quotes the earlier work. Only 10017
    # supplies a new measurement in this pair. Neither has a printed band.
    rows = []
    for column, sample in (("this_work", "10017"), ("quoted_demaria_1971", "12022")):
        token = f"_{species}_psat_table1_{column}::T={temperature}.0:row={sample}:"
        (observation,) = (o for key, o in context.observations.items() if token in key)
        residual, _ = score.compile_residual(observation, engine, context=context)
        assert residual.numeric is not None, residual.refusal
        assert not residual.score_eligible
        assert score.NoticeKind.COMPOSITION_FROM_SAMPLE_CATALOG in {
            notice.kind for notice in residual.notices
        }
        rows.append(residual)

    direct, quoted = rows
    assert "reference_measured_evidence" in quoted.exclusions
    assert "reference_measured_evidence" not in direct.exclusions

    assert any(n.reason == "evidence_class:quoted_attributed" for n in quoted.notices)
    payloads = [score.residual_to_plain(row) for row in rows]
    report = score._ScorePayloadAccumulator.from_rows(
        payloads, context=context, engines=(engine,)
    )
    for records in (
        score.flagged_stratum_rows(rows),
        score.flagged_stratum_payloads(payloads, (engine,)),
        report.flagged_records(),
    ):
        catalogue = next(
            row for row in records
            if row["stratum"] == score.FLAGGED_STRATUM_CATALOGUE_COMPOSITION
        )
        assert catalogue["n"] == 1
        assert float(catalogue["median_dex"]) == pytest.approx(float(direct.numeric.value))
        assert float(catalogue["rms_dex"]) == pytest.approx(abs(float(direct.numeric.value)))

    for records in (
        score.headline_records(rows, context=context, engines=(engine,)),
        report.headline_records(),
    ):
        assert all(row["n"] == 0 for row in records if row["tier"] == score.ALL_NUMERIC_TIER)


def test_1971_measured_catalogue_pressure_stays_flagged(context):
    (observation,) = (
        o for key, o in context.observations.items()
        if "demaria_1971_al2o_psat_table4::T=2060.0:row=12022:" in key
    )
    engine = score.Engine.OPENIMCC
    row, _ = score.compile_residual(observation, engine, context=context)
    assert row.numeric is not None
    assert not row.score_eligible
    assert score.FLAGGED_STRATUM_CATALOGUE_COMPOSITION in score.flagged_strata(row.notices)
    assert all(
        record["n"] == 0 for record in score.headline_rows(
            [row], context=context, engines=(engine,), tier=score.ALL_NUMERIC_TIER
        )
    )


@pytest.mark.parametrize("number,dependent,possible", [(4, True, False), (214, True, False), (315, False, False), (199, False, True)])
def test_compilation_counts_only_independent_measurements(number, dependent, possible):
    ctx = score.load_score_context(sources=["borisov-2018-compilation"])
    key = f"borisov-2018-compilation::borisov_2018_table2_row_{number}"
    row, _ = score.compile_residual(ctx.observations[key], score.Engine.INTERNAL_ANALYTICAL, context=ctx)
    assert row.numeric is not None
    assert score.counts_for_accuracy(row) is not dependent
    assert any("possible duplicate: kress-carmichael" in n.reason for n in row.notices) is possible
    assert any(n.reason == "evidence_class:quoted_attributed" for n in row.notices)


def test_links_stay_on_their_rows_after_migration():
    """A rebuilt store must not spread one row's link over the whole source."""
    from tests.battery.factories import migrate_one_extract

    extract = score.REPO_ROOT / "data/literature/extracts/borisov-2018-compilation.yaml"
    assert "quoted_links" in score.load_yaml(extract)
    migration = migrate_one_extract(score.REPO_ROOT, extract)
    migration.finalize()
    rows = migration.result.observations.values()
    assert len(rows) == 435
    assert all(score.counts_as_constraint(row) for row in rows)


@pytest.mark.parametrize("species", ["fe", "sio"])
def test_figure_without_numeric_series_keeps_quotation(context, species):
    token = f"_{species}_psat_table1_quoted_demaria_1971::"
    observation = next(o for key, o in context.observations.items() if token in key)
    row, _ = score.compile_residual(observation, score.Engine.INTERNAL_ANALYTICAL, context=context)
    assert score.counts_for_accuracy(row)
    assert any("possible duplicate: kems-022" in n.reason for n in row.notices)


def test_fortin_uses_original_sulfur_runs():
    ctx = score.load_score_context(sources=["fortin-2014"])
    links = {
        key: row.provenance["same_constraint"]
        for key, row in ctx.observations.items()
        if (row.provenance or {}).get("same_constraint")
    }
    assert len(links) == 30
    assert any(target.endswith("_run_11_s") for target in links.values())
    assert any(target.endswith("_mav34_s_in_quenched_glass") for target in links.values())


def test_unknown_quantity_duplicate_notice_is_a_row_label(monkeypatch):
    token = score.quantity_token
    monkeypatch.setattr(
        score, "quantity_token",
        lambda identity: None if token(identity) is score.Quantity.P_PARTIAL else token(identity),
    )
    ctx = score.load_score_context(sources=["kems-023"])
    notice = next(
        n for row in ctx.observations.values() for n in row.notices
        if n.reason.startswith("possible duplicate: kems-022")
    )
    assert notice.kind is score.NoticeKind.FIGURE_ONLY
    assert notice.affected_quantities == ()


def _check_targets(targets, persisted):
    from simulator.battery.stable_ids import parse_series_point_id

    parents = {key.partition("::T=")[0] for key in persisted if parse_series_point_id(key)}
    for target in targets:
        assert target in persisted or target in parents, f"missing original: {target}"


def test_missing_original_is_not_a_series():
    with pytest.raises(AssertionError, match="missing original: source::missing"):
        _check_targets(["source::missing"], {"source::missing::other"})


def test_declared_originals_exist_in_persisted_store():
    from collections import defaultdict

    literature = score.REPO_ROOT / "data/literature"
    targets = defaultdict(set)
    for path in (literature / "extracts").glob("*.yaml"):
        if b"same_constraint:" not in path.read_bytes():
            continue
        declarations = score.load_yaml(path).get("quoted_links") or {}
        for originals in declarations.get("same_constraint", {}).values():
            for target in originals.split(", "):
                targets[target.partition("::")[0]].add(target)
    for source, references in targets.items():
        persisted = {
            row["observation_id"]
            for folder in ("extracts-v2", "observations-v2")
            if (path := literature / folder / f"{source}.yaml").is_file()
            for row in score.load_yaml(path)["observations"]
        }
        _check_targets(references, persisted)
