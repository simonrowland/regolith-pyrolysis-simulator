from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import math

import pytest

import simulator.battery.migrate as migrate_module
import simulator.battery.score as score_module
from simulator.battery.enums import (
    Engine,
    MethodToken,
    MetricOperation,
    NoticeKind,
    Quantity,
    RefusalReason,
    ResidualStatus,
    SourceRelation,
    ValueKind,
)
from simulator.battery.migrate import (
    LITERATURE,
    Migrator,
    load_migrated_store,
    load_yaml,
    sample_from_equipment,
    select_declared_source,
)
from simulator.battery.records import (
    INITIAL_CHARGE_ONLY_PROXY_FLAG,
    Apparatus,
    ApparatusGeometry,
    Located,
    Locator,
    Notice,
    State,
    Value,
)
from simulator.battery.residue import (
    _duration_seconds_with_source,
    _initial_oxide_wt_percent,
    _mass_loss_area_inputs,
    _mass_loss_method_for_prediction,
)
from simulator.battery.score import (
    FLAGGED_STRATUM_MASS_LOSS_ASSUMPTION,
    FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
    QUANTITY_METRIC,
    blocking_qualifications,
    compile_residual,
    flagged_strata,
    load_score_context,
    predict_with_engine,
    quantity_token,
)

pytestmark = pytest.mark.usefixtures("_close_openimcc_worker_between_tests")


@pytest.fixture
def without_sourced_alpha_context(monkeypatch):
    """Exercise d-460 even when the extraction offer is overlaid by CI."""
    original = score_module.load_yaml

    def load_without_fits(path):
        document = original(path)
        if path.name in {
            "kems-010-richter-2007.yaml",
            "kems-015-hashimoto-1983.yaml",
            "kems-026-markova-1984.yaml",
        }:
            document = deepcopy(document)
            for block in document.get("species", {}).values():
                block["context"] = [
                    row for row in block.get("context", ())
                    if not isinstance(row.get("values"), dict)
                    or "alpha_form" not in row["values"]
                ]
        return document

    monkeypatch.setattr(score_module, "load_yaml", load_without_fits)


@pytest.fixture
def unity_alpha_records(monkeypatch):
    import simulator.battery.residue as residue

    records = []
    original = residue._assumed_unity_alpha_channel

    def capture(species, parent_oxide, alpha_source, **kwargs):
        channel, record = original(
            species, parent_oxide, alpha_source, **kwargs
        )
        records.append(record)
        return channel, record

    monkeypatch.setattr(residue, "_assumed_unity_alpha_channel", capture)
    return records


def _assert_preheat_after_unity_alpha(prediction, records) -> None:
    magnesium = [record for record in records if record["channel"] == "Mg"]
    assert magnesium
    assert all(record["alpha_assumed"] is True for record in magnesium)
    assert all(record["alpha_value"] == 1.0 for record in magnesium)
    assert all(
        record["alpha_source"] == "assumed evaporation alpha=1.0; not measured"
        for record in magnesium
    )
    assert prediction.value is None
    assert prediction.refusal_reason is RefusalReason.UNDERDETERMINED_APPARATUS
    assert prediction.refusal_detail["reason"] == "preheat_bound_not_negligible"


@pytest.fixture(scope="module")
def fresh_mass_loss_extracts():
    richter = Migrator()
    richter._migrate_extract(LITERATURE / "extracts" / "kems-010-richter-2007.yaml")
    markova = Migrator()
    markova._migrate_extract(LITERATURE / "extracts" / "kems-026-markova-1984.yaml")
    return richter.result, markova.result


@pytest.fixture(scope="module")
def mass_loss_rows():
    _works, experiments, observations = load_migrated_store(
        sources=("kems-010-richter-2007", "kems-026-markova-1984")
    )
    richter = next(
        row
        for row in observations.values()
        if row.source_id == "kems-010-richter-2007"
        and quantity_token(row.identity) is Quantity.MASS_LOSS_FRACTION
        and row.observation_id.endswith("R-11::T=2073.15:row=r-11:h=0d649fba8fb2")
    )
    richter_r14 = next(
        row
        for row in observations.values()
        if row.source_id == "kems-010-richter-2007"
        and quantity_token(row.identity) is Quantity.MASS_LOSS_FRACTION
        and "R-14::T=2073.15:row=r-14:" in row.observation_id
    )
    markova = next(
        row
        for row in observations.values()
        if row.source_id == "kems-026-markova-1984"
        and quantity_token(row.identity) is Quantity.MASS_LOSS_FRACTION
    )
    return (
        richter,
        experiments[richter.experiment_id],
        markova,
        experiments[markova.experiment_id],
        richter_r14,
        experiments[richter_r14.experiment_id],
    )


def test_unknown_mass_loss_method_uses_flagged_langmuir_default(mass_loss_rows) -> None:
    from simulator.battery.residue import _mass_loss_method_for_prediction

    _richter, experiment, *_ = mass_loss_rows
    decision = _mass_loss_method_for_prediction(replace(experiment, method=None))

    assert decision.method == MethodToken.LANGMUIR_FREE_EVAPORATION.value
    assert decision.assumption is not None
    assert decision.assumption.startswith("mass_loss_method_assumption:")
    assert "kinetic upper bound" in decision.assumption
    assert "Hertz-Knudsen" in decision.assumption
    assert "no Clausing factor" in decision.assumption
    assert "no gas film" in decision.assumption


def test_yang_tga_bridge_uses_each_located_hold_carrier() -> None:
    source_id = "yang-teng-seetharaman-2012-vanadium-evaporation"
    _works, experiments, observations = load_migrated_store(sources=(source_id,))
    expected = {
        "yang_2012_results_oxygen_mass_loss_fraction": "O2",
        "yang_2012_results_air_mass_loss_fraction": "N2",
        "yang_2012_results_co2_mass_loss_fraction": "CO2",
    }
    rows = {
        row.observation_id.rsplit("::", maxsplit=1)[-1]: row
        for row in observations.values()
        if row.source_id == source_id
        and row.observation_id.rsplit("::", maxsplit=1)[-1] in expected
    }
    assert set(rows) == set(expected)

    for observation_id, carrier_gas in expected.items():
        row = rows[observation_id]
        experiment = experiments[row.experiment_id]
        assert not experiment.pressure_environment.sweep_gas.state.is_value
        decision = _mass_loss_method_for_prediction(
            experiment,
            observation=row,
            temperature_K=1873.0,
        )
        assert decision.carrier_gas == carrier_gas
        assert decision.carrier_pressure_Pa == 101325.0
        assert decision.species_backpressure_Pa == 0.0
        assert any(
            "mass_loss_carrier_from_located_row_atmosphere" in flag
            for flag in decision.flags
        )

        if carrier_gas == "O2":
            expected_log_fO2 = math.log10(101325.0 / 100000.0)
        elif carrier_gas == "N2":
            expected_log_fO2 = math.log10(0.21 * 101325.0 / 100000.0)
            assert any("carrier_air_as_n2_transport" in flag for flag in decision.flags)
        else:
            from simulator.chemistry.offgas_fo2 import co2_dissociation_partials_bar

            dissociation = co2_dissociation_partials_bar(
                1873.0, 101325.0 / 100000.0, 0.0
            )
            expected_log_fO2 = math.log10(dissociation["p_O2_bar"])
            assert any(
                "co2_dissociation_equilibrium_assumption_unverified" in flag
                for flag in decision.flags
            )
        assert decision.buffered_fO2_log == pytest.approx(expected_log_fO2)


def test_knudsen_mass_loss_method_is_not_defaulted_to_langmuir(mass_loss_rows) -> None:
    from simulator.battery.residue import (
        ResidueInventoryRefusal,
        _mass_loss_method_for_prediction,
    )

    _richter, _richter_experiment, _markova, experiment, *_ = mass_loss_rows
    with pytest.raises(ResidueInventoryRefusal) as raised:
        _mass_loss_method_for_prediction(experiment)

    assert raised.value.reason == "residue_method_unsupported"


def test_mass_loss_assumption_notices_are_flagged_and_oxygen_stays_clean() -> None:
    assumption_notices = (
        Notice(
            kind=NoticeKind.FALLBACK,
            affected_quantities=(Quantity.MASS_LOSS_FRACTION,),
            reason="mass_loss_method_assumption: default=langmuir_free_evaporation",
            origin="test",
        ),
        Notice(
            kind=NoticeKind.FALLBACK,
            affected_quantities=(Quantity.MASS_LOSS_FRACTION,),
            reason="mass_loss_schedule_assumption: inferred printed-table schedule",
            origin="test",
        ),
        Notice(
            kind=NoticeKind.PRESSURE_PROVENANCE_UNKNOWN,
            affected_quantities=(Quantity.MASS_LOSS_FRACTION,),
            reason="residual assumes 1e-06 bar",
            origin="test",
        ),
    )
    assert flagged_strata(assumption_notices) == (
        FLAGGED_STRATUM_MASS_LOSS_ASSUMPTION,
    )
    assert blocking_qualifications(
        Quantity.MASS_LOSS_FRACTION, assumption_notices
    ) == assumption_notices
    assert score_module._headline_payload_admits(
        {
            "rail": "mass-loss",
            "notices": [
                {
                    "kind": notice.kind.value,
                    "reason": notice.reason,
                    "affected_quantities": [
                        quantity.value for quantity in notice.affected_quantities
                    ],
                }
                for notice in assumption_notices
            ],
        },
        tier="compilation",
    ) is False

    oxygen_notice = Notice(
        kind=NoticeKind.FALLBACK,
        affected_quantities=(Quantity.MASS_LOSS_FRACTION,),
        reason="mass_loss_oxygen_escape_assumption: stoichiometric coproduct",
        origin="test",
    )
    assert flagged_strata((oxygen_notice,)) == ()
    assert score_module._headline_payload_admits(
        {
            "rail": "mass-loss",
            "notices": [{
                "kind": oxygen_notice.kind.value,
                "reason": oxygen_notice.reason,
                "affected_quantities": ["mass_loss_fraction"],
            }],
        },
        tier="compilation",
    ) is True


def test_missing_mass_loss_pressure_reuses_score_default_and_notice(mass_loss_rows) -> None:
    from simulator.battery.residue import _mass_loss_total_pressure_from_score

    row, *_ = mass_loss_rows
    observation = replace(
        row,
        identity=replace(row.identity, total_pressure_Pa=None),
    )
    pressure_pa, notice, flag = _mass_loss_total_pressure_from_score(observation)

    assert pressure_pa == pytest.approx(0.1)
    assert notice is not None
    assert notice.kind is NoticeKind.PRESSURE_PROVENANCE_UNKNOWN
    assert notice.affected_quantities == (Quantity.MASS_LOSS_FRACTION,)
    assert notice.origin == "score:predict_with_engine"
    assert "1e-06 bar" in notice.reason
    assert flag == f"mass_loss_total_pressure_assumption: {notice.reason}"


def _richter_rep5_run(experiment):
    """Add exact R-11 mass and starting area printed in rep5's Table 1 row."""
    locator = experiment.locator
    area = Located(
        State.of(Value(ValueKind.POINT, point=Decimal("0.0000913"))), locator
    )
    sample = replace(
        experiment.sample,
        mass_kg=Located(
            State.of(Value(ValueKind.POINT, point=Decimal("0.0001904"))), locator
        ),
    )
    apparatus = experiment.apparatus or Apparatus()
    geometry = apparatus.geometry or ApparatusGeometry()
    apparatus = replace(
        apparatus,
        geometry=replace(geometry, exposed_area_m2=area),
    )
    return replace(
        experiment,
        method=State.of(MethodToken.LANGMUIR_FREE_EVAPORATION),
        sample=sample,
        apparatus=apparatus,
    )


def _extract_mass_loss_selection(source_id: str, observation_id: str):
    document = load_yaml(LITERATURE / "extracts" / f"{source_id}.yaml")
    assert isinstance(document, dict)
    for block in (document.get("species") or {}).values():
        for observation in block.get("observations") or ():
            if observation.get("observation_id") == observation_id:
                return select_declared_source(
                    Quantity.MASS_LOSS_FRACTION,
                    observation.get("units"),
                    observation.get("values"),
                )
    raise AssertionError(f"source observation not found: {source_id}/{observation_id}")


def test_markova_scoring_preset_clears_duration_refusal_with_flag(
    fresh_mass_loss_extracts
) -> None:
    _richter_result, markova_result = fresh_mass_loss_extracts
    point_id = (
        "kems-026-markova-1984::markova_1984_table2_residual_melt_"
        "VI_lherzolite::mass_loss_fraction::T=2564.15:h=c7b563f6bfa5"
    )
    selected_rows = [
        row
        for row in markova_result.observations.values()
        if row.observation_id == point_id
        and row.experiment_id.endswith("::VI")
        and quantity_token(row.identity) is Quantity.MASS_LOSS_FRACTION
        and row.point_conditions.get("duration_h") is not None
        and row.point_conditions["duration_h"].state.is_value
    ]
    assert len(selected_rows) == 1
    markova = selected_rows[0]
    assert markova.observation_id == point_id
    markova_experiment = markova_result.experiments[markova.experiment_id]
    temperature = markova.identity.temperature_K
    assert temperature is not None and temperature.is_value
    preset_experiment = score_module._markova_mass_loss_schedule_preset(
        markova_experiment,
        markova,
        load_yaml(LITERATURE / "extracts" / "kems-026-markova-1984.yaml"),
        float(temperature.value),
    )
    assert preset_experiment is not None
    setpoints = preset_experiment.thermal_schedule.setpoints_and_holds
    assert setpoints[-1].temperature_K.state.value.point == Decimal("2564.15")

    step_duration = markova.point_conditions["duration_h"]
    assert step_duration.state.value == Decimal("0.25")
    assert step_duration.locator.note == "15 minutes for each printed temperature step."

    prediction = predict_with_engine(
        Engine.OPENIMCC,
        markova,
        experiment=markova_experiment,
    )

    assert prediction.refusal_detail is not None
    assert prediction.refusal_detail["reason"] == "sample_mass_not_stated"
    assert prediction.refusal_detail["duration_s"] == 9900.0
    assert "scoring_preset.markova_1984_step_schedule" in prediction.refusal_detail[
        "duration_source"
    ]
    assert any(
        notice.kind is NoticeKind.FALLBACK
        and notice.reason.startswith("mass_loss_schedule_assumption:")
        for notice in prediction.notices
    )
    assert _initial_oxide_wt_percent(markova_experiment.sample) == pytest.approx(
        {"SiO2": 44.02, "Al2O3": 4.56, "FeO": 8.04, "MgO": 36.44, "CaO": 6.95},
        abs=0.01,
    )


@pytest.mark.parametrize(
    ("sample_id", "expected"),
    (
        (
            "VI",
            {"SiO2": 44.02, "Al2O3": 4.56, "FeO": 8.04, "MgO": 36.44, "CaO": 6.95},
        ),
        (
            "V",
            {"SiO2": 52.32, "Al2O3": 19.13, "FeO": 9.37, "MgO": 6.25, "CaO": 12.93},
        ),
    ),
)
def test_markova_printed_t0_charge_is_accepted_and_requires_run_temperature(
    fresh_mass_loss_extracts, sample_id, expected
) -> None:
    _richter_result, markova_result = fresh_mass_loss_extracts
    rows = [
        row
        for row in markova_result.observations.values()
        if row.experiment_id.endswith(f"::{sample_id}")
        and quantity_token(row.identity) is Quantity.MASS_LOSS_FRACTION
        and row.value.point == 0
    ]
    assert len(rows) == 1
    row = rows[0]
    experiment = markova_result.experiments[row.experiment_id]

    assert _initial_oxide_wt_percent(experiment.sample) == pytest.approx(
        expected, abs=0.01
    )
    duration_s, duration_source = _duration_seconds_with_source(experiment, row)
    assert duration_s is None
    assert "published_page=510" in duration_source
    assert (
        "15 minutes for each printed temperature step." not in duration_source
    )
    prediction = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
    assert prediction.refusal_detail["reason"] == "temperature_not_stated"


def test_untyped_richter_final_map_never_becomes_initial(mass_loss_rows) -> None:
    _richter, _experiment, _markova, _markova_experiment, r14, r14_experiment = (
        mass_loss_rows
    )
    printed = r14_experiment.sample.printed_composition
    assert printed is not None and printed.state.is_value
    final_map = printed.state.value
    untyped_sample = sample_from_equipment(
        {},
        values={"composition_wt_pct": final_map},
        locator=Locator(
            table="1",
            paragraph="R-14 final-state composition",
            note="post-run after evaporation",
        ),
    )

    assert untyped_sample.initial_composition is None
    prediction = predict_with_engine(
        Engine.OPENIMCC,
        r14,
        experiment=replace(r14_experiment, sample=untyped_sample),
    )
    assert prediction.refusal_detail["reason"] == "initial_composition_not_stated"


@pytest.mark.parametrize(
    ("label", "locator", "extract_comment"),
    (
        (
            "table_header",
            {"table": "1: composition after evaporation"},
            None,
        ),
        (
            "caption",
            {"paragraph": "Caption: final residual melt composition"},
            None,
        ),
        (
            "extract_comment",
            {"table": "1"},
            "The composition is the final residue after evaporation.",
        ),
        ("no_role", {"table": "1"}, None),
    ),
)
def test_finalize_never_promotes_untyped_observation_map_to_initial(
    label, locator, extract_comment, monkeypatch
) -> None:
    source = LITERATURE / "extracts" / "kems-010-richter-2007.yaml"
    original = load_yaml(source)
    enriched = migrate_module.Migrator._richter_table1_sample_inputs(original)
    experiment = next(
        deepcopy(item)
        for item in enriched["experiments"]
        if item.get("experiment_id") == "cai-r-14"
    )
    final_map = experiment["sample"].pop("printed_composition")["state"]["value"]
    experiment["sample"].pop("initial_composition")
    observation = next(
        deepcopy(item)
        for item in original["species"]["Mg"]["observations"]
        if item.get("observation_id")
        == "richter_2007_mg_table1_mass_loss_fraction_R-14"
    )
    observation.pop("supersedes", None)
    observation["values"]["composition_wt_pct"] = deepcopy(final_map)
    observation["values"]["locator"] = locator
    document = {
        **deepcopy(enriched),
        "experiments": [experiment],
        "species": {"Mg": {"observations": [observation]}},
    }
    if extract_comment is not None:
        document["extraction"]["comment"] = extract_comment

    migrator = Migrator()
    original_load_yaml = load_yaml
    monkeypatch.setattr(
        migrate_module,
        "load_yaml",
        lambda path: document if path == source else original_load_yaml(path),
    )
    migrator._migrate_extract(source)
    row = next(
        row
        for row in migrator.result.observations.values()
        if quantity_token(row.identity) is Quantity.MASS_LOSS_FRACTION
    )
    before = migrator.result.experiments[row.experiment_id]
    assert before.sample.initial_composition is None, label

    migrator.finalize()
    after = migrator.result.experiments[row.experiment_id]
    assert after.sample.initial_composition is None, label
    prediction = predict_with_engine(Engine.OPENIMCC, row, experiment=after)
    assert prediction.refusal_detail["reason"] == "initial_composition_not_stated"


@pytest.mark.parametrize("sample_id", ("R-11", "R-14"))
@pytest.mark.usefixtures("without_sourced_alpha_context")
def test_richter_rows_refuse_unsourced_evaporation_coefficients(
    mass_loss_rows, sample_id, unity_alpha_records
) -> None:
    richter, r11_experiment, _markova, _markova_experiment, r14, r14_experiment = (
        mass_loss_rows
    )
    row, experiment = (
        (richter, r11_experiment) if sample_id == "R-11" else (r14, r14_experiment)
    )

    prediction = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)

    _assert_preheat_after_unity_alpha(prediction, unity_alpha_records)


def test_foreign_source_area_endpoints_are_not_reused(mass_loss_rows) -> None:
    """A foreign row cannot consume real Richter Table 1 area endpoints."""
    _richter, _richter_experiment, markova, markova_experiment, *_ = mass_loss_rows
    richter_source = load_yaml(
        LITERATURE / "extracts" / "kems-010-richter-2007.yaml"
    )
    endpoint_rows = []
    for block in richter_source["species"].values():
        for row in block.get("observations", ()):
            samples = (
                (row.get("equipment") or {})
                .get("sample_surface_area", {})
                .get("value")
            )
            if isinstance(samples, list):
                endpoint_rows.extend(
                    sample for sample in samples
                    if sample.get("sample") == "R-11"
                )
    assert endpoint_rows
    endpoint = endpoint_rows[0]
    assert endpoint["initial_area_mm2"] == 91.3
    assert endpoint["final_area_mm2"] == 80.0

    # The legacy Richter Table 1 endpoint is intentionally supplied as a
    # foreign source. The Markova row is real; only its paragraph label is
    # aligned to R-11 so deleting the source-id prefix guard consumes it.
    foreign_observation = replace(
        markova,
        locator=replace(markova.locator, paragraph="R-11"),
    )
    initial, final, uncertainty, _area_default = _mass_loss_area_inputs(
        markova_experiment,
        foreign_observation,
        richter_source,
        sample_mass_kg=0.0001904,
    )

    assert uncertainty is None
    assert not math.isclose(initial, endpoint["initial_area_mm2"] * 1.0e-6)
    assert not math.isclose(final, endpoint["final_area_mm2"] * 1.0e-6)


def test_richter_r14_mass_loss_uses_source_declared_initial_glass_not_final_residue(
    mass_loss_rows,
) -> None:
    *_, _row, experiment = mass_loss_rows

    starting_wt_percent = _initial_oxide_wt_percent(experiment.sample)

    # R-14's starting glass is the shared Table 1 source composition. Its
    # printed row composition (7.03/29.63/29.03/34.31 wt%) is the final residue.
    assert starting_wt_percent == pytest.approx(
        {"MgO": 11.48, "SiO2": 46.00, "Al2O3": 19.39, "CaO": 23.12},
        abs=0.02,
    )


@pytest.mark.usefixtures("without_sourced_alpha_context")
def test_richter_catalogue_sibling_keeps_initial_through_finalization(
    monkeypatch, unity_alpha_records,
) -> None:
    source = LITERATURE / "extracts" / "kems-010-richter-2007.yaml"
    document = deepcopy(load_yaml(source))
    experiment = next(
        item for item in document["experiments"] if item["experiment_id"] == "cai-r-14"
    )
    final_map = experiment["sample"]["printed_composition"]["state"]["value"]
    experiment["sample"].pop("initial_composition")

    catalogue_map = {
        "MgO": 11.48,
        "SiO2": 46.00,
        "Al2O3": 19.39,
        "CaO": 23.12,
    }
    source_note = "Richter 2007 Table 1, R-14 starting glass"
    selection_rule = "the Table 1 starting-material composition for R-14"
    document["species"].setdefault("Mg", {}).setdefault("observations", []).append(
        {
            "observation_id": "richter_2007_r14_catalogue_residue_composition",
            "type": "composition_series",
            "experiment": "cai-r-14",
            "locator": {"table": "1", "row": "R-14"},
            "phase": "l",
            "regime": "langmuir_free_evaporation",
            "units": "wt.%",
            "values": {
                "quantity": "residue_composition_vs_time",
                "method_class": "measured_direct",
                "composition_from_sample_catalog": True,
                "composition_source": source_note,
                "analysis_selection_rule": selection_rule,
                "sample_oxide_composition_wt_pct": catalogue_map,
                "series": [
                    {
                        "sample": "R-14",
                        "T_C": 1800,
                        "t_min": 30,
                        **{f"{name}_wt_pct": amount for name, amount in final_map.items()},
                    }
                ],
            },
        }
    )

    original_load_yaml = load_yaml
    monkeypatch.setattr(
        migrate_module,
        "load_yaml",
        lambda path: document if path == source else original_load_yaml(path),
    )
    migrator = Migrator()
    migrator._migrate_extract(source)
    migrator.finalize()

    row = next(
        row
        for row in migrator.result.observations.values()
        if row.source_id == "kems-010-richter-2007"
        and quantity_token(row.identity) is Quantity.MASS_LOSS_FRACTION
        and "R-14::T=2073.15" in row.observation_id
    )
    migrated = migrator.result.experiments[row.experiment_id]
    initial = migrated.sample.initial_composition
    assert initial is not None and initial.state.is_value
    composition = initial.state.value
    assert composition.proxy_flag == "composition_from_sample_catalog"
    assert composition.proxy_source == source_note
    assert composition.analysis_selection_rule == selection_rule
    assert _initial_oxide_wt_percent(migrated.sample) == pytest.approx(
        catalogue_map, abs=0.02
    )

    prediction = predict_with_engine(Engine.OPENIMCC, row, experiment=migrated)
    _assert_preheat_after_unity_alpha(prediction, unity_alpha_records)


def test_mendybaev_func5_keeps_serialization_equivalent_table1_start() -> None:
    source = LITERATURE / "extracts" / (
        "mendybaev-2017-fun-cai-lab-evaporation.yaml"
    )
    migrator = Migrator()
    migrator._migrate_extract(source)
    migrator.finalize()

    row = next(
        row
        for row in migrator.result.observations.values()
        if row.source_id == "mendybaev-2017-fun-cai-lab-evaporation"
        and quantity_token(row.identity) is Quantity.MASS_LOSS_FRACTION
        and row.experiment_id.endswith("::func-5")
    )
    experiment = migrator.result.experiments[row.experiment_id]
    initial = experiment.sample.initial_composition
    assert initial is not None and initial.state.is_value
    assert _initial_oxide_wt_percent(experiment.sample) == pytest.approx(
        {"MgO": 37.9, "Al2O3": 11.6, "SiO2": 42.9, "CaO": 7.6},
        abs=0.02,
    )

    source_document = load_yaml(
        LITERATURE / "extracts" / "mendybaev-2017-fun-cai-lab-evaporation.yaml"
    )
    sample_mass_kg = float(experiment.sample.mass_kg.state.value.point)
    area_default = _mass_loss_area_inputs(
        experiment, row, source_document, sample_mass_kg=sample_mass_kg
    )[3]
    assert area_default is not None
    assert area_default["basis"] == "geometry_assumed_equivalent_sphere_wire_loop_bead"
    assert area_default["form_basis"] == "source_printed_sample_surface_form"
    assert area_default["geometry_direction"] == "point_estimate"

    prediction = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
    assert prediction.value is not None or (
        prediction.refusal_reason is not None
        and prediction.refusal_detail is not None
        and prediction.refusal_detail.get("reason")
        != "initial_composition_not_stated"
    )


def test_mendybaev_func10_scores_with_the_source_verified_area_default() -> None:
    source = LITERATURE / "extracts" / (
        "mendybaev-2017-fun-cai-lab-evaporation.yaml"
    )
    migrator = Migrator()
    migrator._migrate_extract(source)
    migrator.finalize()
    row = next(
        row
        for row in migrator.result.observations.values()
        if row.source_id == "mendybaev-2017-fun-cai-lab-evaporation"
        and quantity_token(row.identity) is Quantity.MASS_LOSS_FRACTION
        and row.experiment_id.endswith("::func-10")
    )
    experiment = migrator.result.experiments[row.experiment_id]
    prediction = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
    area_detail = (
        prediction.refusal_detail.get("area_default")
        if isinstance(prediction.refusal_detail, dict)
        else None
    )
    if area_detail is None:
        area_notice = next(
            notice for notice in prediction.notices
            if "mass_loss_area_default" in notice.reason
        )
        assert "geometry_assumed_equivalent_sphere_wire_loop_bead" in area_notice.reason
    else:
        assert area_detail["basis"] == (
            "geometry_assumed_equivalent_sphere_wire_loop_bead"
        )
        assert area_detail["form_basis"] == "source_printed_sample_surface_form"
        assert area_detail["geometry_direction"] == "point_estimate"

    context = load_score_context(
        sources=("mendybaev-2017-fun-cai-lab-evaporation",)
    )
    scored, _candidate = compile_residual(
        row,
        Engine.OPENIMCC,
        context=context,
        prediction=prediction,
        comparison_ids={row.observation_id},
    )
    assert FLAGGED_STRATUM_UNVERIFIED_APPARATUS in flagged_strata(scored.notices)


@pytest.mark.usefixtures("without_sourced_alpha_context")
def test_richter_rep5_row_uses_unity_alpha_before_preheat_refusal(
    mass_loss_rows, unity_alpha_records, monkeypatch,
) -> None:
    import simulator.battery.residue as residue_module

    richter, experiment, _markova, _markova_experiment, _r14, _r14_experiment = (
        mass_loss_rows
    )
    printed_pressure = experiment.pressure_environment.total_pressure_Pa
    assert printed_pressure is not None and printed_pressure.state.is_value
    assert printed_pressure.state.value.kind is ValueKind.BOUND
    assert printed_pressure.state.value.bound_operator == "<"
    assert float(printed_pressure.state.value.bound_value) == pytest.approx(
        0.00013332236842105263
    )

    def fail_if_defaulted(_observation):
        raise AssertionError("R-11 printed pressure bound must bypass the default")

    monkeypatch.setattr(
        residue_module, "_mass_loss_total_pressure_from_score", fail_if_defaulted
    )

    prediction = predict_with_engine(
        Engine.OPENIMCC,
        richter,
        experiment=_richter_rep5_run(experiment),
    )

    _assert_preheat_after_unity_alpha(prediction, unity_alpha_records)
    assert prediction.notices == ()
    context = load_score_context(sources=("kems-010-richter-2007",))
    context = replace(
        context,
        experiments={
            **context.experiments,
            experiment.experiment_id: _richter_rep5_run(experiment),
        },
    )
    scored, _candidate = compile_residual(
        richter,
        Engine.OPENIMCC,
        context=context,
        prediction=prediction,
        comparison_ids={richter.observation_id},
    )
    assert scored.status is ResidualStatus.REFUSED
    assert scored.numeric is None
    assert scored.refusal is not None
    assert scored.refusal.reason is RefusalReason.UNDERDETERMINED_APPARATUS
    assert scored.refusal.detail["reason"] == "preheat_bound_not_negligible"


@pytest.mark.usefixtures("without_sourced_alpha_context")
def test_unknown_mass_loss_method_default_is_flagged_before_preheat_refusal(
    mass_loss_rows, unity_alpha_records,
) -> None:
    richter, experiment, *_ = mass_loss_rows
    experiment = replace(_richter_rep5_run(experiment), method=None)

    prediction = predict_with_engine(
        Engine.OPENIMCC, richter, experiment=experiment
    )

    _assert_preheat_after_unity_alpha(prediction, unity_alpha_records)
    assert any(
        notice.kind is NoticeKind.FALLBACK
        and notice.reason.startswith("mass_loss_method_assumption:")
        and "kinetic upper bound" in notice.reason
        for notice in prediction.notices
    )


@pytest.mark.usefixtures("without_sourced_alpha_context")
def test_richter_rep5_row_refuses_unsourced_evaporation_coefficients(
    mass_loss_rows, unity_alpha_records,
) -> None:
    richter, experiment, _markova, _markova_experiment, _r14, _r14_experiment = (
        mass_loss_rows
    )

    prediction = predict_with_engine(
        Engine.OPENIMCC,
        richter,
        experiment=_richter_rep5_run(experiment),
    )

    _assert_preheat_after_unity_alpha(prediction, unity_alpha_records)
    assert prediction.notices == ()
    context = load_score_context(sources=("kems-010-richter-2007",))
    context = replace(
        context,
        experiments={
            **context.experiments,
            experiment.experiment_id: _richter_rep5_run(experiment),
        },
    )
    scored, _candidate = compile_residual(
        richter,
        Engine.OPENIMCC,
        context=context,
        prediction=prediction,
        comparison_ids={richter.observation_id},
    )
    assert scored.status is ResidualStatus.REFUSED
    assert scored.numeric is None
    assert scored.refusal is not None
    assert scored.refusal.reason is RefusalReason.UNDERDETERMINED_APPARATUS
    assert scored.refusal.detail["reason"] == "preheat_bound_not_negligible"


def test_richter_rep5_table1_inputs_migrate_to_sample_mass_and_area() -> None:
    # These R-11 values are copied from rep5 commit f6960521a, Table 1's
    # sample_surface_area rows; they are the same source inputs as the score fixture.
    document = {
        "source_id": "kems-010-richter-2007",
        "species": {
            "MgO": {
                "observations": [
                    {
                        "equipment": {
                            "sample_surface_area": {
                                "value": [
                                    {
                                        "sample": "R-11",
                                        "initial_area_mm2": 91.3,
                                        "initial_weight_mg": 190.4,
                                        "locator": {"table": "1", "row": "R-11"},
                                    }
                                ]
                            }
                        }
                    }
                ]
            }
        },
        "experiments": [
            {
                "experiment_id": "cai-r-11",
                "locator": {"row": "R-11"},
                "sample": {},
            }
        ],
    }

    migrated = Migrator._richter_table1_sample_inputs(document)
    experiment = migrated["experiments"][0]
    sample_mass = experiment["sample"]["mass_kg"]["state"]["value"]["point"]
    exposed_area = experiment["apparatus"]["geometry"]["exposed_area_m2"]["state"]["value"]["point"]

    assert Decimal(sample_mass) == Decimal("0.0001904")
    assert Decimal(exposed_area) == Decimal("0.0000913")


def test_richter_row_without_geometry_packet_uses_located_sample_area(mass_loss_rows) -> None:
    richter, experiment, _markova, _markova_experiment, _r14, _r14_experiment = (
        mass_loss_rows
    )
    enriched = _richter_rep5_run(experiment)
    apparatus = replace(
        enriched.apparatus,
        geometry=replace(enriched.apparatus.geometry, exposed_area_m2=None),
    )
    missing_geometry = replace(enriched, apparatus=apparatus)

    prediction = predict_with_engine(
        Engine.OPENIMCC,
        richter,
        experiment=missing_geometry,
    )

    assert prediction.refusal_reason is None
    assert prediction.value is not None
    assert not any(
        "apparatus_unverified:exposed_area_m2" in notice.reason
        for notice in prediction.notices
    )


def test_engine_without_residue_capability_refuses_with_engine_name(mass_loss_rows) -> None:
    (
        _richter,
        _richter_experiment,
        markova,
        markova_experiment,
        _r14,
        _r14_experiment,
    ) = mass_loss_rows
    engine = Engine.VAPOROCK

    prediction = predict_with_engine(
        engine,
        markova,
        experiment=markova_experiment,
    )

    assert prediction.refusal_reason is RefusalReason.UNSUPPORTED
    assert prediction.refusal_detail["reason"] == "engine_capability_unsupported"
    assert prediction.refusal_detail["engine"] == engine.value
    assert "free_evaporation_residue_integrator" in prediction.refusal_detail["capability"]


def test_mass_loss_uses_absolute_fraction_residual() -> None:
    assert QUANTITY_METRIC[Quantity.MASS_LOSS_FRACTION] is MetricOperation.ABSOLUTE


def test_mass_loss_interval_residual_uses_printed_bounds() -> None:
    interval = Value(
        kind=ValueKind.INTERVAL,
        interval_low=Decimal("0.20"),
        interval_high=Decimal("0.30"),
    )
    bounds = score_module.mass_loss_interval_bounds(
        Quantity.MASS_LOSS_FRACTION, interval
    )
    assert bounds == (Decimal("0.20"), Decimal("0.30"))

    inside, reason, detail = score_module.populate_numeric(
        quantity=Quantity.MASS_LOSS_FRACTION,
        candidate=Decimal("0.21"),
        reference=bounds[0],
        source_relation=SourceRelation.INDEPENDENT,
        reference_interval=bounds,
    )
    assert reason is None, detail
    assert inside is not None
    assert inside.value == Decimal("0")
    assert inside.decision_band is not None
    assert inside.decision_band.value == Decimal("0")
    assert inside.decision_band.band_basis == "row_printed"
    assert "[0.20, 0.30]" in inside.decision_band.rule
    assert score_module.match_status(inside) is ResidualStatus.MATCH

    below, reason, detail = score_module.populate_numeric(
        quantity=Quantity.MASS_LOSS_FRACTION,
        candidate=Decimal("0.15"),
        reference=bounds[0],
        source_relation=SourceRelation.INDEPENDENT,
        reference_interval=bounds,
    )
    assert reason is None, detail
    assert below is not None
    assert below.value == Decimal("-0.05")
    assert score_module.match_status(below) is ResidualStatus.MISMATCH


@pytest.mark.parametrize(
    ("source_id", "observation_id", "expected_bounds"),
    (
        (
            "kunisada-1986-na-silicate-dephosphorization",
            "kunisada_1986_na2o_loss_flux_A",
            (Decimal("0.07"), Decimal("0.12")),
        ),
        (
            "kunisada-1986-na-silicate-dephosphorization",
            "kunisada_1986_na2o_loss_flux_B",
            (Decimal("0.08"), Decimal("0.17")),
        ),
        (
            "kunisada-1986-na-silicate-dephosphorization",
            "kunisada_1986_na2o_loss_flux_C",
            (Decimal("0.12"), Decimal("0.30")),
        ),
        (
            "kunisada-1986-na-silicate-dephosphorization",
            "kunisada_1986_na2o_loss_flux_D",
            (Decimal("0.27"), Decimal("0.44")),
        ),
        (
            "wilkerson-2021-jsc1a-tga-ms-poster",
            "wilkerson_2021_jsc1a_arh2_750C_2hr_hold_mass_loss",
            (Decimal("0.0045"), Decimal("0.005")),
        ),
    ),
)
def test_all_printed_mass_loss_intervals_score_by_containment(
    source_id: str,
    observation_id: str,
    expected_bounds: tuple[Decimal, Decimal],
) -> None:
    selected = _extract_mass_loss_selection(source_id, observation_id)
    bounds = score_module.mass_loss_interval_bounds(
        Quantity.MASS_LOSS_FRACTION, selected.value
    )
    assert bounds == expected_bounds

    for candidate, expected_status, expected_residual in (
        (bounds[0], ResidualStatus.MATCH, Decimal("0")),
        (
            bounds[0] - (bounds[1] - bounds[0]),
            ResidualStatus.MISMATCH,
            -(bounds[1] - bounds[0]),
        ),
    ):
        numeric, reason, detail = score_module.populate_numeric(
            quantity=Quantity.MASS_LOSS_FRACTION,
            candidate=candidate,
            reference=bounds[0],
            source_relation=SourceRelation.INDEPENDENT,
            reference_interval=bounds,
        )
        assert reason is None, detail
        assert numeric is not None
        assert numeric.value == expected_residual
        assert score_module.match_status(numeric) is expected_status
        assert numeric.decision_band is not None
        assert numeric.decision_band.value == Decimal("0")
        assert numeric.decision_band.band_basis == "row_printed"


def test_mass_loss_source_values_select_points_and_preserve_printed_range() -> None:
    britt = _extract_mass_loss_selection(
        "britt-2019-asteroid-simulants", "britt_2019_ci_tg_integrated_mass_loss"
    )
    assert britt.field_name == "total_integrated_mass_loss_wt_pct"
    assert britt.amount == Decimal("0.143")

    wilkerson = _extract_mass_loss_selection(
        "wilkerson-2021-jsc1a-tga-ms-poster",
        "wilkerson_2021_h2o_total_loss_wt_pct",
    )
    assert wilkerson.field_name == "total_loss_wt_pct"
    assert wilkerson.amount == Decimal("0.0016")

    engelschion = _extract_mass_loss_selection(
        "engelschion-2020-eac1a-simulant",
        "engelschion_2020_eac1a_water_release",
    )
    assert engelschion.field_name == "water_released_wt_pct_as_printed"
    assert engelschion.amount == Decimal("0.008")
    assert engelschion.value.approximate

    street = _extract_mass_loss_selection(
        "street-2010-thermal-properties-simulants",
        "street_2010_anorthosite_water_mass_loss_0p1_pct",
    )
    assert street.field_name == "mass_loss_percent"
    assert street.amount == Decimal("0.001")
    assert street.value.approximate

    wilkerson_range = _extract_mass_loss_selection(
        "wilkerson-2021-jsc1a-tga-ms-poster",
        "wilkerson_2021_jsc1a_arh2_750C_2hr_hold_mass_loss",
    )
    assert wilkerson_range.value.kind is ValueKind.INTERVAL
    assert wilkerson_range.value.interval_low == Decimal("0.0045")
    assert wilkerson_range.value.interval_high == Decimal("0.005")


def test_hashimoto_table5_starting_composition_is_typed_on_each_point() -> None:
    source_id = "kems-015-hashimoto-1983"
    source_path = LITERATURE / "extracts" / f"{source_id}.yaml"
    document = load_yaml(source_path)
    source_row = next(
        row
        for species in document["species"].values()
        for row in species["observations"]
        if row["observation_id"]
        == "hashimoto_1983_table5_initial_vaporization_rate_F"
    )
    expected = migrate_module.wt_pct_to_mole_fraction(
        source_row["values"]["composition_wt_pct"]
    )

    migrator = Migrator()
    migrator._migrate_extract(source_path)
    point_prefix = (
        f"{source_id}::hashimoto_1983_table5_initial_vaporization_rate_F::T="
    )
    observations = [
        observation
        for observation in migrator.result.observations.values()
        if observation.observation_id.startswith(point_prefix)
    ]

    assert len(observations) == 4
    assert {
        observation.observation_id.split("::T=", 1)[1].split(":h=", 1)[0]
        for observation in observations
    } == {"1973.15", "2073.15", "2173.15", "2273.15"}
    for observation in observations:
        assert observation.identity.quantity.is_unknown
        identity_composition = observation.identity.composition
        assert identity_composition is not None and identity_composition.is_value
        assert (
            identity_composition.value.proxy_flag
            == INITIAL_CHARGE_ONLY_PROXY_FLAG
        )
        point_composition = (observation.point_conditions or {}).get("composition")
        assert point_composition is not None and point_composition.state.is_value
        point = point_composition.state.value
        assert dict(point.components) == dict(expected.components)
        assert point.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG

        initial = migrator.result.experiments[
            observation.experiment_id
        ].sample.initial_composition
        assert initial is not None and initial.state.is_value
        assert initial.state.value.proxy_flag == INITIAL_CHARGE_ONLY_PROXY_FLAG
        assert not migrate_module._initial_compositions_conflict(
            initial, point_composition
        )


def test_printed_mass_loss_range_refuses_only_for_missing_composition() -> None:
    source_id = "wilkerson-2021-jsc1a-tga-ms-poster"
    observation_id = "wilkerson_2021_jsc1a_arh2_750C_2hr_hold_mass_loss"
    _works, _experiments, observations = load_migrated_store(sources=(source_id,))
    stored_row = next(
        row
        for row in observations.values()
        if row.source_id == source_id and observation_id in row.observation_id
    )
    selected = _extract_mass_loss_selection(source_id, observation_id)
    assert selected.value.kind is ValueKind.INTERVAL
    reference = replace(stored_row, value=selected.value)
    context = load_score_context(sources=(source_id,))

    scored, _candidate = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=context,
        comparison_ids={reference.observation_id},
    )

    assert scored.refusal is not None
    assert scored.refusal.reason is RefusalReason.IDENTITY_INCOMPLETE
    assert scored.refusal.detail["reason"] == "initial_composition_not_stated"




def test_kunisada_aggregate_intervals_refuse_for_missing_run_inputs() -> None:
    source_id = "kunisada-1986-na-silicate-dephosphorization"
    _works, _experiments, observations = load_migrated_store(
        sources=(source_id,)
    )
    context = load_score_context(sources=(source_id,))
    interval_rows = [
        row
        for row in observations.values()
        if row.source_id == source_id
        and quantity_token(row.identity) is Quantity.MASS_LOSS_FRACTION
        and row.value.kind is ValueKind.INTERVAL
    ]

    assert len(interval_rows) == 4
    for reference in interval_rows:
        scored, _candidate = compile_residual(
            reference,
            Engine.OPENIMCC,
            context=context,
            comparison_ids={reference.observation_id},
        )
        assert scored.refusal is not None
        assert scored.refusal.reason is RefusalReason.IDENTITY_INCOMPLETE
        assert scored.refusal.detail["reason"] == "initial_composition_not_stated"
        assert scored.refusal.detail["missing_input"] == "sample.initial_composition"


def test_pyrolysis_yield_mass_loss_uses_bulk_dispatch(
    fresh_mass_loss_extracts
) -> None:
    _richter_result, markova_result = fresh_mass_loss_extracts
    markova = next(
        row
        for row in markova_result.observations.values()
        if row.experiment_id.endswith("::VI")
        and quantity_token(row.identity) is Quantity.MASS_LOSS_FRACTION
        and row.point_conditions.get("duration_h") is not None
        and row.point_conditions["duration_h"].state.is_value
    )
    markova_experiment = markova_result.experiments[markova.experiment_id]
    step_duration = markova.point_conditions["duration_h"]
    assert step_duration.state.value == Decimal("0.25")
    assert step_duration.locator.note == "15 minutes for each printed temperature step."

    from simulator.battery.residue import ResidueInventoryRefusal, predict_mass_loss_fraction

    temperature = markova.identity.temperature_K
    assert temperature is not None and temperature.is_value
    with pytest.raises(ResidueInventoryRefusal) as refusal:
        predict_mass_loss_fraction(
            Engine.OPENIMCC.value,
            markova_experiment,
            temperature_K=float(temperature.value),
            observation=markova,
        )
    assert refusal.value.reason == "duration_not_stated"
    assert "15 minutes for each printed temperature step." in refusal.value.detail
    assert _initial_oxide_wt_percent(markova_experiment.sample) == pytest.approx(
        {"SiO2": 44.02, "Al2O3": 4.56, "FeO": 8.04, "MgO": 36.44, "CaO": 6.95},
        abs=0.01,
    )


@pytest.mark.parametrize(
    ("sample_id", "expected"),
    (
        (
            "VI",
            {"SiO2": 44.02, "Al2O3": 4.56, "FeO": 8.04, "MgO": 36.44, "CaO": 6.95},
        ),
        (
            "V",
            {"SiO2": 52.32, "Al2O3": 19.13, "FeO": 9.37, "MgO": 6.25, "CaO": 12.93},
        ),
    ),
)
def test_markova_printed_t0_charge_is_accepted_as_initial(
    fresh_mass_loss_extracts, sample_id, expected
) -> None:
    _richter_result, markova_result = fresh_mass_loss_extracts
    row = next(
        row
        for row in markova_result.observations.values()
        if row.experiment_id.endswith(f"::{sample_id}")
        and quantity_token(row.identity) is Quantity.MASS_LOSS_FRACTION
        and row.value.point == 0
    )
    experiment = markova_result.experiments[row.experiment_id]

    assert _initial_oxide_wt_percent(experiment.sample) == pytest.approx(
        expected, abs=0.01
    )
    prediction = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
    assert prediction.refusal_detail["reason"] == "temperature_not_stated"
