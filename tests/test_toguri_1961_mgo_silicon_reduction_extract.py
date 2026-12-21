from __future__ import annotations

import math
from dataclasses import replace
from decimal import Decimal

import pytest
import yaml

from simulator.battery.enums import (
    Engine,
    Quantity,
    Rail,
    ResidualStatus,
    UncertaintyKind,
    ValueKind,
)
from simulator.battery.identity import celsius_to_kelvin
from simulator.battery.migrate import REPO_ROOT
from simulator.battery.residue import _mass_loss_method_for_prediction
from simulator.battery.score import (
    FLAGGED_STRATUM_MASS_LOSS_ASSUMPTION,
    ScoreContext,
    flagged_strata,
    residual_key_slots,
    score_store,
)
from simulator.battery.validate import validate_corpus
from simulator.yaml_cache import YAML12SafeLoader, yaml_mapping_source_issues
from tests.battery.test_migrate import _migrate_real_extract


EXTRACT_NAME = "toguri-1961-mgo-silicon-reduction.yaml"
EXTRACT = REPO_ROOT / "data/literature/extracts" / EXTRACT_NAME
CSV_PATH = "tables/toguri-1961-mgo-silicon-reduction/fig3-yield-vs-temperature.csv"
CURVES = (
    (
        "A",
        10,
        "2-8",
        ((1155, "0.2"), (1240, "3.4"), (1255, "4.2"), (1280, "4.6"),
         (1335, "13.6"), (1395, "18.4"), (1460, "28.7")),
    ),
    (
        "B",
        20,
        "9-15",
        ((1155, "0.6"), (1240, "6.0"), (1255, "7.0"), (1280, "8.7"),
         (1335, "22.3"), (1395, "28.3"), (1460, "37.3")),
    ),
    (
        "C",
        30,
        "16-22",
        ((1155, "1.4"), (1240, "8.1"), (1255, "8.9"), (1280, "12.0"),
         (1335, "28.9"), (1395, "34.1"), (1460, "40.6")),
    ),
)


@pytest.fixture(scope="module")
def toguri_result(tmp_path_factory):
    result = _migrate_real_extract(
        tmp_path_factory.mktemp("toguri-figure3-migration"), EXTRACT_NAME
    )
    return result


def _mass_loss_observations(result):
    return {
        observation.locator.line_range: observation
        for observation in result.observations.values()
        if observation.source_id == "toguri-1961-mgo-silicon-reduction"
        and observation.locator is not None
        and observation.locator.source_path == CSV_PATH
        and observation.locator.line_range in {str(line) for line in range(2, 23)}
        and observation.identity.quantity.is_value
        and observation.identity.quantity.value is Quantity.MASS_LOSS_FRACTION
    }


def _assert_silicothermic_prediction_is_flagged(residual) -> None:
    assert residual.numeric is not None
    assert residual.status in {
        ResidualStatus.MATCH,
        ResidualStatus.MISMATCH,
        ResidualStatus.NO_BAND,
    }
    assert any(
        "silicothermic_reduction_not_modelled" in notice.reason
        for notice in residual.notices
    )
    remainder_notices = [
        notice
        for notice in residual.notices
        if "uncharacterized_remainder_treated_nonvolatile" in notice.reason
    ]
    assert len(remainder_notices) == 1
    assert "mass_fraction=0.00594" in remainder_notices[0].reason
    assert FLAGGED_STRATUM_MASS_LOSS_ASSUMPTION in flagged_strata(residual.notices)


def test_reaction_context_and_undigitized_figures_remain_context_only(
    toguri_result,
) -> None:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    curve_experiments = [
        experiment
        for experiment in document["experiments"]
        if experiment["experiment_id"].startswith("toguri_1961_figure3_curve_")
    ]
    migrated_experiments = {
        experiment.experiment_id.rsplit("::", 1)[-1]: experiment
        for experiment in toguri_result.experiments.values()
    }
    assert len(curve_experiments) == 3
    for experiment in curve_experiments:
        composition = experiment["sample"]["initial_composition"]["state"]["value"]
        assert composition["basis"] == "printed_phase_composition"
        assert composition["components"] == [["MgO", "82"], ["Si", "17.406"]]
        assert "Derived charge Si" in composition["analysis_selection_rule"]
        assert "uncharacterized" in composition["analysis_selection_rule"]
        migrated_composition = migrated_experiments[
            experiment["experiment_id"]
        ].sample.initial_composition.state.value
        assert migrated_composition.analysis_selection_rule.startswith(
            "Derived charge Si"
        )
    context = document["species"]["SiO2"]["context"]
    by_id = {item["observation_id"]: item for item in context}

    table = by_id["toguri_1961_table1_calculated_reaction_thermodynamics"]
    reactions = table["values"]["reactions"]
    assert [item["equation"] for item in reactions] == ["IV", "V", "VII"]
    assert [item["delta_G_as_printed"] for item in reactions] == [
        "47.8 kcal/mole Si",
        "44.9 kcal/mole Si",
        "-27.0 kcal/mole MgO",
    ]
    assert [item["equilibrium_P_SiO_as_printed"] for item in reactions] == [
        "3.26 × 10^-1 mm Hg",
        "2.27 × 10^-1 mm Hg",
        "1.18 × 10^-1 mm Hg",
    ]
    assert table["locator"]["pdf_page_index"] == 5

    conditions = by_id["toguri_1961_experimental_conditions"]["values"]
    assert conditions["degassing_temperature_C"] == 750
    assert conditions["degassing_locator"]["pdf_page_index"] == 2
    assert conditions["degassing_duration_min"] == 10
    assert conditions["degassing_duration_locator"]["pdf_page_index"] == 2
    assert conditions["time_to_reach_operating_temperature_min"] == [2, 5]
    assert conditions["heat_up_locator"]["pdf_page_index"] == 2
    assert conditions["system_pressure_during_run"]["locator"][
        "pdf_page_index"
    ] == 2

    residue = by_id["toguri_1961_measured_residue_xrd_phases"]
    assert residue["locator"]["pdf_page_index"] == 5
    assert residue["values"]["below_1280C"]["phases"] == [
        "MgO",
        "Mg2SiO4",
        "Si",
    ]
    assert residue["values"]["above_1280C"]["phases"] == ["MgO", "Mg2SiO4"]

    dissociation = by_id["toguri_1961_measured_mg2si_dissociation"]
    assert dissociation["locator"]["pdf_page_index"] == 6
    assert dissociation["values"]["added_Mg2Si_dissociation"] == {
        "temperature_C": 1100,
        "atmosphere": "vacuum",
        "reaction_as_printed": "Mg2Si = 2Mg(g) + Si",
        "result": "complete dissociation",
        "verification": "X-ray diffraction",
    }
    assert dissociation["values"]["replacement_of_silicon_with_Mg2Si"][
        "reaction_rate_change"
    ] == "none"
    assert dissociation["values"]["reaction_residue"][
        "magnesium_silicides_present"
    ] is False

    quoted = by_id["toguri_1961_quoted_silicon_vapor_pressure"]["values"]
    assert quoted["method_class"] == quoted["evidence_class"] == "quoted_attributed"
    assert quoted["value"]["approximate"] is True

    figures = [item for item in context if item["type"] == "figure_only"]
    assert [item["locator"]["figure"] for item in figures] == ["1", "2", "3", "4"]
    assert [item["locator"]["pdf_page_index"] for item in figures] == [1, 2, 3, 4]
    assert [len(item["values"]["series"]) for item in figures] == [0, 8, 3, 1]
    for index, figure in enumerate(figures):
        values = figure["values"]
        if index == 2:
            assert "digitized" in values["digitisation"]
            assert "points" not in values
        else:
            assert values["digitisation"] == "deferred to a figure pass"
            assert "points" not in values
        assert all(series["marker_count"] >= 0 for series in values["series"])
    assert [
        series["marker_count"] for series in figures[1]["values"]["series"]
    ] == [9, 9, 9, 9, 9, 9, 8, 0]
    assert [
        series["marker_count"] for series in figures[2]["values"]["series"]
    ] == [7, 7, 7]

    observations = document["species"]["MgO"]["observations"]
    assert len(observations) == 3
    assert [len(row["values"]["points"]) for row in observations] == [7, 7, 7]
    assert [row["locator"]["line_range"] for row in observations] == [
        "2-8",
        "9-15",
        "16-22",
    ]
    for row in observations:
        assert row["uncertainty"]["kind"] == "derived"
        assert row["uncertainty"]["value"] == "0.005"
        assert row["uncertainty"]["basis"] == "absolute_fraction_of_initial_mass"
        assert "verbatim" not in row["uncertainty"]
        assert row["provenance"]["digitization"][
            "uncertainty_origin"
        ] == "derived_digitizer_estimate_not_printed"
        assert row["provenance"]["digitization"][
            "temperature_read_uncertainty_C"
        ] == 5
        assert row["provenance"]["digitization"][
            "weight_loss_read_uncertainty_pct_point"
        ] == 0.5
        for point in row["values"]["points"]:
            assert "marker" not in point
            assert "temperature_K" not in point["point_conditions"]
            assert point["locator"]["source_path"] == CSV_PATH
            assert point["point_conditions"]["duration_min"]["locator"][
                "source_path"
            ] == CSV_PATH

    fidelity_samples = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))[
        "fidelity_samples"
    ]
    assert len(fidelity_samples) == 63
    samples_by_path = {sample["path"]: sample for sample in fidelity_samples}
    assert len(samples_by_path) == 63
    for curve, _duration_min, _line_range, points in CURVES:
        observation_id = f"toguri_1961_figure3_curve_{curve}_mass_loss_fraction"
        for point_index, (temperature_C, mass_loss_pct) in enumerate(points):
            point_path = (
                f"species.MgO.observations[{observation_id}]"
                f".values.points[{point_index}]"
            )
            for suffix, expected in (
                ("T_C", temperature_C),
                ("mass_loss_pct", float(mass_loss_pct)),
                (
                    "point_conditions.duration_min.state.value",
                    _duration_min,
                ),
            ):
                sample = samples_by_path[f"{point_path}.{suffix}"]
                assert sample["value"] == expected
                assert sample["locator"]["source_path"] == CSV_PATH
                assert sample["reviewed_by"] == "w1212yieldts"

    source = EXTRACT.read_text(encoding="utf-8")
    loader = YAML12SafeLoader(source)
    try:
        node = loader.get_single_node()
        assert node is not None
        assert yaml_mapping_source_issues(source) == []
        loader.construct_document(node)
    finally:
        loader.dispose()

    observations_by_line = _mass_loss_observations(toguri_result)
    assert set(observations_by_line) == {str(line) for line in range(2, 23)}
    for curve, duration_min, line_range, points in CURVES:
        first_line, last_line = (int(part) for part in line_range.split("-"))
        curve_observations = [
            observations_by_line[str(line)]
            for line in range(first_line, last_line + 1)
        ]
        digitizer_locator = curve_observations[0].provenance["digitization"][
            "read_method_locator"
        ]
        assert digitizer_locator == {
            "page": 4,
            "published_page": 543,
            "pdf_page_index": 3,
            "figure": "3",
        }
        assert all(
            observation.provenance["series_id"]
            == f"toguri_1961_figure3_curve_{curve}_{duration_min}min"
            for observation in curve_observations
        )
        assert all(
            observation.point_conditions["duration_min"].state.value
            == Decimal(duration_min)
            for observation in curve_observations
        )
        for point_index, (observation, (temperature_C, mass_loss_pct)) in enumerate(
            zip(curve_observations, points, strict=True)
        ):
            assert observation.value.kind is ValueKind.POINT
            assert observation.value.point == Decimal(mass_loss_pct) / 100
            assert observation.identity.temperature_K.value == celsius_to_kelvin(
                Decimal(temperature_C)
            )
            assert observation.locator.line_range == str(first_line + point_index)
            assert observation.uncertainty.kind is UncertaintyKind.DERIVED
            assert observation.uncertainty.value == Decimal("0.005")
            assert observation.uncertainty.basis == "absolute_fraction_of_initial_mass"
            assert observation.uncertainty.derivation.relation == (
                "toguri_1961_figure3_digitizer_y_read_uncertainty_to_fraction"
            )
            assert (
                observation.point_conditions["duration_min"].locator.source_path
                == CSV_PATH
            )

    validation = validate_corpus(
        toguri_result.works,
        toguri_result.experiments,
        toguri_result.observations,
        residuals=None,
    )
    assert validation.hard_issues == (), validation.hard_issues


def test_toguri_figure3_points_score_with_flagged_silicothermic_extension(
    toguri_result,
) -> None:
    observations = _mass_loss_observations(toguri_result)

    for observation in observations.values():
        decision = _mass_loss_method_for_prediction(
            toguri_result.experiments[observation.experiment_id], observation=observation
        )
        assert decision.regime == "free_molecular"
        assert decision.total_pressure_Pa == pytest.approx(0.133322)
        assert decision.carrier_gas is None and decision.carrier_pressure_Pa == 0.0
        assert decision.buffered_fO2_log is None
        assert "method_bridge_vacuum_chamber_as_langmuir" in decision.assumption
        assert all("DP-010" not in flag for flag in decision.flags)
    engines = (Engine.INTERNAL_ANALYTICAL, Engine.OPENIMCC)
    context = ScoreContext(
        works=toguri_result.works,
        experiments=toguri_result.experiments,
        observations={
            observation.observation_id: observation
            for observation in observations.values()
        },
        root=REPO_ROOT,
    )
    residuals, _candidates = score_store(
        context,
        engines=engines,
        rail=Rail.PYROLYSIS_YIELD,
    )
    assert len(residuals) == len(observations) * len(engines)
    assert len({residual.key for residual in residuals}) == len(residuals)
    for residual in residuals:
        assert Engine(residual_key_slots(residual.key)[2]) in engines
        assert residual.numeric is not None, (
            residual.key,
            residual.status.value,
            None
            if residual.refusal is None
            else (
                residual.refusal.detail.get("reason"),
                residual.refusal.detail.get("detail"),
            ),
            tuple(notice.reason for notice in residual.notices),
        )
        _assert_silicothermic_prediction_is_flagged(residual)

    for engine in engines:
        engine_residuals = [
            residual
            for residual in residuals
            if Engine(residual_key_slots(residual.key)[2]) is engine
        ]
        counts = {
            "numeric": sum(
                residual.numeric is not None for residual in engine_residuals
            ),
            "match": sum(
                residual.status is ResidualStatus.MATCH
                for residual in engine_residuals
            ),
            "mismatch": sum(
                residual.status is ResidualStatus.MISMATCH
                for residual in engine_residuals
            ),
            "no_band": sum(
                residual.status is ResidualStatus.NO_BAND
                for residual in engine_residuals
            ),
            "refusal": sum(
                residual.numeric is None for residual in engine_residuals
            ),
        }
        assert len(engine_residuals) == len(observations)
        assert counts == {
            "numeric": len(observations),
            "match": 0,
            "mismatch": 0,
            "no_band": len(observations),
            "refusal": 0,
        }
        print(f"Toguri {engine.value}: {counts}")


def test_remainder_contract_fails_under_renormalization_mutation(
    monkeypatch,
    toguri_result,
) -> None:
    import simulator.battery.residue as residue

    observation = _mass_loss_observations(toguri_result)["2"]
    experiment = toguri_result.experiments[observation.experiment_id]
    composition = experiment.sample.initial_composition.state.value
    weights = {name: float(amount) for name, amount in composition.components}
    original = residue._mass_loss_initial_inventory_mol

    def assert_remainder_contract():
        inventory, remainder_flag = residue._mass_loss_initial_inventory_mol(
            weights, 0.030, observation=observation
        )
        admitted_mass_kg = math.fsum(
            amount * residue._formula_terms(name)[1]
            for name, amount in inventory.items()
        )
        assert admitted_mass_kg == pytest.approx(0.030 * 0.99406)
        assert remainder_flag is not None
        assert "uncharacterized_remainder_treated_nonvolatile" in remainder_flag
        assert "mass_fraction=0.00594" in remainder_flag

    assert_remainder_contract()

    def normalize_to_listed_components(wt_pct, sample_mass_kg, *, observation=None):
        return original(wt_pct, sample_mass_kg)

    monkeypatch.setattr(
        residue, "_mass_loss_initial_inventory_mol", normalize_to_listed_components
    )
    with pytest.raises(AssertionError):
        assert_remainder_contract()


def test_silicothermic_flag_removal_fails_the_prediction_contract(
    monkeypatch,
    toguri_result,
) -> None:
    import simulator.battery.residue as residue

    observation = _mass_loss_observations(toguri_result)["2"]
    experiment = toguri_result.experiments[observation.experiment_id]

    def assert_silicothermic_flag():
        decision = residue._mass_loss_method_for_prediction(
            experiment,
            observation=observation,
        )
        assert any(
            flag.startswith("mass_loss_method_assumption:")
            and "silicothermic_reduction_not_modelled" in flag
            for flag in decision.flags
        )

    assert_silicothermic_flag()
    original = residue._mass_loss_method_for_prediction

    def without_silicothermic_flag(*args, **kwargs):
        decision = original(*args, **kwargs)
        return replace(
            decision,
            flags=tuple(
                flag
                for flag in decision.flags
                if "silicothermic_reduction_not_modelled" not in flag
            ),
        )

    monkeypatch.setattr(
        residue,
        "_mass_loss_method_for_prediction",
        without_silicothermic_flag,
    )
    with pytest.raises(AssertionError):
        assert_silicothermic_flag()
