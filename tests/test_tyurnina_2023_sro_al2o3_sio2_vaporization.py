from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

import simulator.battery.score as battery_score

from simulator.battery.enums import (
    Engine,
    MetricOperation,
    MethodToken,
    NoticeKind,
    Phase,
    Quantity,
    RefusalReason,
    ResidualStatus,
    UncertaintyKind,
)
from simulator.battery.migrate import Migrator
from simulator.battery.records import (
    ExecutionState,
    Notice,
    ResidualNumeric,
    ResidualRefusal,
)


ROOT = Path(__file__).resolve().parents[1]
EXTRACT = ROOT / "data/literature/extracts/tyurnina-2023-sro-al2o3-sio2-vaporization.yaml"
AUDIT = (
    ROOT
    / "data/literature/extracts/audits/tyurnina-2023-sro-al2o3-sio2-vaporization.mapping.yaml"
)
SOURCE_ID = "tyurnina_2023_sro_al2o3_sio2_vaporization"

# Rendered page 6, Table 3 (published p. 46), crop SHA-256
# 232413310e28e1695685efe556467a9ee8d87a506abd9e8d44fc4c302b53cf59.
TABLE3_CELLS = {
    "Sr": {
        1: "4.7e-3", 2: "7.9e-3", 3: "1.5e-2", 4: "6.1e-2", 5: "9.3e-2",
        6: "0.12", 7: "0.93", 8: "1.96", 9: "2.69",
    },
    "SiO": {
        10: "3.45", 1: "2.96", 2: "2.16", 3: "1.91", 4: "1.40",
        5: "0.64", 6: "0.50", 7: "0.19",
    },
    "O": {
        10: "2.07", 1: "1.77", 2: "1.29", 3: "1.14", 4: "0.84",
        5: "0.43", 6: "0.31", 7: "0.52", 8: "0.84", 9: "1.15",
    },
    "SrO": {
        1: "3.0e-6", 2: "8.6e-6", 3: "3.3e-5", 4: "5.1e-4", 5: "1.2e-3",
        6: "2.0e-3", 7: "0.12", 8: "0.53", 9: "1.00",
    },
    "Al2O3": {
        10: "0.50", 1: "0.25", 2: "0.13", 3: "2.2e-2", 4: "3.4e-3",
        5: "1.8e-4", 6: "3.6e-6", 7: "2e-10",
    },
    "SiO2": {
        10: "0.41", 1: "0.30", 2: "0.16", 3: "0.125", 4: "6.7e-2",
        5: "1.4e-2", 6: "8.7e-3", 7: "1.3e-3",
    },
}
TABLE2_TM_K = (1848, 1858, 1833, 1815, 1843, 1929, 1913, 1898)

# Rendered page 3, Table 1 (published p. 43), crop SHA-256
# 59f26678017a5928abe77b9e703adeb5ca5d1464c34aee4e7a6ed0a6a822b184.
CHARGE_MOL_PERCENT = {
    1: {"SrO": "10", "Al2O3": "54", "SiO2": "36"},
    2: {"SrO": "20", "Al2O3": "48", "SiO2": "32"},
    3: {"SrO": "30", "Al2O3": "42", "SiO2": "28"},
    4: {"SrO": "40", "Al2O3": "36", "SiO2": "24"},
    5: {"SrO": "50", "Al2O3": "30", "SiO2": "20"},
    6: {"SrO": "60", "Al2O3": "24", "SiO2": "16"},
    7: {"SrO": "70", "Al2O3": "18", "SiO2": "12"},
    8: {"SrO": "80", "Al2O3": "12", "SiO2": "8"},
    9: {"SrO": "90", "Al2O3": "6", "SiO2": "4"},
    10: {"SrO": "0", "Al2O3": "60", "SiO2": "40"},
}
CHARGE_MOLE_FRACTION = {
    1: {"SrO": Decimal("0.1"), "Al2O3": Decimal("0.54"), "SiO2": Decimal("0.36")},
    2: {"SrO": Decimal("0.2"), "Al2O3": Decimal("0.48"), "SiO2": Decimal("0.32")},
    3: {"SrO": Decimal("0.3"), "Al2O3": Decimal("0.42"), "SiO2": Decimal("0.28")},
    4: {"SrO": Decimal("0.4"), "Al2O3": Decimal("0.36"), "SiO2": Decimal("0.24")},
    5: {"SrO": Decimal("0.5"), "Al2O3": Decimal("0.3"), "SiO2": Decimal("0.2")},
    6: {"SrO": Decimal("0.6"), "Al2O3": Decimal("0.24"), "SiO2": Decimal("0.16")},
    7: {"SrO": Decimal("0.7"), "Al2O3": Decimal("0.18"), "SiO2": Decimal("0.12")},
    8: {"SrO": Decimal("0.8"), "Al2O3": Decimal("0.12"), "SiO2": Decimal("0.08")},
    9: {"SrO": Decimal("0.9"), "Al2O3": Decimal("0.06"), "SiO2": Decimal("0.04")},
    10: {"SrO": Decimal("0"), "Al2O3": Decimal("0.6"), "SiO2": Decimal("0.4")},
}
TABLE3_COLUMN = {
    "Sr": "c05", "SiO": "c06", "O": "c07",
    "SrO": "c08", "Al2O3": "c09", "SiO2": "c10",
}
TABLE3_VALUE_FIELD = {
    "Sr": "pressure_Pa", "SiO": "pressure_Pa", "O": "pressure_Pa",
    "SrO": "activity", "Al2O3": "activity", "SiO2": "activity",
}
O_CLOSURE_MISMATCHES = {
    1: ("1.785", "1.77"),
    2: ("1.305", "1.29"),
    3: ("1.157", "1.14"),
    4: ("0.869", "0.84"),
    6: ("0.352", "0.31"),
    10: ("2.078380", "2.07"),
}


def _short_id(species: str, sample: int) -> str:
    row = "r03" if sample == 10 else f"r{sample + 3:02d}"
    return f"{SOURCE_ID}_p006_t02_{row}_{TABLE3_COLUMN[species]}"


def _observations(document: dict) -> dict[str, dict]:
    return {
        item["observation_id"]: item
        for species in document["species"].values()
        for item in species.get("observations", [])
    }


def _migrate() -> tuple[dict, Migrator]:
    document = yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
    migrator = Migrator(root=ROOT, index={document["source_id"]: document["source"]}, aliases={})
    migrator._migrate_extract(EXTRACT)
    migrator.finalize()
    return document, migrator


def _assert_image_pins(document: dict, migrator: Migrator) -> None:
    assert migrator.result.validation is not None
    assert migrator.result.validation.hard_issues == ()
    migrated = {
        observation.observation_id.split("::", 1)[1]: observation
        for observation in migrator.result.observations.values()
    }
    raw = _observations(document)
    assert len(migrated) == 60

    table3_rows = {
        observation_id: item
        for observation_id, item in raw.items()
        if item["locator"].get("table") == "3"
    }
    assert len(table3_rows) == 52
    assert document["skipped_empty_or_dash"]["total"] == 7
    expected_condensed_ids = {
        *(_short_id("SiO", sample) for sample in range(1, 8)),
        *(_short_id("Sr", sample) for sample in range(1, 9)),
        *(_short_id("O", sample) for sample in range(1, 9)),
    }

    activity_rows = [
        item for item in table3_rows.values()
        if item["values"]["quantity"] == "activity"
    ]
    assert sum(item["phase"] == "l" for item in activity_rows) == 22
    assert sum(item["phase"] == "unknown" for item in activity_rows) == 3

    for species, cells in TABLE3_CELLS.items():
        for sample, printed_value in cells.items():
            observation_id = _short_id(species, sample)
            item = table3_rows[observation_id]
            observation = migrated[observation_id]
            expected_value = Decimal(printed_value)
            assert Decimal(str(item["values"][TABLE3_VALUE_FIELD[species]])) == expected_value
            assert observation.value.point == expected_value
            assert item["locator"]["page"] == 6
            assert item["locator"]["pdf_page_index"] == 5
            assert item["locator"]["row_label"] == f"sample {sample}"

            assert item["values"]["composition_mol_basis"] == (
                "printed_mole_percent_normalized_to_mole_fraction"
            )
            assert item["values"]["composition_mol"] == {
                oxide: str(value)
                for oxide, value in CHARGE_MOLE_FRACTION[sample].items()
            }
            assert "composition" not in item["point_conditions"]

            point_composition = observation.point_conditions["composition"]
            assert point_composition.state.is_value
            assert point_composition.state.value.proxy_flag == "initial_charge_only"
            assert point_composition.state.value.amount_basis.value == "mole_fraction"
            assert point_composition.state.value.as_map() == CHARGE_MOLE_FRACTION[sample]
            assert point_composition.locator.page == 6
            assert point_composition.locator.table == "3"

            identity_composition = observation.identity.composition
            assert identity_composition.is_value
            assert identity_composition.value.amount_basis.value == "mole_fraction"
            assert identity_composition.value.as_map() == CHARGE_MOLE_FRACTION[sample]
            assert identity_composition.value.proxy_flag == "initial_charge_only"
            assert observation.identity.temperature_K.value == Decimal("2000")
            point_temperature = observation.point_conditions["temperature_K"]
            assert point_temperature.state.value == Decimal("2000")
            assert point_temperature.locator.page == 6
            assert point_temperature.locator.table == "3"
            assert observation.identity.species.formula == species

            if observation_id in expected_condensed_ids:
                expected_condensed_form = {
                    "state": "liquid_melt",
                    "basis": "explicit_author",
                    "note": "At 2000 K samples 1–8 belong to a homogeneous-melt region.",
                    "locator": {"page": 6, "pdf_page_index": 5, "table": "3"},
                }
                assert item["condensed_form"] == expected_condensed_form
                assert observation.provenance is not None
                assert observation.provenance["measured_condensed_form"] == expected_condensed_form
            else:
                assert "condensed_form" not in item

            if item["values"]["quantity"] == "activity":
                endmember_phase = item["standard_state"]["state"]["value"][
                    "endmember"
                ]["phase"]
                assert endmember_phase == {
                    "tag": "unknown",
                    "reason": "source does not state reference endmember phase",
                }
                assert "inferred" not in item["standard_state"]
                reference_state = observation.identity.reference_state
                assert reference_state.is_value
                assert reference_state.value.convention.value == "raoultian_pure_endmember"
                assert reference_state.value.endmember.formula == species
                assert reference_state.value.endmember.phase.is_unknown
                assert reference_state.value.component_basis == species
            if species == "O":
                assert item["values"]["method_class"] == "measured_reduced"
                assert observation.evidence.class_.value.value == "measured_reduced"
                sample = int(item["locator"]["row_label"].split()[-1])
                if sample == 10:
                    expected_parents = [_short_id("SiO", sample)]
                elif sample <= 7:
                    expected_parents = [
                        _short_id("Sr", sample),
                        _short_id("SiO", sample),
                    ]
                else:
                    expected_parents = [_short_id("Sr", sample)]
                assert item["derived_from"] == expected_parents
                assert [parent.rsplit("::", 1)[-1] for parent in observation.derived_from or ()] == expected_parents

            expected_phase = item["phase"]
            actual_phase = observation.identity.species.phase
            if expected_phase == "unknown":
                assert actual_phase.is_unknown
            else:
                assert actual_phase.is_value
                phase = {"gas": Phase.G, "l": Phase.L}[expected_phase]
                assert actual_phase.value is phase

    actual_closure_samples = {
        sample
        for sample in range(1, 10)
        if "Eq. (10) evaluated from printed inputs"
        in table3_rows[_short_id("O", sample)]["locator"]["note"]
    }
    sample10_note = table3_rows[_short_id("O", 10)]["locator"]["note"]
    assert "2.078380 Pa" in sample10_note
    assert "2.075368 Pa" in sample10_note
    assert "2.075000 Pa" in sample10_note
    assert "Sr cell is blank" in sample10_note
    assert actual_closure_samples | {10} == set(O_CLOSURE_MISMATCHES)
    for sample, (calculated, printed) in O_CLOSURE_MISMATCHES.items():
        note = table3_rows[_short_id("O", sample)]["locator"]["note"]
        assert calculated in note
        assert printed in note
        assert "does not reproduce" in note

    audit = yaml.safe_load(AUDIT.read_text(encoding="utf-8"))
    assert audit["charge_compositions"]["sample_rows"] == {
        str(sample): list(composition.values())
        for sample, composition in CHARGE_MOL_PERCENT.items()
    }

    expected_liquid_ids = {
        _short_id("SrO", sample) for sample in range(1, 9)
    } | {
        _short_id(species, sample)
        for species in ("Al2O3", "SiO2")
        for sample in range(1, 8)
    }
    actual_liquid_ids = {
        observation_id
        for observation_id in table3_rows
        if observation_id.endswith(("_c08", "_c09", "_c10"))
        and migrated[observation_id].identity.species.phase.is_value
        and migrated[observation_id].identity.species.phase.value.value == "l"
    }
    assert actual_liquid_ids == expected_liquid_ids
    assert len(actual_liquid_ids) == 22
    assert len(activity_rows) - len(actual_liquid_ids) == 3
    for observation_id in expected_liquid_ids:
        assert "Table 2 high-temperature-microscope melting-point row" in raw[observation_id]["phase_as_measured"]
        assert "homogeneous melt region at 2000 K" in raw[observation_id]["phase_as_measured"]

    tm_ids = []
    for sample, expected in enumerate(TABLE2_TM_K, 1):
        observation_id = f"{SOURCE_ID}_p005_t02_sample{sample}_tmelt"
        item = raw[observation_id]
        observation = migrated[observation_id]
        tm_ids.append(observation_id)
        assert item["locator"]["page"] == 5
        assert item["locator"]["pdf_page_index"] == 4
        assert item["values"]["T_K"] == str(expected)
        assert item["values"]["T_m_uncertainty_K"] == "20"
        assert item["uncertainty"]["confidence_level"] == "not_stated"
        assert item["uncertainty"]["locator"] == {
            "page": 3, "pdf_page_index": 2, "published_page": 43
        }
        assert observation.value.point == Decimal(expected)
        assert observation.uncertainty.kind is UncertaintyKind.PRINTED
        assert observation.uncertainty.verbatim["T_m_uncertainty_K"] == "20"
        assert observation.uncertainty.verbatim["confidence_level"] == "not_stated"
        assert item["phase"] == "unknown"
        assert item["values"]["formula"] == "unknown"
        assert item["values"]["admission_status"] == "typed_refusal"
        assert "predict allowlist guard for transition_temperature" in item["values"]["refusal_reason"]
        assert observation.identity.composition.is_not_applicable
        assert observation.identity.species.formula == "unknown"
        assert observation.identity.species.phase.is_unknown
        assert observation.admission.status.value == "rejected"
        assert observation.admission.reason == item["values"]["refusal_reason"]
    assert len(tm_ids) == 8

    experiment_ids = {
        item.experiment_id for observation_id, item in migrated.items()
        if observation_id in table3_rows
    }
    assert len(experiment_ids) == 1
    experiment = migrator.result.experiments[experiment_ids.pop()]
    assert experiment.method.is_value
    assert experiment.method.value is MethodToken.KNUDSEN_EFFUSION
    assert experiment.conditions["temperature_K"].state.value.point == Decimal("2000")
    assert experiment.conditions["temperature_K"].locator.page == 6
    assert experiment.conditions["fO2_Pa"].state.is_unknown
    assert experiment.conditions["fO2_Pa"].locator.page == 6
    assert experiment.pressure_environment.total_pressure_Pa.state.is_unknown
    assert experiment.pressure_environment.total_pressure_Pa.locator.page == 3
    assert experiment.pressure_environment.sweep_gas.state.is_unknown
    assert experiment.pressure_environment.regime.regime_class.is_unknown
    method_record = document["experiments"][0]
    assert method_record["locator"] == {
        "page": 3,
        "pdf_page_index": 2,
        "published_page": 43,
        "section": "Experimental method",
    }
    assert method_record["method"] == "knudsen_effusion"
    assert audit["method"]["printed_details"]["instrument"].startswith(
        "SKB mass spectrometer"
    )
    assert method_record["apparatus"]["cell_material_and_liner"]["state"]["value"] == (
        "Double single-temperature Knudsen chamber made of tungsten; "
        "SrO or silicon oxide in the comparative cell."
    )
    assert method_record["apparatus"]["ionization"]["ionizing_energy_eV"]["state"]["value"] == "30"
    assert method_record["apparatus"]["calibration"]["reference_substance"]["state"]["value"] == "CaF2 vapor pressure"
    assert method_record["apparatus"]["calibration"]["method"]["state"]["value"] == (
        "Preliminary equipment calibration against the vapor pressure of CaF2 [33]."
    )
    assert method_record["apparatus"]["temperature_measurement"]["sensor"]["state"]["value"] == "EOP-66 optical pyrometer"
    assert method_record["apparatus"]["geometry"]["orifice_diameter_m"]["state"] == {
        "tag": "unknown", "reason": "not_published"
    }
    assert method_record["apparatus"]["geometry"]["orifice_channel_length_m"]["state"] == {
        "tag": "unknown", "reason": "not_published"
    }
    assert method_record["conditions"]["fO2_Pa"]["state"] == {
        "tag": "unknown", "reason": "not_published"
    }

    gibbs = next(
        row for row in document["species"]["unknown"]["context"]
        if row["observation_id"] == "tyurnina_2023_table3_gibbs_energy_context"
    )
    assert gibbs["values"]["rows"] == [
        {"sample": 10, "minus_delta_G": "12.9", "minus_delta_G_excess": "1.7"},
        {"sample": 1, "minus_delta_G": "20.3", "minus_delta_G_excess": "12.6"},
        {"sample": 2, "minus_delta_G": "32.3", "minus_delta_G_excess": "23.6"},
        {"sample": 3, "minus_delta_G": "43.9", "minus_delta_G_excess": "34.9"},
        {"sample": 4, "minus_delta_G": "47.6", "minus_delta_G_excess": "38.7"},
        {"sample": 5, "minus_delta_G": "56.5", "minus_delta_G_excess": "48.0"},
        {"sample": 6, "minus_delta_G": "62.3", "minus_delta_G_excess": "54.5"},
        {"sample": 7, "minus_delta_G": "65.4", "minus_delta_G_excess": "58.9"},
    ]
    sr_boundary = document["species"]["SrO"]["context"][0]
    assert sr_boundary["observation_id"] == _short_id("SrO", 10) + "_context"
    assert sr_boundary["type"] == "activity_boundary"
    assert sr_boundary["locator"] == {
        "page": 6,
        "pdf_page_index": 5,
        "table": "3",
        "row_label": "sample 10",
        "column_header": "$a_i$  SrO",
        "note": "Table 3 row bound to sample number and printed oxide mole percentages.",
    }
    assert sr_boundary["values"]["quantity"] == "activity"
    assert sr_boundary["values"]["printed_value"] == 0
    assert "Gibbs-Duhem boundary" in sr_boundary["values"]["reason"]
    mullite = next(
        row for row in document["species"]["unknown"]["context"]
        if row["observation_id"] == "tyurnina_2023_mullite_enthalpy_context"
    )
    assert mullite["values"] == {
        "reaction_18_at_1995_K": "2108 ± 155 kJ",
        "reaction_18_at_298_K": "2143 ± 158 kJ",
        "formation_from_oxides_at_1995_K": "−96 ± 160 kJ/mol",
        "formation_from_oxides_at_298_K": "−20 ± 160 kJ/mol",
        "formation_enthalpy_mullite": "−6869 ± 160 kJ/mol",
        "handbook_comparison": "−6819.2 kJ/mol",
        "note": "The paper prints no temperature for −6869; no temperature is inferred.",
    }


def test_image_checked_values_identity_and_conditions_migrate():
    document, migrator = _migrate()
    _assert_image_pins(document, migrator)


def test_mutated_production_migration_fails_image_value_pin(monkeypatch):
    original = Migrator._migrate_extract_observation
    target = f"{SOURCE_ID}_p006_t02_r04_c05"

    def corrupt_source_value(self, *args, **kwargs):
        item = kwargs["obs"]
        if item.get("observation_id") == target:
            values = dict(item["values"])
            values["pressure_Pa"] = "4.8e-3"
            kwargs["obs"] = {**item, "values": values}
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Migrator, "_migrate_extract_observation", corrupt_source_value)
    document, migrator = _migrate()
    with pytest.raises(AssertionError):
        _assert_image_pins(document, migrator)


def test_selection_only_candidate_census_after_extract_repair(capsys):
    _, migrator = _migrate()
    result = migrator.result
    context = battery_score.ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations=result.observations,
    )
    rails, unassigned = battery_score.candidate_rail_census(context)
    by_rail = {row["rail"]: row for row in rails}
    counts = {
        rail: by_rail[rail]["candidates"]
        for rail in ("SiO_evolution", "vapour", "melt_activity", "thermochemistry")
    }
    assert counts == {
        "SiO_evolution": 8,
        "vapour": 19,
        "melt_activity": 25,
        "thermochemistry": 0,
    }
    assert not unassigned
    with capsys.disabled():
        print(f"selection-only candidates by rail: {counts}; engine calls: 0", flush=True)


def _assert_openimcc_scoring_contract(migrator):
    result = migrator.result
    context = battery_score.ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations=result.observations,
    )
    si_o_ids = {_short_id("SiO", 10)} | {
        _short_id("SiO", sample) for sample in range(1, 8)
    }
    vapour_ids = {
        _short_id("Sr", sample) for sample in range(1, 10)
    } | {
        _short_id("O", sample) for sample in range(1, 11)
    }
    activity_ids = {
        _short_id("SrO", sample) for sample in range(1, 10)
    } | {
        _short_id(species, sample)
        for species in ("Al2O3", "SiO2")
        for sample in (*range(1, 8), 10)
    }
    expected_by_rail = {
        "SiO_evolution": si_o_ids,
        "vapour": vapour_ids,
        "melt_activity": activity_ids,
    }
    candidate_ids_by_rail = {}
    for candidate in battery_score.comparison_candidates(context):
        identity = candidate.identity
        quantity = battery_score.quantity_token(identity)
        rail = battery_score.rail_for_quantity(
            quantity, species_formula=identity.species.formula
        )
        assert rail is not None
        candidate_ids_by_rail.setdefault(rail.value, set()).add(
            candidate.observation_id.rsplit("::", 1)[-1]
        )
    assert candidate_ids_by_rail == expected_by_rail

    transition_ids = {
        f"{SOURCE_ID}_p005_t02_sample{sample}_tmelt"
        for sample in range(1, 9)
    }
    expected_all_ids = set().union(*expected_by_rail.values(), transition_ids)
    short_by_canonical_id = {
        observation.observation_id.rsplit("::", 1)[-1]: observation.observation_id
        for observation in result.observations.values()
    }
    assert set(short_by_canonical_id) == expected_all_ids

    rails, unassigned = battery_score.candidate_rail_census(context)
    candidate_counts = {row["rail"]: row["candidates"] for row in rails}
    assert {
        rail: candidate_counts[rail]
        for rail in (*expected_by_rail, "thermochemistry")
    } == {
        "SiO_evolution": 8,
        "vapour": 19,
        "melt_activity": 25,
        "thermochemistry": 0,
    }
    assert not unassigned

    residuals, _ = battery_score.score_store(context, engines=(Engine.OPENIMCC,))
    residuals_by_short_id = {}
    for residual in residuals:
        short_id = residual.reference.rsplit("::", 1)[-1]
        assert short_id in set().union(*expected_by_rail.values())
        assert short_id not in residuals_by_short_id
        residuals_by_short_id[short_id] = residual
    expected_scored_ids = set().union(*expected_by_rail.values())
    assert set(residuals_by_short_id) == expected_scored_ids, (
        "OpenIMCC residual ID coverage mismatch"
    )

    for rail, expected_ids in expected_by_rail.items():
        assert {
            short_id
            for short_id, residual in residuals_by_short_id.items()
            if residual.rail is not None and residual.rail.value == rail
        } == expected_ids

    for residual in residuals_by_short_id.values():
        if residual.numeric is not None:
            # A numeric residual may carry a decision-band diagnostic; that contract belongs to the scorer's own tests.
            assert isinstance(residual.numeric, ResidualNumeric), (
                "numeric residual payload is not typed"
            )
            assert residual.score_eligible is False, (
                "numeric proxy residual is clean-tier eligible"
            )
            assert any(
                "composition_role=initial_charge_only" in notice.reason
                for notice in residual.notices
            ), "numeric proxy residual lacks initial_charge_only notice"
        else:
            assert residual.refusal is not None, (
                "residual has neither numeric payload nor typed refusal"
            )
            assert isinstance(residual.refusal, ResidualRefusal), (
                "residual refusal is not typed"
            )
            assert isinstance(residual.refusal.reason, RefusalReason), (
                "residual refusal lacks a typed reason"
            )

    for short_id in transition_ids:
        observation = result.observations[short_by_canonical_id[short_id]]
        assert observation.admission.status.value == "rejected"
    assert not (set(residuals_by_short_id) & transition_ids)

def test_openimcc_candidate_and_residual_coverage_by_unique_observation():
    _, migrator = _migrate()
    _assert_openimcc_scoring_contract(migrator)


def test_openimcc_scoring_contract_rejects_empty_scorer_output(monkeypatch):
    _, migrator = _migrate()
    score_store = battery_score.score_store

    def return_no_residuals(context, **kwargs):
        _, metadata = score_store(context, **kwargs)
        return [], metadata

    monkeypatch.setattr(battery_score, "score_store", return_no_residuals)
    with pytest.raises(AssertionError, match="OpenIMCC residual ID coverage mismatch"):
        _assert_openimcc_scoring_contract(migrator)


@pytest.mark.parametrize(
    ("mutation", "expected_message", "all_refused"),
    [
        (
            "drop_notice",
            "numeric proxy residual lacks initial_charge_only notice",
            False,
        ),
        ("make_clean_eligible", "numeric proxy residual is clean-tier eligible", False),
        (
            "erase_numeric",
            "residual has neither numeric payload nor typed refusal",
            False,
        ),
        (
            "drop_notice",
            "numeric proxy residual lacks initial_charge_only notice",
            True,
        ),
        ("make_clean_eligible", "numeric proxy residual is clean-tier eligible", True),
        (
            "erase_numeric",
            "residual has neither numeric payload nor typed refusal",
            True,
        ),
        ("untyped_numeric", "numeric residual payload is not typed", False),
        ("untyped_numeric", "numeric residual payload is not typed", True),
    ],
)
def test_openimcc_scoring_contract_rejects_invalid_numeric_proxy(
    monkeypatch, mutation, expected_message, all_refused
):
    _, migrator = _migrate()
    score_store = battery_score.score_store

    def controlled_numeric_proxy(context, **kwargs):
        rows, metadata = score_store(context, **kwargs)
        assert rows
        if all_refused:
            rows = [
                replace(
                    row,
                    status=ResidualStatus.REFUSED,
                    numeric=None,
                    refusal=ResidualRefusal(
                        reason=RefusalReason.UNSUPPORTED,
                        detail={"reason": "controlled refused baseline"},
                    ),
                )
                for row in rows
            ]
        target = rows[0]
        produced = replace(
            target,
            execution=replace(target.execution, state=ExecutionState.PRODUCED),
            status=ResidualStatus.NO_BAND,
            score_eligible=False,
            notices=(
                Notice(
                    kind=NoticeKind.COMPOSITION_FROM_SAMPLE_CATALOG,
                    affected_quantities=(Quantity.P_SAT,),
                    reason="composition_role=initial_charge_only",
                    origin="controlled scoring contract test",
                ),
            ),
            numeric=ResidualNumeric(
                operation=MetricOperation.ABSOLUTE,
                unit="1",
                value=Decimal("1"),
                decision_band=None,
            ),
            refusal=ResidualRefusal(
                reason=RefusalReason.DECISION_RULE_MISSING,
                detail={"reason": "controlled numeric row without a decision band"},
            ),
        )
        controlled_rows = [produced, *rows[1:]]
        return controlled_rows, metadata

    def mutate_controlled_proxy(context, **kwargs):
        rows, metadata = controlled_numeric_proxy(context, **kwargs)
        row = rows[0]
        if mutation == "drop_notice":
            notices = tuple(
                notice for notice in row.notices
                if "composition_role=initial_charge_only" not in notice.reason
            )
            changed = replace(row, notices=notices)
        elif mutation == "make_clean_eligible":
            changed = replace(row, score_eligible=True)
        elif mutation == "untyped_numeric":
            changed = replace(row, numeric={})
        else:
            changed = replace(row, numeric=None, refusal=None)
        return [changed, *rows[1:]], metadata

    monkeypatch.setattr(battery_score, "score_store", controlled_numeric_proxy)
    _assert_openimcc_scoring_contract(migrator)
    monkeypatch.setattr(battery_score, "score_store", mutate_controlled_proxy)
    with pytest.raises(AssertionError, match=expected_message):
        _assert_openimcc_scoring_contract(migrator)
