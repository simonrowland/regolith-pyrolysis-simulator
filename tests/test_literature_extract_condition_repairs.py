"""Regression coverage for corrected Markova-group extract conditions."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from pathlib import Path
import warnings

import yaml

import simulator.battery.migrate as battery_migrate
from simulator.battery.enums import Engine, NoticeKind, Rail, ValueKind
from simulator.battery.score import ScoreContext, score_store
from tests.battery.factories import migrate_one_extract

ROOT = Path(__file__).resolve().parents[1]
EXTRACTS = ROOT / "data/literature/extracts"
UY = EXTRACTS / "ulyanov-yakovlev-1981-basalt-isothermal-vacuum.yaml"
UN = EXTRACTS / "ulyanov-nazarov-1980-basalt-start-composition.yaml"
GH73 = EXTRACTS / "gibson-hubbard-1973-lunar-soils-volatilization.yaml"
NAGAHARA = EXTRACTS / "nagahara-1996-mgo-sio2-isothermal-evaporation.yaml"
NAGAHARA_CHARGES = (
    "sio2-60-wt-pct-start",
    "sio2-62-wt-pct-start",
    "sio2-64-wt-pct-start",
    "sio2-68-wt-pct-start",
)


def _document(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _experiment(document: dict, experiment_id: str) -> dict:
    return next(
        row for row in document["experiments"]
        if row["experiment_id"] == experiment_id
    )


def _migrate(path: Path):
    migrator = migrate_one_extract(ROOT, path, index={}, aliases={})
    migrator.finalize()
    result = migrator.result
    assert result.validation is not None
    assert result.validation.hard_issues == ()
    return result


def _typed_experiment(result, suffix: str):
    return next(
        row for row in result.experiments.values()
        if row.experiment_id.endswith(suffix)
    )


def _point_pressure(located) -> tuple[Decimal, bool]:
    assert located is not None
    assert located.state.is_value
    value = located.state.value
    assert value.kind is ValueKind.POINT
    return Decimal(value.point), value.approximate is True


def _score_builtin(
    result,
    rail: Rail | None,
    source: str,
    engine: Engine = Engine.INTERNAL_ANALYTICAL,
):
    context = ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations=result.observations,
        root=ROOT,
    )
    rows, _candidates = score_store(
        context,
        engines=(engine,),
        rail=rail,
    )
    reasons = Counter(
        str(row.refusal.detail.get("reason") or row.refusal.reason.value)
        for row in rows
        if row.refusal is not None
    )
    warnings.warn(
        f"{source}_AFTER={','.join(f'{key}:{value}' for key, value in sorted(reasons.items())) or 'none'};"
        f"rows={len(rows)};numeric={sum(row.numeric is not None for row in rows)};"
        f"refused={sum(row.refusal is not None for row in rows)}",
        UserWarning,
        stacklevel=1,
    )
    return rows, reasons


def test_uy_pressure_range_token_conversion_and_series_locator() -> None:
    document = _document(UY)
    experiment = _experiment(document, "basalt-isothermal-vacuum-figure1")
    assert experiment["pressure_range_as_published"] == "2×10^-5–8×10^-5 Torr"
    pressure = experiment["pressure_environment"]["total_pressure_Pa"]
    assert pressure["state"]["tag"] == "value"
    assert pressure["state"]["value"]["kind"] == "interval"
    locator = pressure["locator"]
    assert locator["page"] == 1
    assert locator["pdf_page_index"] == 0
    assert locator["published_page"] == 1106
    assert locator["section"] == "Technique"
    assert locator["line_range"] == "9"
    assert "2×10^-5–8×10^-5 Torr" in locator["note"]
    assert locator["source_sha256"] == (
        "38b0910ebf9e144f61b923398591832b53c2f8c6dc55231e7090d099e2d94ebf"
    )

    low, low_relation = battery_migrate.convert_pressure_to_pa(
        Decimal("2e-5"), "Torr"
    )
    high, high_relation = battery_migrate.convert_pressure_to_pa(
        Decimal("8e-5"), "Torr"
    )
    assert low_relation == high_relation == "Torr_to_Pa"
    assert low == Decimal("0.002666447368421052631578947368")
    assert high == Decimal("0.01066578947368421052631578947")
    assert Decimal(pressure["state"]["value"]["interval_low"]) == low
    assert Decimal(pressure["state"]["value"]["interval_high"]) == high

    result = _migrate(UY)
    migrated_pressure = _typed_experiment(
        result, "basalt-isothermal-vacuum-figure1"
    ).pressure_environment.total_pressure_Pa
    assert migrated_pressure.state.is_value
    assert migrated_pressure.state.value.kind is ValueKind.INTERVAL
    assert Decimal(migrated_pressure.state.value.interval_low) == low
    assert Decimal(migrated_pressure.state.value.interval_high) == high
    rows, reasons = _score_builtin(
        result, Rail.RESIDUE_COMPOSITION, "UY"
    )
    # Pin updated for the loss-indexed route: OpenIMCC predicts all 159 UY
    # rows; IA independently refuses them on its pressure-law exponent gate.
    assert len(rows) == 159
    assert reasons == {"residue_pressure_law_exponent_mismatch": 159}
    assert "total_pressure_not_stated" not in reasons
    openimcc_rows, openimcc_reasons = _score_builtin(
        result,
        Rail.RESIDUE_COMPOSITION,
        "UY OpenIMCC",
        engine=Engine.OPENIMCC,
    )
    assert len(openimcc_rows) == 159
    assert sum(row.numeric is not None for row in openimcc_rows) == 159
    assert openimcc_reasons == {}
    for row in (*rows, *openimcc_rows):
        assert any(
            notice.kind is NoticeKind.PRESSURE_PROVENANCE_UNKNOWN
            and "pressure_default_from_printed_range:" in notice.reason
            and f"low_Pa={low}" in notice.reason
            and f"high_Pa={high}" in notice.reason
            and "geometric_mean_Pa=" in notice.reason
            for notice in row.notices
        )


def test_experiment_pressure_ranges_have_structured_total_pressure() -> None:
    for path in sorted(EXTRACTS.glob("*.yaml")):
        document = _document(path)
        for experiment in document.get("experiments", ()):
            if "pressure_range_as_published" not in experiment:
                continue
            pressure = experiment["pressure_environment"]["total_pressure_Pa"]
            assert pressure["state"]["tag"] == "value", (
                path.name,
                experiment["experiment_id"],
            )
            assert pressure["state"]["value"]["kind"] == "interval", (
                path.name,
                experiment["experiment_id"],
            )


def test_un_pressure_recomputes_from_printed_equality() -> None:
    document = _document(UN)
    experiment = _experiment(document, "starting-basalt")
    pressure = experiment["pressure_environment"]["total_pressure_Pa"]
    assert experiment["pressure_as_published"] == "10^-8 atm"
    assert pressure["state"]["tag"] == "value"
    assert pressure["state"]["value"]["approximate"] is False
    assert pressure["locator"]["line_range"] == "9"
    assert "p=10^-8 atm" in pressure["locator"]["note"]
    expected, relation = battery_migrate.convert_pressure_to_pa(
        Decimal("1e-8"), "atm"
    )
    assert relation == "atm_to_Pa"
    assert Decimal(pressure["state"]["value"]["point"]) == expected
    assert expected == Decimal("0.00101325")

    result = _migrate(UN)
    migrated = _typed_experiment(result, "starting-basalt")
    assert _point_pressure(migrated.pressure_environment.total_pressure_Pa) == (
        expected,
        False,
    )
    assert not result.observations


def test_gh73_pressure_recomputes_and_preserves_oxygen_upper_bound() -> None:
    document = _document(GH73)
    experiment = _experiment(document, "sample-14163-alkali-ratio-runs")
    pressure = experiment["pressure_environment"]["total_pressure_Pa"]
    assert experiment["pressure_as_published"] == "total pressure 10^-6 Torr"
    assert pressure["state"]["tag"] == "value"
    assert pressure["state"]["value"]["approximate"] is False
    assert pressure["locator"]["line_range"] == "7"
    assert "10^-6 Torr" in pressure["locator"]["note"]
    expected, relation = battery_migrate.convert_pressure_to_pa(
        Decimal("1e-6"), "Torr"
    )
    assert relation == "Torr_to_Pa"
    assert Decimal(pressure["state"]["value"]["point"]) == expected
    assert experiment["oxygen_pressure_as_published"] == "pO2 <10^-10 atm"
    assert "fO2_control" not in experiment
    for species in document["species"].values():
        for observation in species["observations"]:
            for point in observation["values"]["series"]:
                oxygen = point["point_conditions"]["fO2_Pa"]
                assert oxygen["state"]["tag"] == "unknown"
                assert "upper bound" in oxygen["state"]["reason"]

    result = _migrate(GH73)
    migrated = _typed_experiment(result, "sample-14163-alkali-ratio-runs")
    assert _point_pressure(migrated.pressure_environment.total_pressure_Pa) == (
        expected,
        False,
    )
    rows, reasons = _score_builtin(result, None, "GH73")
    assert len(rows) == 7
    assert "quantity_unknown" in reasons
    assert "total_pressure_not_stated" not in reasons


def test_nagahara_all_charge_masses_recompute_and_clear_mass_refusal() -> None:
    document = _document(NAGAHARA)
    result = _migrate(NAGAHARA)
    expected, relation = battery_migrate.convert_mass_to_kg(
        Decimal("15"), "mg"
    )
    assert relation == "mg_to_kg"
    assert expected == Decimal("0.000015")

    for experiment_id in NAGAHARA_CHARGES:
        raw = _experiment(document, experiment_id)
        assert raw["sample_mass_as_published"] == "about 15 mg"
        mass = raw["sample"]["mass_kg"]
        assert mass["state"]["tag"] == "value"
        assert mass["state"]["value"]["approximate"] is True
        assert Decimal(mass["state"]["value"]["point"]) == expected
        assert mass["locator"]["page"] == 1
        assert mass["locator"]["pdf_page_index"] == 0
        assert mass["locator"]["published_page"] == 927
        assert mass["locator"]["section"] == "Methods"
        assert "about 15 mg" in mass["locator"]["note"]

        typed = _typed_experiment(result, experiment_id)
        assert typed.sample.mass_kg is not None
        assert typed.sample.mass_kg.state.is_value
        value = typed.sample.mass_kg.state.value
        assert value.kind is ValueKind.POINT
        assert Decimal(value.point) == expected
        assert value.approximate is True

    rows, reasons = _score_builtin(
        result, Rail.RESIDUE_COMPOSITION, "Nagahara"
    )
    assert len(rows) == 18
    assert "sample_mass_not_stated" not in reasons
