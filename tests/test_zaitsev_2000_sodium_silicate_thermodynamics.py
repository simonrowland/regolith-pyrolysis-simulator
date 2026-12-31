from collections import Counter
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from simulator.battery import score
from simulator.battery.enums import (
    Engine,
    Phase,
    Quantity,
    Rail,
    ResidualStatus,
    ReferenceStateConvention,
    UncertaintyKind,
)
from simulator.battery.identity import quantity_token
from simulator.battery.migrate import Migrator
from simulator.battery.score import ScoreContext, _printed_uncertainty_band, score_store
from tests.battery.factories import (
    assert_relative_printed_band,
    assert_reprint_refusal,
    patch_uncertainty_parser_to_lower_range_bound,
)


ROOT = Path(__file__).resolve().parents[1]
EXTRACT = (
    ROOT
    / "data/literature/extracts/zaitsev-2000-sodium-silicate-thermodynamics.yaml"
)
PRIMARY_EXTRACT = ROOT / "data/literature/extracts/zaitsev-1999-na2o-sio2-pccp.yaml"
TABLE4_NA2O_ACTIVITY_VALUES = (
    "7.19e-10", "2.61e-9", "5.29e-11", "1.35e-9", "2.61e-8",
    "1.20e-10", "2.94e-9", "3.24e-8", "4.67e-11", "1.63e-9",
    "2.41e-8", "2.01e-10", "6.10e-9", "7.63e-8", "6.10e-9",
    "1.02e-7", "3.20e-7", "1.45e-7", "5.24e-7", "1.53e-6",
    "1.32e-6", "4.27e-6", "5.71e-6", "1.83e-5", "2.01e-5",
    "1.56e-5", "4.73e-5", "5.20e-5", "3.80e-5",
)
TABLE5_THIS_WORK_ACTIVITY_VALUES = (
    "9.394", "9.158", "9.094", "8.827", "8.580", "8.348", "9.261",
    "8.966", "8.689", "8.429", "8.188", "8.674", "8.062", "7.794",
    "7.543", "7.305", "6.264", "6.030", "5.810",
)
TABLE5_MODEL_ACTIVITY_VALUES = ("7.080", "6.784", "6.512")


def _assert_experimental_activity_cells(document: dict) -> None:
    observations = document["species"]["Na2O"]["observations"]
    rows = {row["observation_id"]: row for row in observations}
    assert tuple(
        point["activity"]
        for point in rows[
            "zaitsev_2000_table4_na2o_experimental_activity"
        ]["values"]["points"]
    ) == TABLE4_NA2O_ACTIVITY_VALUES
    assert tuple(
        point["activity"]
        for point in rows[
            "zaitsev_2000_table5_this_work_na2o_activity"
        ]["values"]["points"]
    ) == TABLE5_THIS_WORK_ACTIVITY_VALUES
    assert tuple(
        point["activity"]
        for point in rows[
            "zaitsev_2000_table5_this_work_model_na2o_activity"
        ]["values"]["points"]
    ) == TABLE5_MODEL_ACTIVITY_VALUES


def test_zaitsev_2000_tables_4_and_6_migrate_with_binary_conditions_and_signs():
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    range_context = (
        'Printed error-magnitude quote: “coincided within the experimental '
        'error (1-3%)” (PDF p. 3; published p. 531); covers Table 4 '
        'experimental Na2O (29 points) and Table 5 this-work Na2O (19 points). '
        'Coverage is not stated.'
    )
    table4_na2o = next(
        row
        for row in document["species"]["Na2O"]["observations"]
        if row["observation_id"] == "zaitsev_2000_table4_na2o_experimental_activity"
    )
    table5_this_work = next(
        row
        for row in document["species"]["Na2O"]["observations"]
        if row["observation_id"] == "zaitsev_2000_table5_this_work_na2o_activity"
    )
    table5_model = next(
        row
        for row in document["species"]["Na2O"]["observations"]
        if row["observation_id"] == "zaitsev_2000_table5_this_work_model_na2o_activity"
    )
    table5_ref39 = next(
        row
        for row in document["species"]["Na2O"]["observations"]
        if row["observation_id"] == "zaitsev_2000_table5_ref39_na2o_activity"
    )
    assert table5_model.get("uncertainty") is None
    assert table4_na2o["locator"]["note"] == range_context
    assert table5_this_work["locator"]["note"] == range_context
    assert table5_model["locator"].get("note") is None
    assert table5_ref39.get("uncertainty") is None
    assert [
        point["row_as_printed"]
        for point in table4_na2o["values"]["points"]
        if not point.get("duplicate_of_observation_id")
    ] == ["26", "27", "28", "29"]
    assert len(table4_na2o["values"]["points"]) == 29
    assert sum(
        point.get("duplicate_of_observation_id") is not None
        for point in table4_na2o["values"]["points"]
    ) == 25
    assert [
        point["row_as_printed"]
        for point in table5_this_work["values"]["points"]
        if not point.get("duplicate_of_observation_id")
    ] == ["x(Na2O)=0.254; T=1557 K; this work=8.348"]
    assert len(table5_this_work["values"]["points"]) == 19
    assert sum(
        point.get("duplicate_of_observation_id") is not None
        for point in table5_this_work["values"]["points"]
    ) == 18
    assert len(table5_model["values"]["points"]) == 3
    assert all(
        "**" in point["row_as_printed"]
        for point in table5_model["values"]["points"]
    )
    _assert_experimental_activity_cells(document)
    migrator = Migrator(
        root=ROOT,
        index={document["source_id"]: dict(document["source"])},
        aliases={},
    )
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()

    assert migrator.result.validation is not None
    assert migrator.result.validation.ok
    assert migrator.result.validation.hard_issues == ()
    assert len(migrator.result.observations) == 110
    for parent_id, expected_count in (
        (table4_na2o["observation_id"], 29),
        (table5_this_work["observation_id"], 19),
        (table5_model["observation_id"], 3),
    ):
        descendants = [
            observation
            for observation in migrator.result.observations.values()
            if observation.source_id == document["source_id"]
            and observation.observation_id.split("::", 1)[1].startswith(
                f"{parent_id}::"
            )
        ]
        assert len(descendants) == expected_count
        for observation in descendants:
            if parent_id != table5_model["observation_id"]:
                locator = observation.locator
                assert (locator.page, locator.published_page, locator.pdf_page_index, locator.table) == (
                    (7, 535, 6, "4") if parent_id == table4_na2o["observation_id"] else (9, 537, 8, "5")
                )
                assert_relative_printed_band(
                    observation, 3, "coincided within the experimental error (1-3%)."
                )
                continue
            assert observation.uncertainty.kind is UncertaintyKind.NONE
            assert observation.value.point is not None
            quantity = quantity_token(observation.identity)
            assert quantity is not None
            resolution = _printed_uncertainty_band(
                quantity,
                observation.uncertainty,
                observation.value.point,
                source_observation=observation,
            )
            assert resolution.band is None
    assert all(
        all(
            key in (observation.point_conditions or {})
            and (observation.point_conditions or {})[key].state.is_value
            and (observation.point_conditions or {})[key].locator is not None
            for key in ("temperature_K", "composition")
        )
        for observation in migrator.result.observations.values()
    )

    table5 = [
        observation
        for observation in migrator.result.observations.values()
        if "::zaitsev_2000_table5_" in observation.observation_id
    ]
    assert len(table5) == 44
    assert {observation.identity.species.formula for observation in table5} == {
        "Na2O"
    }
    assert all(
        observation.provenance["printed_form"] == "neg_log10"
        and observation.locator.page == 9
        for observation in table5
    )
    reduced_silica_rows = [
        observation
        for observation in migrator.result.observations.values()
        if (
            "::zaitsev_2000_table4_sio2_experimental_activity::"
            in observation.observation_id
        )
    ]
    assert len(reduced_silica_rows) == 29
    assert all(
        len(observation.derived_from or ()) == 29 for observation in reduced_silica_rows
    )
    na2o_rows = [
        observation
        for observation in migrator.result.observations.values()
        if (
            "::zaitsev_2000_table4_na2o_experimental_activity::"
            in observation.observation_id
        )
    ]
    assert len(na2o_rows) == 29
    assert all(
        observation.identity.reference_state.is_value
        and observation.identity.reference_state.value.convention
        is ReferenceStateConvention.RAOULTIAN_PURE_ENDMEMBER
        and observation.identity.reference_state.value.endmember.formula == "Na2O"
        and observation.identity.reference_state.value.endmember.phase.value
        is Phase.L
        for observation in na2o_rows
    )

    species = document["species"]
    table5 = {
        observation["observation_id"]: observation["values"]["points"]
        for observation in species["Na2O"]["observations"]
        if observation["observation_id"].startswith("zaitsev_2000_table5_")
    }
    # These Table 5 cells were confirmed against the 600 dpi p. 537 render.
    table5_pins = {
        ("zaitsev_2000_table5_this_work_na2o_activity", "0.103", "1430"): "9.394",
        ("zaitsev_2000_table5_ref39_na2o_activity", "0.103", "1430"): "9.823",
        ("zaitsev_2000_table5_this_work_na2o_activity", "0.254", "1557"): "8.348",
        ("zaitsev_2000_table5_ref39_na2o_activity", "0.254", "1557"): "8.790",
        ("zaitsev_2000_table5_this_work_model_na2o_activity", "0.500", "1255"): "7.080",
    }
    for (observation_id, x_na2o, temperature), expected in table5_pins.items():
        point = next(
            point
            for point in table5[observation_id]
            if point["x_Na2O_as_printed"] == x_na2o
            and point["T_K"] == temperature
        )
        assert point["activity"] == expected

    sio2 = species["SiO2"]["observations"][0]["values"]["points"]
    na2o = next(
        row["values"]["points"]
        for row in species["Na2O"]["observations"]
        if row["observation_id"] == "zaitsev_2000_table4_na2o_experimental_activity"
    )
    # These printed Table 4 cells were confirmed against the 600 dpi p. 535 render.
    assert (sio2[0]["activity"], sio2[0]["locator"]["page"]) == ("0.860", 7)
    assert (sio2[-1]["activity"], sio2[-1]["locator"]["page"]) == ("3.77e-6", 7)
    assert (na2o[0]["activity"], na2o[0]["locator"]["page"]) == ("7.19e-10", 7)
    model_activities = next(
        item
        for item in document["species"]["SiO2"]["context"]
        if item["observation_id"] == "zaitsev_2000_table4_calculated_activities"
    )
    assert model_activities["values"]["method_class"] == "model_derived"

    own_enthalpy = next(
        row
        for row in species["Na2O"]["observations"]
        if row["observation_id"] == "zaitsev_2000_table6_this_work_partial_molar_enthalpy"
    )
    migrated_enthalpies = {
        observation.observation_id.split("row=", 1)[1].split(":", 1)[0]: observation
        for observation in migrator.result.observations.values()
        if (
            "::zaitsev_2000_table6_this_work_partial_molar_enthalpy::"
            in observation.observation_id
        )
    }
    for point in own_enthalpy["values"]["points"]:
        row = point["row_as_printed"]
        observation = migrated_enthalpies[row]
        printed_minus_delta_h = point["printed_minus_delta_H_kJ_per_mol"]
        assert observation.value.point == -Decimal(printed_minus_delta_h)
        assert observation.locator.page == 9


def _migrate_activities(paths):
    documents = {
        path.stem: yaml.safe_load(path.read_text(encoding="utf-8"))
        for path in paths
    }
    migrator = Migrator(
        root=ROOT,
        index={
            source_id: dict(document["source"])
            for source_id, document in documents.items()
        },
        aliases={},
    )
    for path in paths:
        migrator._migrate_extract(path)
    migrator.finalize()

    return ScoreContext(
        works=migrator.result.works,
        experiments=migrator.result.experiments,
        observations=migrator.result.observations,
        benches=migrator.result.benches,
        root=ROOT,
    )


def test_migrated_activity_ranges_score_each_primary_once(monkeypatch):
    from copy import deepcopy

    from simulator.battery import migrate

    kems = EXTRACT.with_name("kems-ms2000-044.yaml")
    paths = (kems, PRIMARY_EXTRACT, EXTRACT)
    after = _migrate_activities(paths)
    load = migrate.load_yaml
    parents = {
        "zaitsev_2000_table4_na2o_experimental_activity",
        "zaitsev_2000_table5_this_work_na2o_activity",
    }

    def before_ranges(path):
        document = load(path)
        if path not in (kems, EXTRACT):
            return document
        document = deepcopy(document)
        for body in document["species"].values():
            for row in body["observations"]:
                name = row["observation_id"]
                if (
                    path == kems
                    and name.endswith("_class_quote_r2")
                    and row["type"] == "activity_coefficient"
                ):
                    row["uncertainty"] = None
                elif path == EXTRACT and name in parents:
                    del row["uncertainty"]
        return document

    with monkeypatch.context() as patch:
        patch.setattr(migrate, "load_yaml", before_ranges)
        before = _migrate_activities(paths)

    assert before.observations.keys() == after.observations.keys()
    changed = Counter()
    kems_ids = {
        key for key, row in after.observations.items()
        if row.source_id == kems.stem and key.endswith("_class_quote_r2")
        and "_activity_" in key
    }
    assert len(kems_ids) == 48
    targets = set(kems_ids)
    for key, observation in after.observations.items():
        old = before.observations[key]
        assert replace(observation, uncertainty=old.uncertainty) == old
        if observation.uncertainty == old.uncertainty:
            continue
        assert old.uncertainty.kind is UncertaintyKind.NONE
        assert observation.uncertainty.kind is UncertaintyKind.PRINTED
        changed[observation.source_id] += 1
        targets.add(key)
    assert changed == {kems.stem: 24, EXTRACT.stem: 48}

    observations = after.observations
    links = {
        key: observations[key].provenance["duplicate_of_observation_id"]
        for key in targets
        if "duplicate_of_observation_id" in (observations[key].provenance or {})
    }
    sodium_ids = {
        key for key in kems_ids
        if "_na2o_activity_" in key or "_na_system_" in key
    }
    assert len(sodium_ids) == 24
    assert kems_ids & links.keys() == sodium_ids
    assert len(links) == 24 + 43
    sodium_primaries = {links[key] for key in sodium_ids}
    assert len(sodium_primaries) == 24
    for key in sodium_ids:
        copy = observations[key]
        primary = observations[links[key]]
        assert primary.source_id == PRIMARY_EXTRACT.stem
        assert primary.locator.table == "1"
        assert copy.identity.species.formula == primary.identity.species.formula
        assert copy.identity.temperature_K.value == primary.identity.temperature_K.value
        assert copy.identity.composition.value.as_map() == primary.identity.composition.value.as_map()
        assert copy.value.point == primary.value.point

    # Include both ends of every link, even when two papers reprint the same primary.
    all_ids = targets | set(links.values())
    unique = all_ids - links.keys()
    assert len(unique) == 86
    assert len(set(links.values())) == 57
    cohort = replace(after, observations={key: observations[key] for key in all_ids})
    assert {row.observation_id for row in score.comparison_candidates(cohort)} == unique
    rails, _ = score.candidate_rail_census(cohort)
    activity = next(row for row in rails if row["rail"] == Rail.MELT_ACTIVITY.value)
    assert activity["points"] == activity["admitted"] == len(unique)

    for engine in (Engine.INTERNAL_ANALYTICAL, Engine.OPENIMCC):
        for context in (before, after):
            residuals, _ = score_store(context, engines=(engine,))
            rows = [row for row in residuals if row.reference in all_ids]
            assert Counter(row.reference for row in rows) == Counter(all_ids)
            assert {row.reference for row in rows if row.numeric is not None} == unique
            for row in rows:
                if row.reference in links:
                    assert_reprint_refusal(row, observations[row.reference], "excluded")
            # The 57 distinct primaries retain their own source uncertainties.
            primary_rows = [row for row in rows if row.reference not in targets]
            # Updated OpenIMCC Na2O activities fall inside the printed bands
            # at 1373 K row 10 and 1473 K row 7 of the 1999 primary table.
            primary_matches = 2 if engine is Engine.OPENIMCC else 1
            assert Counter(row.status for row in primary_rows) == {
                ResidualStatus.MATCH: primary_matches,
                ResidualStatus.MISMATCH: 39 - primary_matches,
                ResidualStatus.NO_BAND: 18,
            }
            for row in primary_rows:
                if row.reference in sodium_primaries:
                    assert row.numeric.decision_band.band_basis == "row_printed"
            independent = [row for row in rows if row.reference in targets and row.numeric]
            if context is before:
                assert all(row.status is ResidualStatus.NO_BAND for row in independent)
            else:
                # The independent 1557 K Na2O row now exceeds its printed band.
                assert Counter(row.status for row in independent) == Counter({
                    ResidualStatus.MATCH: 0,
                    ResidualStatus.MISMATCH: 17,
                    ResidualStatus.NO_BAND: 12,
                })
                # The headline filters apparatus-flagged banded rows. Only
                # the 12 K-system silica diagnostics remain in this tier.
                records = score.headline_records(rows, context=context, engines=(engine,))
                headline = next(
                    record for record in records
                    if record["tier"] == score.ALL_NUMERIC_TIER
                    and record["rail"] == Rail.MELT_ACTIVITY.value
                )
                assert headline["n"] == headline["n_no_band"] == 12
            census = score.eligibility_failure_census(
                (score.residual_to_plain(row) for row in rows),
                conjunct_names=score.SCORE_ELIGIBLE_CONJUNCTS,
                observations=observations,
                engine_for_row=score._engine_from_payload,
            )
            assert census.engine_counts == (
                (Rail.MELT_ACTIVITY.value, engine.value, len(unique), len(unique), 3),
            )


def test_zaitsev_2000_reprint_links_72_admitted_1999_activity_cells():
    from simulator.battery.enums import AdmissionStatus

    observations = _migrate_activities((PRIMARY_EXTRACT, EXTRACT)).observations

    primary_ids = {
        observation_id
        for observation_id, observation in observations.items()
        if observation.source_id == PRIMARY_EXTRACT.stem
        and observation.admission.status is AdmissionStatus.ADMITTED
    }
    linked = {
        observation.observation_id: observation.provenance[
            "duplicate_of_observation_id"
        ]
        for observation in observations.values()
        if (
            observation.source_id == EXTRACT.stem
            and isinstance(observation.provenance, dict)
            and "duplicate_of_observation_id" in observation.provenance
        )
    }

    assert len(linked) == 72
    assert set(linked.values()) <= primary_ids
    assert all(
        observations[observation_id].identity.quantity.value is Quantity.ACTIVITY
        for observation_id in linked
    )
    assert all(
        observations[observation_id].admission.status is AdmissionStatus.ADMITTED
        for observation_id in linked
    )
    assert all(
        not point.get("duplicate_of_observation_id")
        for observation in yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))["species"]["Na2O"][
            "observations"
        ]
        if observation["observation_id"]
        == "zaitsev_2000_table4_na2o_experimental_activity"
        for point in observation["values"]["points"]
        if point["row_as_printed"] in {"26", "27", "28", "29"}
    )
    assert all(
        "duplicate_of_observation_id" not in (observation.provenance or {})
        for observation in observations.values()
        if observation.source_id == EXTRACT.stem
        and observation.identity.quantity.value is not Quantity.ACTIVITY
    )


def test_table_activity_mutation_fails_literal_source_pins():
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    row = next(
        row
        for row in document["species"]["Na2O"]["observations"]
        if row["observation_id"]
        == "zaitsev_2000_table4_na2o_experimental_activity"
    )
    row["values"]["points"][0]["activity"] = "7.20e-10"
    with pytest.raises(AssertionError):
        _assert_experimental_activity_cells(document)


def test_relative_band_rejects_lower_range_bound_mutation(monkeypatch):
    patch_uncertainty_parser_to_lower_range_bound(monkeypatch)
    with pytest.raises(AssertionError, match="activity band"):
        test_zaitsev_2000_tables_4_and_6_migrate_with_binary_conditions_and_signs()
