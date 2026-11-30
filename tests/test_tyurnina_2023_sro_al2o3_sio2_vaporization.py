import hashlib
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from simulator.battery.enums import (
    Engine,
    MethodToken,
    Phase,
    ResidualStatus,
    UncertaintyKind,
)
from simulator.battery.migrate import Migrator
from simulator.battery.score import ScoreContext, candidate_rail_census, score_store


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

            if item["values"]["quantity"] == "activity":
                endmember_phase = item["standard_state"]["state"]["value"][
                    "endmember"
                ]["phase"]
                assert endmember_phase == {
                    "tag": "unknown",
                    "reason": "source does not state reference endmember phase",
                }
                assert "inferred" not in item["standard_state"]
            if species == "O":
                assert item["values"]["method_class"] == "measured_reduced"

            expected_phase = item["phase"]
            actual_phase = observation.identity.species.phase
            if expected_phase == "unknown":
                assert actual_phase.is_unknown
            else:
                assert actual_phase.is_value
                phase = {"gas": Phase.G, "l": Phase.L}[expected_phase]
                assert actual_phase.value is phase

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
    context = ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations=result.observations,
    )
    rails, unassigned = candidate_rail_census(context)
    by_rail = {row["rail"]: row for row in rails}
    counts = {
        rail: by_rail[rail]["candidates"]
        for rail in ("SiO_evolution", "vapour", "melt_activity")
    }
    assert counts == {"SiO_evolution": 8, "vapour": 19, "melt_activity": 25}
    assert not unassigned
    with capsys.disabled():
        print(f"selection-only candidates by rail: {counts}; engine calls: 0", flush=True)


def test_openimcc_after_refusal_census_by_unique_observation(capsys):
    import openimcc

    package_root = Path(openimcc.__file__).resolve().parent
    source_files = sorted(package_root.rglob("*.py"))
    source_hash_lines = [
        f"{hashlib.sha1(path.read_bytes()).hexdigest()}  ./{path.relative_to(package_root).as_posix()}"
        for path in source_files
    ]
    source_tree_hash = hashlib.sha1(
        ("\n".join(source_hash_lines) + "\n").encode("utf-8")
    ).hexdigest()
    assert source_tree_hash.startswith("308672269d6e")
    with capsys.disabled():
        print(
            f"openimcc.__file__={openimcc.__file__}; source_tree_sha1={source_tree_hash}",
            flush=True,
        )
    _, migrator = _migrate()
    result = migrator.result
    context = ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations=result.observations,
    )
    residuals, _ = score_store(context, engines=(Engine.OPENIMCC,))
    table3_raw_ids = {
        observation_id
        for observation_id, observation in _observations(
            yaml.safe_load(EXTRACT.read_text(encoding="utf-8"))
        ).items()
        if observation["locator"].get("table") == "3"
    }
    table3_ids = {
        observation.observation_id
        for observation in result.observations.values()
        if observation.observation_id.split("::", 1)[1] in table3_raw_ids
    }
    by_reason: dict[str, set[str]] = {}
    for residual in residuals:
        if (
            residual.reference in table3_ids
            and residual.status is ResidualStatus.REFUSED
            and residual.refusal is not None
        ):
            by_reason.setdefault(residual.refusal.reason.value, set()).add(
                residual.reference
            )
    census = {
        reason: sorted(observation_ids)
        for reason, observation_ids in sorted(by_reason.items())
    }
    with capsys.disabled():
        print(f"OpenIMCC post-repair refusal IDs: {census}", flush=True)
    assert not any(
        reason in by_reason for reason in ("method_unknown", "identity_incomplete")
    )
