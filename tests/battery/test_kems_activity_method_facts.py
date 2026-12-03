"""Stolyarova 2021 KEMS method facts stay located and row-specific."""

from dataclasses import replace

from simulator.battery.enums import Quantity
from simulator.battery.migrate import REPO_ROOT, load_migrated_store
from simulator.battery.method_class_bands import select_method_class_band
from tests.battery import factories as F


SOURCE_ID = "stolyarova-2021-ti-al-kems-ru"
UNKNOWN = {"refusal": {"reason": "method_class_applicability_unknown"}}


def _activity_rows():
    _works, experiments, observations = load_migrated_store(
        REPO_ROOT, sources=(SOURCE_ID,)
    )
    rows = [
        observation
        for observation in observations.values()
        if observation.identity.quantity.is_value
        and observation.identity.quantity.value is Quantity.ACTIVITY
    ]
    return experiments, rows


def test_stolyarova_2021_located_method_facts_keep_real_rows_refused():
    experiments, rows = _activity_rows()
    tio2_rows = [row for row in rows if row.identity.species.formula == "TiO2"]
    al2o3_rows = [row for row in rows if row.identity.species.formula == "Al2O3"]
    assert len(tio2_rows) == 28
    assert len(al2o3_rows) == 26

    experiment = experiments[tio2_rows[0].experiment_id]
    calibration = experiment.apparatus.calibration
    for key, expected, page in (
        ("technique", "mass_spectrometry", 8),
        (
            "comparison",
            "multiple_cell_or_successive_pure_reference_sample",
            6,
        ),
        (
            "calcium_fluoride_reference_calibration",
            "precalibrated_against_calcium_fluoride_vapor_pressure",
            8,
        ),
    ):
        fact = calibration[key]
        assert fact.state.is_value and fact.state.value == expected
        assert fact.locator is not None and fact.locator.page == page
    assert "sensitivity" not in calibration
    assert calibration["comparison"].locator.note == (
        "В один отсек эффузионной камеры загружали изучаемый образец, "
        "а во второй ‒ образец сравнения, индивидуальный TiO2."
    )

    for observation in tio2_rows:
        row_experiment = experiments[observation.experiment_id]
        fact = observation.point_conditions["activity_method"]
        assert fact.state.is_value and fact.state.value == "direct_comparison"
        assert fact.locator is not None
        assert fact.locator.table == "3"
        assert fact.locator.equation == "10"
        assert "I(TiO2+)/I°(TiO2+)" in fact.locator.note
        assert "sensitivity" not in observation.point_conditions
        assert "sensitivity" not in row_experiment.conditions
        assert "sensitivity" not in row_experiment.apparatus.calibration
        assert select_method_class_band(
            observation, row_experiment
        ) == UNKNOWN

    al2o3_rows_22_to_28 = {
        observation.observation_id
        for observation in al2o3_rows
        if any(
            f"Al2O3_activity_row_{row_number:02d}" in observation.observation_id
            for row_number in range(22, 29)
        )
    }
    assert len(al2o3_rows_22_to_28) == 7

    for observation in al2o3_rows:
        if observation.observation_id in al2o3_rows_22_to_28:
            assert "activity_method" not in observation.point_conditions
        else:
            fact = observation.point_conditions["activity_method"]
            assert fact.state.is_value and fact.state.value == "gibbs_duhem_integration"
            assert fact.locator is not None and fact.locator.figure == "4"
        assert select_method_class_band(
            observation, experiments[observation.experiment_id]
        ) == UNKNOWN


def test_stolyarova_2021_activity_method_locator_mutation_refuses():
    experiments, rows = _activity_rows()
    observation = next(
        row
        for row in rows
        if row.identity.species.formula == "TiO2"
        and "TiO2_activity_row_01" in row.observation_id
    )
    experiment = experiments[observation.experiment_id]

    # Sensitivity is deliberately supplied only in memory to reach the eligible
    # branch; the paper's prior CaF2 calibration is not recorded as stable.
    calibration = {
        **experiment.apparatus.calibration,
        "sensitivity": F.located("stable", page=8, section="Test probe"),
    }
    probe_experiment = replace(
        experiment,
        apparatus=replace(experiment.apparatus, calibration=calibration),
    )
    assert select_method_class_band(observation, probe_experiment)["class_id"] == (
        "kems_direct_comparison_activity"
    )

    conditions = dict(observation.point_conditions)
    conditions["activity_method"] = replace(
        conditions["activity_method"], locator=None
    )
    mutated = replace(observation, point_conditions=conditions)
    assert select_method_class_band(mutated, probe_experiment) == UNKNOWN
