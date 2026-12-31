from __future__ import annotations

import csv
import io
import json
import tarfile
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import pytest

import simulator.battery.leaderboard as leaderboard_module
from simulator.battery.enums import MetricOperation, NoticeKind, ResidualStatus
from simulator.battery.score import _median_rms_from_float64, compute_metric


def _empty_config_bundle(
    data_dir: Path | None = None,
    *,
    setpoints_path: Path | None = None,
    feedstocks_path: Path | None = None,
    vapor_pressures_path: Path | None = None,
    foulant_thermo_path: Path | None = None,
    materials_path: Path | None = None,
    species_catalog_path: Path | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(feedstocks={})


def _residual(
    observation_id: str,
    *,
    species: str = "Fe",
    engine: str = "internal-analytical",
    rail: str = "vapour",
    observed: float = 1.0,
    predicted: float = 10.0,
    operation: str = "dex",
    unit: str = "dimensionless",
    temperature_K: float = 1000.0,
    fO2_Pa: float | None = None,
    source: str = "synthetic-source",
    status: str = "match",
    flagged: bool = False,
) -> dict[str, object]:
    candidate: dict[str, object] = {
        "experiment_id": observation_id,
        "observation_id": observation_id,
        "source_id": source,
        "engine": {"name": engine},
        "identity": {
            "species": {"formula": species},
            "temperature_K": {"tag": "value", "value": str(temperature_K)},
        },
    }
    if fO2_Pa is not None:
        candidate["identity"]["fO2_Pa"] = {
            "tag": "value",
            "value": str(fO2_Pa),
        }
    row: dict[str, object] = {
        "candidate_request": {"engine": engine},
        "candidate_observation": candidate,
        "reference": observation_id,
        "rail": rail,
        "status": status,
    }
    if status != "refused":
        operation_value = MetricOperation(operation)
        value = compute_metric(
            operation_value,
            Decimal(str(predicted)),
            Decimal(str(observed)),
        )
        assert value is not None
        candidate["value"] = {"kind": "point", "point": str(predicted)}
        row["numeric"] = {
            "operation": operation,
            "unit": unit,
            "value": str(value),
        }
    else:
        row["refusal"] = {"reason": "unsupported_species", "detail": {"formula": species}}
    if flagged:
        row["notices"] = [{"kind": NoticeKind.OUT_OF_CERTIFIED_BAND.value}]
    return row


def _write_archive(
    path: Path,
    rows: list[dict[str, object]],
    *,
    comparison_rows: list[dict[str, object]] | None = None,
) -> None:
    residuals = path.with_suffix(".jsonl")
    residuals.write_text(
        "".join(
            json.dumps(row) + "\n"
            for row in [
                {"kind": "battery_store_stamp", "residual_format": 2, "revision": "synthetic"},
                *rows,
            ]
        ),
        encoding="utf-8",
    )
    with tarfile.open(path, "w:gz") as archive:
        archive.add(residuals, arcname="data/battery/residuals.jsonl")
        if comparison_rows is not None:
            comparison_data = "".join(
                json.dumps(row) + "\n" for row in comparison_rows
            ).encode("utf-8")
            member = tarfile.TarInfo(
                "data/battery/compilation-comparisons.jsonl"
            )
            member.size = len(comparison_data)
            archive.addfile(member, io.BytesIO(comparison_data))


def _patch_archive_catalog(monkeypatch, rows: list[dict[str, object]]) -> None:
    from simulator.battery.reality_panel import (
        _build_identity_resolver,
        _observation_source_index,
    )

    catalog = {}
    for row in rows:
        reference = row.get("reference")
        candidate = row.get("candidate_observation")
        if not isinstance(reference, str) or not isinstance(candidate, dict):
            continue
        catalog[reference] = {
            "observation_id": reference,
            "source_id": candidate.get("source_id"),
            "experiment_id": candidate.get("experiment_id"),
        }
    resolver = _build_identity_resolver(
        catalog,
        comparison_rows=(),
        identity_index=_observation_source_index(catalog),
        registry_check=False,
    )
    monkeypatch.setattr(
        leaderboard_module,
        "_default_panel_identity_resolver",
        lambda **_kwargs: resolver,
    )


def test_definitional_exclusion_is_not_a_leaderboard_refusal() -> None:
    assert leaderboard_module._is_refused_row({"status": ResidualStatus.REFUSED.value})
    assert not leaderboard_module._is_refused_row(
        {"status": ResidualStatus.EXCLUDED.value}
    )


def _hero_report() -> dict[str, object]:
    return {
        "run_metadata": {
            "feedstock_id": "lunar_mare_low_ti",
            "backend": "internal-analytical",
            "activity_sources": {"vapour": ["openimcc"]},
        },
        "per_hour_summary": [
            {
                "hour": 1,
                "T_C": 100.0,
                "pO2_bar": 1e-5,
                "vapor_species_kg_hr": {"Fe": 0.055845},
            },
            {
                "hour": 2,
                "T_C": 200.0,
                "pO2_bar": 2e-5,
                "vapor_species_kg_hr": {"Fe": 0.055845},
            },
        ],
    }


@pytest.mark.parametrize("label", ["quoted_attributed", "quoted_unattributed"])
def test_only_dependent_quotation_is_not_ranked_or_pooled(monkeypatch, label):
    direct = _residual("direct")
    quoted = _residual("quoted", predicted=1000)
    quoted["notices"] = [
        {"kind": NoticeKind.FIGURE_ONLY.value, "reason": f"evidence_class:{label}"}
    ]
    rows = [direct, quoted]
    _patch_archive_catalog(monkeypatch, rows)
    assert leaderboard_module.leaderboard(rows, level="row")["total"] == 2
    quoted["exclusions"] = ["same_constraint"]
    for level in ("row", "group"):
        assert leaderboard_module.leaderboard(rows, level=level)["rows"] == (
            leaderboard_module.leaderboard([direct], level=level)["rows"]
        )


def test_rows_rank_page_and_filter_by_engine_and_feedstock(monkeypatch) -> None:
    rows = [
        _residual("fe-two", predicted=100.0),
        _residual("fe-minus-one", predicted=0.1),
        _residual("fe-openimcc", engine="openimcc", predicted=10.0 ** 0.5, flagged=True),
        _residual("fe-other-engine", engine="other", predicted=1000.0),
        _residual("fe-hot", temperature_K=1300.0, predicted=1e6),
        _residual("au", species="Au", predicted=1e4),
    ]
    _patch_archive_catalog(monkeypatch, rows)

    worst = leaderboard_module.leaderboard(rows, level="row", order="worst", limit=20)
    assert worst["total"] == 5
    assert [row["observation_id"] for row in worst["rows"]] == [
        "fe-hot",
        "fe-other-engine",
        "fe-two",
        "fe-minus-one",
        "fe-openimcc",
    ]
    assert set(worst["rows"][0]) == {
        "rank",
        "observation_id",
        "source",
        "rail",
        "species",
        "engine",
        "T_K",
        "observed",
        "predicted",
        "residual",
        "unit",
        "flags",
    }
    assert worst["filters"]["temperature_K"] is None
    assert "Temperature: not filtered." in leaderboard_module._markdown(worst)
    assert worst["rows"][0]["observed"] == pytest.approx(1.0)
    assert worst["rows"][0]["predicted"] == pytest.approx(1e6)

    best = leaderboard_module.leaderboard(rows, level="row", order="best", limit=20)
    assert [row["observation_id"] for row in best["rows"]] == [
        "fe-openimcc",
        "fe-minus-one",
        "fe-two",
        "fe-other-engine",
        "fe-hot",
    ]
    assert best["rows"][0]["flags"] == [NoticeKind.OUT_OF_CERTIFIED_BAND.value]

    first = leaderboard_module.leaderboard(
        rows, level="row", order="worst", limit=2, offset=0
    )
    second = leaderboard_module.leaderboard(
        rows, level="row", order="worst", limit=2, offset=2
    )
    third = leaderboard_module.leaderboard(
        rows, level="row", order="worst", limit=2, offset=4
    )
    assert [*first["rows"], *second["rows"], *third["rows"]] == worst["rows"]
    assert second["total"] == 5
    assert second["offset"] == 2

    openimcc = leaderboard_module.leaderboard(rows, engine="openimcc", level="row")
    assert [row["observation_id"] for row in openimcc["rows"]] == ["fe-openimcc"]
    all_feedstocks = leaderboard_module.leaderboard(
        rows, feedstock="all", level="row", limit=20
    )
    assert all_feedstocks["total"] == 6
    assert "au" in [row["observation_id"] for row in all_feedstocks["rows"]]


def test_main_keeps_public_non_panel_row_in_plain_and_tgz_ledgers(
    tmp_path: Path, monkeypatch
) -> None:
    rows = [_residual("synthetic-public-non-panel-row")]
    _patch_archive_catalog(monkeypatch, rows)
    plain = tmp_path / "residuals.jsonl"
    plain.write_text('{"kind":"battery_store_stamp","residual_format":2}\n' + json.dumps(rows[0]) + "\n", encoding="utf-8")
    archive = tmp_path / "residuals.tgz"
    _write_archive(archive, rows)

    plain_output = tmp_path / "plain-leaderboard.json"
    archive_output = tmp_path / "archive-leaderboard.json"
    assert leaderboard_module.main(
        [
            "--archive",
            str(plain),
            "--feedstock",
            "all",
            "--format",
            "json",
            "--out",
            str(plain_output),
        ]
    ) == 0
    assert leaderboard_module.main(
        [
            "--archive",
            str(archive),
            "--feedstock",
            "all",
            "--format",
            "json",
            "--out",
            str(archive_output),
        ]
    ) == 0

    plain_result = json.loads(plain_output.read_text(encoding="utf-8"))
    archive_result = json.loads(archive_output.read_text(encoding="utf-8"))
    assert plain_result["total"] == 1
    assert archive_result["total"] == 1


def test_archive_without_comparison_member_ignores_workspace_sidecar(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import migrate, reality_panel

    public_source = "synthetic-public-source"
    independent_source = "synthetic-independent-source"
    public_id = "synthetic-public-observation"
    independent_id = "synthetic-independent-observation"
    catalog = {
        public_id: SimpleNamespace(
            source_id=public_source,
            observation_id=public_id,
            experiment_id="synthetic-public-work::experiment::one",
            locator=None,
            provenance=None,
        ),
        independent_id: SimpleNamespace(
            source_id=independent_source,
            observation_id=independent_id,
            experiment_id="synthetic-independent-work::experiment::one",
            locator=None,
            provenance=None,
        ),
    }
    root = tmp_path / "repository"
    battery = root / "data" / "battery"
    battery.mkdir(parents=True)
    workspace_sidecar = battery / "compilation-comparisons.jsonl"
    workspace_sidecar.write_text(
        json.dumps(
            {
                "reference_id": independent_id,
                "comparison_key": public_id,
                "comparison_channel": "nasa9_fit:synthetic-engine",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(leaderboard_module, "ROOT", root)
    monkeypatch.setattr(
        leaderboard_module,
        "load_config_bundle",
        _empty_config_bundle,
    )
    def empty_aliases(path: Path | None = None) -> dict[str, str]:
        return {}

    monkeypatch.setattr(migrate, "load_aliases", empty_aliases)
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                public_source, "diagnosis-exposed", "synthetic fixture"
            ),
            reality_panel.RealityPanelSource(
                independent_source, "independent", "synthetic fixture"
            ),
        ),
    )
    monkeypatch.setattr(
        reality_panel, "_independent_identity_registry", lambda *_args: frozenset()
    )

    def observation_index(
        root: Path,
        sources: tuple[str, ...] | None = None,
    ) -> tuple[dict[str, Any], dict[str, tuple[str, ...]]]:
        return catalog, reality_panel._observation_source_index(catalog)

    monkeypatch.setattr(
        reality_panel,
        "_load_reality_panel_observation_index",
        observation_index,
    )

    row = _residual(public_id, source=public_source)
    row["comparison_key"] = public_id
    archive = tmp_path / "workspace-link.tgz"
    _write_archive(archive, [row])

    def public_ids() -> tuple[str, ...]:
        output = tmp_path / "leaderboard.json"
        assert leaderboard_module.main(
            [
                "--archive",
                str(archive),
                "--feedstock",
                "all",
                "--format",
                "json",
                "--out",
                str(output),
            ]
        ) == 0
        result = json.loads(output.read_text(encoding="utf-8"))
        return tuple(row["observation_id"] for row in result["rows"])

    with_workspace_sidecar = public_ids()
    workspace_sidecar.unlink()
    without_workspace_sidecar = public_ids()
    assert with_workspace_sidecar == without_workspace_sidecar == (public_id,)


def test_main_keeps_production_store_public_non_panel_row_without_resolver_stub(
    tmp_path: Path, monkeypatch
) -> None:
    from simulator.battery import migrate, reality_panel
    from tests.battery import factories as F

    root = tmp_path / "repository"
    public_source = "synthetic-public-non-panel-source"
    independent_source = "synthetic-independent-panel-source"
    public_work = F.work("synthetic-public-work")
    independent_work = F.work("synthetic-independent-work")
    public_experiment = F.tabulation_experiment(
        "synthetic-public-work::experiment::one", public_work.work_id
    )
    independent_experiment = F.tabulation_experiment(
        "synthetic-independent-work::experiment::one", independent_work.work_id
    )
    public_id = "synthetic-public-non-panel-observation"
    independent_id = "synthetic-independent-panel-observation"
    public_observation = F.observation(
        public_id,
        public_experiment.experiment_id,
        F.psat_identity("Na"),
        Decimal("1"),
        source_id=public_source,
    )
    independent_observation = F.observation(
        independent_id,
        independent_experiment.experiment_id,
        F.psat_identity("Na"),
        Decimal("2"),
        source_id=independent_source,
    )
    result = migrate.MigrationResult(
        works={
            public_work.work_id: public_work,
            independent_work.work_id: independent_work,
        },
        experiments={
            public_experiment.experiment_id: public_experiment,
            independent_experiment.experiment_id: independent_experiment,
        },
        observations={
            public_id: public_observation,
            independent_id: independent_observation,
        },
        experiments_by_work={
            public_work.work_id: [public_experiment.experiment_id],
            independent_work.work_id: [independent_experiment.experiment_id],
        },
        observations_by_source={
            public_source: [public_id],
            independent_source: [independent_id],
        },
    )
    migrate.write_outputs(result, root)
    monkeypatch.setattr(migrate, "REPO_ROOT", root)
    monkeypatch.setattr(leaderboard_module, "ROOT", root)
    monkeypatch.setattr(
        leaderboard_module,
        "load_config_bundle",
        _empty_config_bundle,
    )
    monkeypatch.setattr(
        reality_panel,
        "load_reality_panel",
        lambda: (
            reality_panel.RealityPanelSource(
                independent_source, "independent", "synthetic fixture"
            ),
        ),
    )
    row = _residual(public_id, source=public_source)
    row["candidate_observation"]["experiment_id"] = public_experiment.experiment_id
    plain = tmp_path / "production-store-residuals.jsonl"
    plain.write_text('{"kind":"battery_store_stamp","residual_format":2}\n' + json.dumps(row) + "\n", encoding="utf-8")
    archive = tmp_path / "production-store-residuals.tgz"
    _write_archive(archive, [row])

    outputs = (tmp_path / "plain.json", tmp_path / "archive.json")
    for ledger, output in zip((plain, archive), outputs):
        assert leaderboard_module.main(
            [
                "--archive",
                str(ledger),
                "--feedstock",
                "all",
                "--format",
                "json",
                "--out",
                str(output),
            ]
        ) == 0
        result = json.loads(output.read_text(encoding="utf-8"))
        assert result["total"] == 1


def test_explicit_temperature_bounds_and_flag_spelling(
    tmp_path: Path, monkeypatch
) -> None:
    hot = _residual("fe-hot", temperature_K=1300.0)
    duplicate_flags = _residual("fe-flags")
    duplicate_flags["notices"] = [{"kind": "unverified-apparatus"}]
    duplicate_flags["candidate_observation"]["notices"] = [
        {"kind": "unverified_apparatus"},
        {"kind": "unverified-apparatus"},
    ]
    rows = [hot, duplicate_flags]
    _patch_archive_catalog(monkeypatch, rows)

    bounded = leaderboard_module.leaderboard(
        rows, level="row", tmin_K=1200.0, tmax_K=1400.0
    )
    assert [row["observation_id"] for row in bounded["rows"]] == ["fe-hot"]
    assert bounded["filters"]["temperature_K"] == {
        "min": 1200.0,
        "max": 1400.0,
        "source": "explicit CLI bounds",
    }

    unbounded = leaderboard_module.leaderboard(rows, level="row", feedstock="all")
    flagged_row = next(
        row for row in unbounded["rows"] if row["observation_id"] == "fe-flags"
    )
    assert flagged_row["flags"] == ["unverified_apparatus"]

    archive = tmp_path / "bounds.tgz"
    _write_archive(archive, rows)
    output = tmp_path / "bounded.json"
    assert leaderboard_module.main(
        [
            "--archive",
            str(archive),
            "--feedstock",
            "all",
            "--tmin-K",
            "1200",
            "--tmax-K",
            "1400",
            "--format",
            "json",
            "--out",
            str(output),
        ]
    ) == 0
    assert json.loads(output.read_text(encoding="utf-8"))["total"] == 1


def test_groups_keep_units_separate_include_flags_and_exclude_refusals(
    monkeypatch,
) -> None:
    rows = [
        _residual("fe-a", observed=1.0, predicted=10.0 ** 0.3),
        _residual("fe-b", observed=1.0, predicted=10.0 ** -0.4),
        _residual(
            "fe-flagged",
            observed=1.0,
            predicted=10.0,
            flagged=True,
        ),
        _residual("fe-bound", observed=1, predicted=100, status="consistent_with_bound"),
        _residual("fe-refused", status="refused"),
        _residual(
            "cao-enthalpy",
            species="CaO",
            rail="thermochemistry",
            operation="absolute",
            unit="kJ_per_declared_mol_basis",
            observed=10.0,
            predicted=20.0,
        ),
        _residual(
            "cao-ratio",
            species="CaO",
            rail="thermochemistry",
            operation="relative",
            unit="dimensionless",
            observed=10.0,
            predicted=12.0,
        ),
    ]
    _patch_archive_catalog(monkeypatch, rows)
    result = leaderboard_module.leaderboard(rows, level="group", limit=20)

    iron = next(row for row in result["rows"] if row["species"] == "Fe")
    assert iron["n"] == 3
    assert iron["flagged_n"] == 1
    assert iron["rms"] == pytest.approx(
        float(_median_rms_from_float64([0.3, -0.4, 1.0])[1])
    )
    assert iron["rms_unflagged_only"] == pytest.approx(
        float(_median_rms_from_float64([0.3, -0.4])[1])
    )
    assert result["filters"]["refused_count"] == 1
    calcium = [row for row in result["rows"] if row["species"] == "CaO"]
    assert {row["unit"] for row in calcium} == {
        "dimensionless (relative)",
        "kJ_per_declared_mol_basis (absolute)",
    }
    assert len(calcium) == 2
    only_ratio = leaderboard_module.leaderboard(
        rows,
        rail="thermochemistry",
        species="CaO",
        level="row",
        unit="dimensionless (relative)",
    )
    assert [row["observation_id"] for row in only_ratio["rows"]] == ["cao-ratio"]
    dex_page = leaderboard_module.leaderboard(rows, level="row", unit="dex")
    assert dex_page["filters"]["refused_count"] == 1
    calcium_predictions = leaderboard_module.leaderboard(
        rows, rail="thermochemistry", species="CaO", level="row", limit=10
    )
    measured = {row["observation_id"]: row["observed"] for row in calcium_predictions["rows"]}
    assert measured == {"cao-ratio": pytest.approx(10.0), "cao-enthalpy": pytest.approx(10.0)}


def test_candidate_flag_spelling_drives_display_and_group_statistics(
    monkeypatch,
) -> None:
    candidate_flagged = _residual("fe-candidate-flag", predicted=10.0)
    candidate_flagged["candidate_observation"]["notices"] = [
        {"kind": "unverified-apparatus"}
    ]
    rows = [
        _residual("fe-unflagged", predicted=10.0 ** 0.3),
        candidate_flagged,
    ]
    _patch_archive_catalog(monkeypatch, rows)

    groups = leaderboard_module.leaderboard(rows, feedstock="all", level="group")
    iron = next(row for row in groups["rows"] if row["species"] == "Fe")
    assert iron["flagged_n"] == 1
    assert iron["rms_unflagged_only"] == pytest.approx(
        float(_median_rms_from_float64([0.3])[1])
    )

    predictions = leaderboard_module.leaderboard(
        rows, feedstock="all", level="row", limit=10
    )
    flagged = next(
        row for row in predictions["rows"]
        if row["observation_id"] == "fe-candidate-flag"
    )
    assert flagged["flags"] == ["unverified_apparatus"]


@pytest.mark.parametrize(
    "reason",
    (
        "calibration_not_grounded: no calibration is recorded",
        "method_unknown: method is not stated",
        "apparatus_unverified: geometry is not verified",
    ),
)
def test_preserved_uapp_band_stays_out_of_unflagged_group_rms(
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
) -> None:
    preserved = _residual("fe-calibration-preserved", predicted=10.0)
    preserved["candidate_observation"]["identity"]["quantity"] = {
        "tag": "value",
        "value": "p_partial",
    }
    preserved["numeric"]["decision_band"] = {
        "value": "0.01",
        "unit": "dimensionless",
        "rule": "printed_2sigma_reading",
    }
    preserved["notices"] = [
        {
            "kind": NoticeKind.UNVERIFIED_APPARATUS.value,
            "reason": reason,
        }
    ]
    ordinary = _residual("fe-unflagged", predicted=10.0**0.3)
    rows = [ordinary, preserved]
    _patch_archive_catalog(monkeypatch, rows)

    def assert_only_ordinary_in_unflagged_rms(group_rows):
        iron = next(row for row in group_rows["rows"] if row["species"] == "Fe")
        assert iron["rms_unflagged_only"] == pytest.approx(0.3)
        assert iron["flagged_n"] == 1

    assert_only_ordinary_in_unflagged_rms(
        leaderboard_module.leaderboard(rows, feedstock="all", level="group")
    )

    # Mutation probe: if the leaderboard drops the preserved row's flag, its
    # residual enters rms_unflagged_only and breaks the invariant above.
    with monkeypatch.context() as mutation:
        mutation.setattr(leaderboard_module, "_row_flags", lambda *_args, **_kwargs: [])
        mutated = leaderboard_module.leaderboard(
            rows, feedstock="all", level="group"
        )
        with pytest.raises(AssertionError):
            assert_only_ordinary_in_unflagged_rms(mutated)


def test_speciesless_refusals_count_and_are_marked_unattributed(
    tmp_path: Path, monkeypatch
) -> None:
    rows = [
        _residual("fe-good", engine="openimcc"),
        {
            "experiment_id": "speciesless-refusal",
            "candidate_request": {
                "engine": "openimcc",
                "quantity": "p_partial",
                "channel": "vapour",
            },
            "status": "refused",
            "refusal": {"reason": "unsupported_species", "detail": {}},
        },
    ]
    _patch_archive_catalog(monkeypatch, rows)
    result = leaderboard_module.leaderboard(
        rows,
        feedstock="all",
        engine="openimcc",
        rail="vapour",
        species="Fe",
        level="row",
    )
    assert result["total"] == 1
    assert result["filters"]["refused_count"] == 1

    archive = tmp_path / "speciesless-refusal.tgz"
    _write_archive(archive, rows)
    _patch_archive_catalog(monkeypatch, rows)
    output = tmp_path / "filtered.md"
    assert leaderboard_module.main(
        [
            "--archive",
            str(archive),
            "--feedstock",
            "all",
            "--engine",
            "openimcc",
            "--rail",
            "vapour",
            "--species",
            "Fe",
            "--format",
            "md",
            "--out",
            str(output),
        ]
    ) == 0
    markdown = output.read_text(encoding="utf-8")
    assert "Refused rows excluded: 1." in markdown
    assert "Refusals by engine/rail: openimcc/unknown=1." in markdown
    assert "Unattributed to selected rail/species filters: openimcc/unknown=1." in markdown


def test_archive_run_report_and_versioned_json_markdown_and_csv(
    tmp_path: Path, monkeypatch
) -> None:
    rows = [
        _residual(
            "fe-in-envelope",
            engine="openimcc",
            observed=1.0,
            predicted=10.0,
            temperature_K=400.0,
            fO2_Pa=1.5,
        ),
        _residual(
            "fe-wrong-temperature",
            engine="openimcc",
            temperature_K=700.0,
            fO2_Pa=1.5,
        ),
        _residual(
            "fe-wrong-pressure",
            engine="openimcc",
            temperature_K=400.0,
            fO2_Pa=100.0,
        ),
        _residual(
            "wrong-engine",
            engine="other",
            temperature_K=400.0,
            fO2_Pa=1.5,
        ),
        _residual(
            "wrong-species",
            species="Au",
            engine="openimcc",
            temperature_K=400.0,
            fO2_Pa=1.5,
        ),
        _residual(
            "fe-refused",
            engine="openimcc",
            status="refused",
            temperature_K=400.0,
            fO2_Pa=1.5,
        ),
    ]
    archive = tmp_path / "synthetic-battery.tgz"
    _write_archive(archive, rows, comparison_rows=[])
    _patch_archive_catalog(monkeypatch, rows)
    run_path = tmp_path / "hero-run.json"
    run_path.write_text(json.dumps(_hero_report()), encoding="utf-8")
    output = tmp_path / "leaderboard.json"

    status = leaderboard_module.main(
        [
            "--archive",
            str(archive),
            "--run",
            str(run_path),
            "--engine",
            "openimcc",
            "--level",
            "group",
            "--format",
            "json",
            "--out",
            str(output),
        ]
    )
    assert status == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert set(payload) == {"schema", "filters", "total", "limit", "offset", "rows"}
    assert payload["schema"] == "battery-leaderboard.v1"
    assert set(payload["filters"]) == {
        "feedstock",
        "engine",
        "level",
        "order",
        "rail",
        "species",
        "unit",
        "temperature_K",
        "run_envelope",
        "refused_count",
        "rank_policy",
    }
    assert set(payload["filters"]["run_envelope"]) == {
        "feedstock_composition_class",
        "feedstock_class_source",
        "backend",
        "engines_by_role",
        "temperature_K",
        "pO2_bar",
        "species_by_rail",
        "evaporated_mol_by_species",
        "evaporated_mol_method",
    }
    assert payload["filters"]["run_envelope"]["pO2_bar"] == {
        "min": 1e-5,
        "max": 2e-5,
    }
    assert payload["filters"]["run_envelope"]["engines_by_role"]["vapour"] == [
        "openimcc"
    ]
    assert payload["total"] == 1
    assert payload["filters"]["refused_count"] == 1
    assert set(payload["rows"][0]) == {
        "rank",
        "rail",
        "species",
        "engine",
        "unit",
        "n",
        "flagged_n",
        "rms",
        "rms_unflagged_only",
        "median",
        "bias",
        "hero_evaporated_mol",
        "worst_observation_ids",
    }
    assert payload["rows"][0]["hero_evaporated_mol"] == pytest.approx(2.0)
    assert "notices" not in payload

    plain_output = tmp_path / "plain-leaderboard.json"
    assert leaderboard_module.main(
        [
            "--archive",
            str(archive.with_suffix(".jsonl")),
            "--run",
            str(run_path),
            "--engine",
            "openimcc",
            "--level",
            "group",
            "--format",
            "json",
            "--out",
            str(plain_output),
        ]
    ) == 0
    assert output.read_bytes() == plain_output.read_bytes()

    markdown_path = tmp_path / "leaderboard.md"
    assert leaderboard_module.main(
        [
            "--archive",
            str(archive),
            "--run",
            str(run_path),
            "--engine",
            "openimcc",
            "--level",
            "group",
            "--format",
            "md",
            "--out",
            str(markdown_path),
        ]
    ) == 0
    markdown = markdown_path.read_text(encoding="utf-8")
    assert "Total ranked rows: 1" in markdown
    assert markdown.count(
        "Engine note: `internal-analytical` is an empirical screening engine; "
        "its leaderboard results do not certify yields or phase claims."
    ) == 1

    plain_markdown_path = tmp_path / "plain-leaderboard.md"
    assert leaderboard_module.main(
        [
            "--archive",
            str(archive.with_suffix(".jsonl")),
            "--run",
            str(run_path),
            "--engine",
            "openimcc",
            "--level",
            "group",
            "--format",
            "md",
            "--out",
            str(plain_markdown_path),
        ]
    ) == 0
    assert markdown_path.read_bytes() == plain_markdown_path.read_bytes()

    csv_path = tmp_path / "leaderboard.csv"
    assert leaderboard_module.main(
        [
            "--archive",
            str(archive),
            "--run",
            str(run_path),
            "--engine",
            "openimcc",
            "--level",
            "row",
            "--format",
            "csv",
            "--out",
            str(csv_path),
        ]
    ) == 0
    csv_lines = csv_path.read_text(encoding="utf-8").splitlines()
    assert csv_lines[0] == "# total=1; limit=10; offset=0; refused_count=1"
    assert next(csv.reader(csv_lines[1:])) == [
        "rank",
        "observation_id",
        "source",
        "rail",
        "species",
        "engine",
        "T_K",
        "observed",
        "predicted",
        "residual",
        "unit",
        "flags",
    ]

